import os
import html
import json
import socket
import traceback
import xml.etree.ElementTree as ET
import requests
import pandas as pd
from datetime import datetime, timedelta
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

# Universal DNS-over-HTTPS resolver using direct IP 8.8.8.8 (no local DNS needed)
_dns_cache = {"api.telegram.org": "149.154.167.220"}
_orig_getaddrinfo = socket.getaddrinfo

def _resolve_doh(hostname: str) -> str:
    if hostname in _dns_cache:
        return _dns_cache[hostname]
    try:
        res = requests.get(
            "https://" + "8.8.8.8" + "/resolve",
            params={"name": hostname, "type": "A"},
            headers={"Host": "dns.google"},
            timeout=5
        ).json()
        for ans in res.get("Answer", []):
            if ans.get("type") == 1:
                _dns_cache[hostname] = ans["data"]
                return ans["data"]
    except Exception:
        pass
    return hostname

def _custom_getaddrinfo(host, port, *args, **kwargs):
    h = str(host)
    if any(d in h for d in ["telegram.org", "ngnmarket.com", "openai.com", "nairametrics.com", "businessday.ng"]):
        h = _resolve_doh(h)
    return _orig_getaddrinfo(h, port, *args, **kwargs)

socket.getaddrinfo = _custom_getaddrinfo

NGX_API_KEY = os.getenv("NGX_API_KEY")
NGX_BASE_URL = "https://" + "api." + "ngnmarket.com" + "/v1"
TG_BASE_URL = "https://" + "api." + "telegram.org" + "/bot" + str(os.getenv("TELEGRAM_BOT_TOKEN"))
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID"))

client = OpenAI()

WATCHLIST = ["FIRSTHOLDCO", "MTNN", "NGXGROUP", "SEPLAT"]
TICKER_KEYWORDS = {
    "FIRSTHOLDCO": ["firsthold", "first holdco", "first bank", "firstbank", "fbn"],
    "MTNN": ["mtn", "mtnn", "mtn nigeria"],
    "NGXGROUP": ["ngx", "nigerian exchange", "ngxgroup"],
    "SEPLAT": ["seplat", "seplat energy"]
}
DEFAULT_BUDGET_NGN = 5000
HISTORY_FILE = "price_history.json"
ORDERS_FILE = "active_orders.json"
PORTFOLIO_FILE = "portfolio.json"

def round_ngx_tick(price: float) -> float:
    if price >= 100.00:
        return round(round(price / 0.10) * 0.10, 2)
    elif price >= 5.00:
        return round(round(price / 0.05) * 0.05, 2)
    return round(price, 2)

def next_business_day_str(start_dt: datetime, days_ahead: int) -> str:
    target = start_dt + timedelta(days=days_ahead)
    while target.weekday() >= 5:  # 5 = Saturday, 6 = Sunday
        target += timedelta(days=1)
    return target.strftime("%Y-%m-%d")

def load_json(filepath: str, default=None):
    if os.path.exists(filepath):
        with open(filepath, "r") as f:
            return json.load(f)
    return default if default is not None else {}

def save_json(filepath: str, data):
    with open(filepath, "w") as f:
        json.dump(data, f, indent=2)

def send_tg_message(text: str):
    return requests.post(
        f"{TG_BASE_URL}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    ).json()

def process_telegram_inbox(portfolio: dict, active_orders: dict):
    """Reads unread messages you sent to the bot and updates portfolio.json & active_orders.json."""
    last_offset = portfolio.get("last_update_id", 0)
    res = requests.get(f"{TG_BASE_URL}/getUpdates", params={"offset": last_offset + 1, "timeout": 5}).json()
    updates = res.get("result", [])
    if not updates:
        return

    holdings = portfolio.setdefault("holdings", {})
    budgets = portfolio.setdefault("budgets", {})
    trades_log = portfolio.setdefault("trades_log", [])
    confirmations = []

    for upd in updates:
        portfolio["last_update_id"] = upd["update_id"]
        msg = upd.get("message", {})
        if str(msg.get("chat", {}).get("id")) != TELEGRAM_CHAT_ID:
            continue
        user_text = msg.get("text", "").strip()
        if not user_text or user_text.startswith("/start"):
            continue

        # Ask GPT-4o-mini to parse natural user trade/command message into structured JSON
        sys_prompt = (
            "You parse Telegram messages from an NGX stock investor into strict JSON. "
            "Valid tickers: FIRSTHOLDCO, MTNN, NGXGROUP, SEPLAT. "
            "Map aliases (e.g., FirstBank/FBN -> FIRSTHOLDCO, MTN -> MTNN, NGX -> NGXGROUP, Seplat -> SEPLAT). "
            "Return ONLY a JSON object with keys: "
            "'action' ('buy', 'sell', 'set_budget', 'cancel_order', 'portfolio', or 'chat'), "
            "'ticker' (string or null), 'units' (float or null), 'price' (float or null), "
            "'total_spent' (float or null), 'budget' (float or null), 'reply' (short friendly confirmation text)."
        )
        ai_res = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_text}
            ],
            response_format={"type": "json_object"},
            temperature=0
        )
        parsed = json.loads(next(iter(ai_res.choices)).message.content)
        action = parsed.get("action")
        ticker = parsed.get("ticker")

        if action == "buy" and ticker in WATCHLIST:
            price = float(parsed.get("price") or 0)
            units = float(parsed.get("units") or 0)
            spent = float(parsed.get("total_spent") or 0)
            if units == 0 and spent > 0 and price > 0:
                units = round(spent / price, 4)
            elif spent == 0 and units > 0 and price > 0:
                spent = round(units * price, 2)

            if units > 0 and price > 0:
                pos = holdings.setdefault(ticker, {"units": 0.0, "total_cost": 0.0, "avg_cost": 0.0})
                pos["units"] = round(pos["units"] + units, 4)
                pos["total_cost"] = round(pos["total_cost"] + spent, 2)
                pos["avg_cost"] = round(pos["total_cost"] / pos["units"], 2)
                trades_log.append({
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "type": "BUY",
                    "ticker": ticker,
                    "units": units,
                    "price": price,
                    "total": spent
                })
                # Clear active order since user manually confirmed a buy
                active_orders.pop(ticker, None)
                confirmations.append(
                    f"✅ <b>Logged BUY:</b> {units:g} {ticker} @ ₦{price:,.2f} (₦{spent:,.2f})\n"
                    f"   └ New Position: <code>{pos['units']:g} units</code> | Avg Cost: <code>₦{pos['avg_cost']:,.2f}</code>"
                )
            else:
                confirmations.append(f"⚠️ Could not log buy for {ticker}—please include both price and units or ₦ amount.")

        elif action == "sell" and ticker in WATCHLIST:
            units = float(parsed.get("units") or 0)
            price = float(parsed.get("price") or 0)
            pos = holdings.get(ticker)
            if pos and units > 0:
                sell_units = min(units, pos["units"])
                cost_removed = sell_units * pos["avg_cost"]
                pos["units"] = round(pos["units"] - sell_units, 4)
                pos["total_cost"] = max(0.0, round(pos["total_cost"] - cost_removed, 2))
                pos["avg_cost"] = round(pos["total_cost"] / pos["units"], 2) if pos["units"] > 0 else 0.0
                trades_log.append({
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "type": "SELL",
                    "ticker": ticker,
                    "units": sell_units,
                    "price": price,
                    "total": round(sell_units * price, 2)
                })
                confirmations.append(
                    f"🔻 <b>Logged SELL:</b> {sell_units:g} {ticker} @ ₦{price:,.2f}\n"
                    f"   └ Remaining: <code>{pos['units']:g} units</code> | Avg Cost: <code>₦{pos['avg_cost']:,.2f}</code>"
                )
            else:
                confirmations.append(f"⚠️ No recorded {ticker} holdings found to sell.")

        elif action == "set_budget" and ticker in WATCHLIST:
            new_b = float(parsed.get("budget") or 0)
            if new_b > 0:
                budgets[ticker] = new_b
                confirmations.append(f"💰 <b>Budget Updated:</b> {ticker} DCA tranche set to <code>₦{new_b:,.2f}</code>")

        elif action == "cancel_order" and ticker in WATCHLIST:
            if active_orders.pop(ticker, None):
                confirmations.append(f"🗑️ <b>Order Canceled:</b> Cleared active limit order for {ticker}.")
            else:
                confirmations.append(f"ℹ️ No active limit order was open for {ticker}.")

        elif action in ("portfolio", "chat"):
            reply_txt = html.escape(parsed.get("reply") or "Got it! Generating your updated brief below.")
            confirmations.append(f"💬 {reply_txt}")

    if confirmations:
        send_tg_message("📥 <b>INBOX UPDATES PROCESSED</b>\n\n" + "\n\n".join(confirmations))

def update_and_get_technicals(ticker: str, current_price: float, history: dict) -> tuple:
    today = datetime.now().strftime("%Y-%m-%d")
    ticker_hist = history.get(ticker, {})
    if current_price > 0:
        ticker_hist[today] = current_price
    sorted_dates = sorted(ticker_hist.keys())[-60:]
    history[ticker] = {d: ticker_hist[d] for d in sorted_dates}
    prices = [history[ticker][d] for d in sorted_dates]

    series = pd.Series(prices)
    sma_20 = round(float(series.rolling(min(20, len(series))).mean().iloc[-1]), 2)

    if len(series) < 5:
        rsi_str = f"Building ({len(series)}/14d)"
    else:
        period = min(14, len(series) - 1)
        delta = series.diff()
        gain = delta.clip(lower=0).ewm(com=period - 1, min_periods=period).mean()
        loss = -delta.clip(upper=0).ewm(com=period - 1, min_periods=period).mean()
        rs = gain / loss
        rsi_val = round(100 - (100 / (1 + rs.iloc[-1])), 1)

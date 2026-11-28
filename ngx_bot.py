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

def get_ai_text(response) -> str:
    first_choice = next(iter(response.choices))
    return first_choice.message.content.strip()

def round_ngx_tick(price: float) -> float:
    if price >= 100.00:
        return round(round(price / 0.10) * 0.10, 2)
    elif price >= 5.00:
        return round(round(price / 0.05) * 0.05, 2)
    return round(price, 2)

def next_business_day_str(start_dt: datetime, days_ahead: int) -> str:
    target = start_dt + timedelta(days=days_ahead)
    while target.weekday() >= 5:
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
        parsed = json.loads(get_ai_text(ai_res))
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
        rsi_str = f"{rsi_val} ({len(series)}d)"

    return sma_20, rsi_str

def fetch_nigerian_rss_headlines() -> list:
    feeds = [
        "https://" + "nairametrics.com" + "/feed/",
        "https://" + "businessday.ng" + "/feed/"
    ]
    all_titles = []
    for url in feeds:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:25]:
                title = item.findtext("title")
                if title:
                    all_titles.append(title.strip())
        except Exception:
            continue
    return all_titles

def summarize_news(ticker: str, all_headlines: list) -> tuple:
    keywords = TICKER_KEYWORDS.get(ticker, [ticker.lower()])
    matched = [h for h in all_headlines if any(k in h.lower() for k in keywords)][:5]
    if not matched:
        return "• No major headlines in latest Nigerian market feeds.", "Neutral"
    sys_msg = "You are a concise Nigerian stock market (NGX) analyst. Output 2 short bullet points summarizing the headlines and end with a new line: Overall sentiment: Bullish, Bearish, or Neutral."
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": f"Ticker: {ticker}\nHeadlines:\n" + "\n".join(matched)}
        ],
        temperature=0.3,
        max_tokens=160
    )
    text = get_ai_text(response)
    sentiment = "Neutral"
    for label in ["Bullish", "Bearish", "Neutral"]:
        if label.lower() in text.lower().splitlines()[-1]:
            sentiment = label
            break
    return html.escape(text), sentiment

def choose_tif(current_price: float, buy_limit: float, volume: float) -> tuple:
    discount_pct = ((current_price - buy_limit) / current_price) * 100 if current_price > 0 else 0
    if discount_pct <= 1.0 and volume >= 500000:
        return "Good Till End of Day", 0
    elif discount_pct <= 2.5 and volume >= 100000:
        return "Good Till 3 Days", 3
    else:
        return "Good Till 1 Week", 7

def build_new_order(ticker: str, price: float, prev_close: float, sma_20: float, volume: float, budget: float, base_ref: float = None) -> dict:
    ngx_floor = round_ngx_tick(prev_close * 0.90)
    ref = base_ref if base_ref else price
    raw_limit = min(ref * 0.985, sma_20)
    buy_limit = max(round_ngx_tick(raw_limit), ngx_floor)
    tif_label, tif_days = choose_tif(price, buy_limit, volume)
    today = datetime.now()
    expires_on = next_business_day_str(today, tif_days)

    if 0 < buy_limit <= budget:
        units = int(budget // buy_limit)
        is_fractional = False
    else:
        units = round(budget / buy_limit, 4) if buy_limit > 0 else 0
        is_fractional = True

    return {
        "limit_price": buy_limit,
        "units": units,
        "is_fractional": is_fractional,
        "budget": budget,
        "tif": tif_label,
        "created_at": today.strftime("%Y-%m-%d"),
        "expires_on": expires_on,
        "tranche": 1
    }

def format_ticket(order: dict) -> str:
    lp = order["limit_price"]
    units = order["units"]
    b = order.get("budget", DEFAULT_BUDGET_NGN)
    if order["is_fractional"]:
        return f"<code>1 unit @ ₦{lp:,.2f}</code> <i>(exceeds ₦{b:,.0f} budget; {units} fractional units)</i> | <b>{order['tif']}</b> (exp {order['expires_on']})"
    total = units * lp
    return f"<code>{units:,} units @ ₦{lp:,.2f}</code> (Total: ₦{total:,.2f}) | <b>{order['tif']}</b> (exp {order['expires_on']})"

def format_holding_line(ticker: str, current_price: float, portfolio: dict) -> tuple:
    pos = portfolio.get("holdings", {}).get(ticker)
    if not pos or pos.get("units", 0) <= 0:
        return "• <b>Your Position:</b> <code>0 units</code> (No logged buys yet)", "0 units held"
    units = float(pos["units"])
    total_cost = float(pos["total_cost"])
    avg_cost = float(pos["avg_cost"])
    curr_val = round(units * current_price, 2)
    pnl_ngn = curr_val - total_cost
    pnl_pct = ((curr_val - total_cost) / total_cost) * 100 if total_cost > 0 else 0.0
    emoji = "🟢" if pnl_ngn >= 0 else "🔴"
    line = (
        f"• <b>Your Position:</b> <code>{units:g} units</code> | Avg: <code>₦{avg_cost:,.2f}</code> | "
        f"Val: <code>₦{curr_val:,.2f}</code> ({emoji} <b>{pnl_pct:+.2f}%</b> / ₦{pnl_ngn:+,.2f})"
    )
    summary = f"{units:g} units @ avg ₦{avg_cost:,.2f} (P&L: {pnl_pct:+.2f}%)"
    return line, summary

def evaluate_dca_state(ticker: str, price: float, prev_close: float, sma_20: float, volume: float, sentiment: str, active_orders: dict, budget: float) -> tuple:
    today_str = datetime.now().strftime("%Y-%m-%d")
    existing = active_orders.get(ticker)

    if not existing:
        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume, budget)
        active_orders[ticker] = new_ord
        block = f"🆕 <b>Action:</b> SET NEW DCA LIMIT (Tranche #1)\n🎯 <b>Buy Limit Ticket:</b> {format_ticket(new_ord)}"
        ai_note = f"{ticker}: New Tranche #1 set at ₦{new_ord['limit_price']:,.2f} ({new_ord['tif']}), current ₦{price:,.2f}, sentiment {sentiment}."
        return block, ai_note

    active_lp = float(existing["limit_price"])
    dist_pct = ((price - active_lp) / active_lp) * 100
    is_expired = today_str > existing["expires_on"]

    if price <= active_lp:
        next_tranche = existing.get("tranche", 1) + 1
        if sentiment == "Bearish":
            del active_orders[ticker]
            block = f"✅ <b>Market Touched Limit</b> @ <code>₦{active_lp:,.2f}</code>\n⏸️ <b>Action:</b> HOLD CASH — Do not set Tranche #{next_tranche} yet due to Bearish news flow."
            ai_note = f"{ticker}: Touched limit ₦{active_lp:,.2f}; holding off next order due to Bearish sentiment."
            return block, ai_note

        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume, budget, base_ref=active_lp * 0.98)
        new_ord["tranche"] = next_tranche
        active_orders[ticker] = new_ord
        block = f"✅ <b>Market Touched Limit</b> @ <code>₦{active_lp:,.2f}</code>\n➕ <b>Action:</b> ADD DCA TRANCHE #{next_tranche}\n🎯 <b>New Limit Ticket:</b> {format_ticket(new_ord)}"
        ai_note = f"{ticker}: Touched limit ₦{active_lp:,.2f}; added Tranche #{next_tranche} at ₦{new_ord['limit_price']:,.2f} ({new_ord['tif']})."
        return block, ai_note

    if is_expired or dist_pct > 5.0:
        reason = "TIF expired" if is_expired else f"price moved +{dist_pct:.1f}% above bid"
        if sentiment == "Bearish":
            block = f"⏳ <b>Active Order:</b> {format_ticket(existing)}\n⏸️ <b>Action:</b> HOLD / DO NOT CHASE ({reason}; sentiment is Bearish—keep bid low)."
            ai_note = f"{ticker}: Active bid ₦{active_lp:,.2f} ({reason}), holding low due to Bearish sentiment."
            return block, ai_note

        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume, budget)
        new_ord["tranche"] = existing.get("tranche", 1)
        active_orders[ticker] = new_ord
        block = f"🔄 <b>Action:</b> REPLACE ORDER ({reason})\n🎯 <b>Updated Limit Ticket:</b> {format_ticket(new_ord)}"
        ai_note = f"{ticker}: Replaced order ({reason}) to ₦{new_ord['limit_price']:,.2f} ({new_ord['tif']})."
        return block, ai_note

    block = f"⏳ <b>Action:</b> HOLD EXISTING ORDER (<code>{dist_pct:+.2f}%</code> away from fill — do not duplicate)\n🎯 <b>Active Limit Ticket:</b> {format_ticket(existing)}"
    ai_note = f"{ticker}: Holding active bid ₦{active_lp:,.2f} ({dist_pct:+.2f}% from ₦{price:,.2f}, {existing['tif']}), sentiment {sentiment}."
    return block, ai_note

def generate_morning_verdict(asi: float, asi_chg: float, ai_notes: list) -> str:
    prompt = f"NGX All-Share Index (ASI): {asi:,.2f} ({asi_chg:+.2f}%)\nWatchlist DCA & Portfolio Status:\n" + "\n".join(f"- {n}" for n in ai_notes)
    sys_msg = (
        "You are a disciplined Nigerian Exchange (NGX) DCA portfolio strategist. "
        "Review the 4 watchlist positions (including the user's actual holdings, avg cost, and P&L) and write a crisp 3-4 line Morning Trade Verdict: "
        "1) Name the #1 priority ticker to focus on today and why (e.g., averaging down a drawdown or adding to strength), "
                "2) Summarize which open orders should simply be held without adding new ones."
    )
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": prompt}
        ],
        temperature=0.3,
        max_tokens=190
    )
    return html.escape(get_ai_text(response))

def analyze_ticker(ticker: str, quote: dict, history: dict, active_orders: dict, portfolio: dict, all_headlines: list) -> tuple:
    price = float(quote.get("price", quote.get("last_price", quote.get("close", 0))))
    prev_close = float(quote.get("previous_close", price))
    change_pct = float(quote.get("change_percent", quote.get("change_pct", 0)))
    volume = float(quote.get("volume", 0))

    budget = float(portfolio.get("budgets", {}).get(ticker, DEFAULT_BUDGET_NGN))
    sma_20, rsi_14 = update_and_get_technicals(ticker, price, history)
    ngx_floor = round_ngx_tick(prev_close * 0.90)
    ngx_ceiling = round_ngx_tick(prev_close * 1.10)

    holding_line, holding_summary = format_holding_line(ticker, price, portfolio)
    news_summary, sentiment = summarize_news(ticker, all_headlines)
    dca_block, ai_note = evaluate_dca_state(ticker, price, prev_close, sma_20, volume, sentiment, active_orders, budget)

    lines = [
        f"📊 <b>{ticker}</b> — ₦{price:,.2f} ({change_pct:+.2f}%)",
        holding_line,
        f"• <b>Stats:</b> Prev Close: <code>₦{prev_close:,.2f}</code> | Vol: <code>{volume:,.0f}</code>",
        f"• <b>Technicals:</b> RSI: <code>{rsi_14}</code> | SMA: <code>₦{sma_20:,.2f}</code>",
        f"• <b>NGX Band:</b> ₦{ngx_floor:,.2f} – ₦{ngx_ceiling:,.2f}",
        dca_block,
        f"📰 <b>News:</b>\n{news_summary}\n"
    ]
    return "\n".join(lines), f"{ai_note} Holdings: {holding_summary}."

def send_telegram_report():
    history = load_json(HISTORY_FILE, {})
    active_orders = load_json(ORDERS_FILE, {})
    portfolio = load_json(PORTFOLIO_FILE, {"holdings": {}, "budgets": {}, "trades_log": [], "last_update_id": 0})

    print("Checking Telegram inbox for user messages...")
    process_telegram_inbox(portfolio, active_orders)

    print("Fetching NGX market data...")
    headers = {"Authorization": f"Bearer {NGX_API_KEY}"}
    mkt_res = requests.get(f"{NGX_BASE_URL}/market/snapshot", headers=headers).json()
    mkt = mkt_res.get("data", {})

    comp_res = requests.get(f"{NGX_BASE_URL}/companies", headers=headers).json()
    all_stocks = comp_res.get("data", [])
    if isinstance(all_stocks, dict):
        all_stocks = all_stocks.get("data", [])
    quotes_map = {item.get("symbol", item.get("ticker")): item for item in all_stocks if isinstance(item, dict)}

    print("Fetching Nigerian financial RSS feeds...")
    all_headlines = fetch_nigerian_rss_headlines()

    asi = float(mkt.get("asi", 0))
    asi_chg = float(mkt.get("asi_change_percent", mkt.get("asi_change_pct", 0)))
    vol = float(mkt.get("volume", 0))

    total_invested = 0.0
    total_value = 0.0
    for t in WATCHLIST:
        pos = portfolio.get("holdings", {}).get(t, {})
        u = float(pos.get("units", 0))
        c = float(pos.get("total_cost", 0))
        p = float(quotes_map.get(t, {}).get("price", 0))
        total_invested += c
        total_value += (u * p)

    port_header = ""
    if total_invested > 0:
        tot_pnl = total_value - total_invested
        tot_pct = (tot_pnl / total_invested) * 100
        p_icon = "🟢" if tot_pnl >= 0 else "🔴"
        port_header = f"💼 <b>Portfolio:</b> ₦{total_value:,.2f} / ₦{total_invested:,.2f} ({p_icon} <b>{tot_pct:+.2f}%</b> | ₦{tot_pnl:+,.2f})\n"

    report = [
        "🇳🇬 <b>NGX DCA DESK — DAILY BRIEF &amp; PORTFOLIO TRACKER</b>",
        f"📈 <b>ASI:</b> {asi:,.2f} ({asi_chg:+.2f}%) | <b>Vol:</b> {vol:,.0f}",
        port_header + "━━━━━━━━━━━━━━━━━━━━"
    ]

    ai_notes = []
    for ticker in WATCHLIST:
        try:
            block, note = analyze_ticker(ticker, quotes_map[ticker], history, active_orders, portfolio, all_headlines)
            report.append(block)
            report.append("━━━━━━━━━━━━━━━━━━━━")
            ai_notes.append(note)
        except Exception as e:
            report.append(f"⚠️ <b>{ticker}:</b> Error ({html.escape(str(e))})\n")

    print("Generating AI Morning Trade Verdict...")
    verdict = generate_morning_verdict(asi, asi_chg, ai_notes)
    report.append(f"🧠 <b>AI MORNING TRADE VERDICT</b>\n{verdict}\n")
    report.append("━━━━━━━━━━━━━━━━━━━━")
    report.append("💬 <i>Reply anytime (e.g. \"Bought 10 MTNN at 796.50\") — processed on next run.</i>")

    save_json(HISTORY_FILE, history)
    save_json(ORDERS_FILE, active_orders)
    save_json(PORTFOLIO_FILE, portfolio)

    res = send_tg_message("\n".join(report))
    print("Telegram response:", res.get("ok"), res.get("description", ""))

if __name__ == "__main__":
    try:
        send_telegram_report()
    except Exception:
        traceback.print_exc()


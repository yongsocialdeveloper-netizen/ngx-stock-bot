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
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

client = OpenAI()

WATCHLIST = ["FIRSTHOLDCO", "MTNN", "NGXGROUP", "SEPLAT"]
TICKER_KEYWORDS = {
    "FIRSTHOLDCO": ["firsthold", "first holdco", "first bank", "firstbank", "fbn"],
    "MTNN": ["mtn", "mtnn", "mtn nigeria"],
    "NGXGROUP": ["ngx", "nigerian exchange", "ngxgroup"],
    "SEPLAT": ["seplat", "seplat energy"]
}
BUDGET_PER_STOCK_NGN = 5000
HISTORY_FILE = "price_history.json"
ORDERS_FILE = "active_orders.json"

def round_ngx_tick(price: float) -> float:
    if price >= 100.00:
        return round(round(price / 0.10) * 0.10, 2)
    elif price >= 5.00:
        return round(round(price / 0.05) * 0.05, 2)
    return round(price, 2)

def load_json(filepath: str) -> dict:
    if os.path.exists(filepath):
        with open(filepath, "r") as f:
            return json.load(f)
    return {}

def save_json(filepath: str, data: dict):
    with open(filepath, "w") as f:
        json.dump(data, f, indent=2)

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
    text = next(iter(response.choices)).message.content.strip()
    sentiment = "Neutral"
    for label in ["Bullish", "Bearish", "Neutral"]:
        if label.lower() in text.lower().splitlines()[-1]:
            sentiment = label
            break
    return html.escape(text), sentiment

def choose_tif(current_price: float, buy_limit: float, volume: float) -> tuple:
    discount_pct = ((current_price - buy_limit) / current_price) * 100 if current_price > 0 else 0
    if discount_pct <= 1.0 and volume >= 500000:
        return "Good Till End of Day", 1
    elif discount_pct <= 2.5 and volume >= 100000:
        return "Good Till 3 Days", 3
    else:
        return "Good Till 1 Week", 7

def build_new_order(ticker: str, price: float, prev_close: float, sma_20: float, volume: float, base_ref: float = None) -> dict:
    ngx_floor = round_ngx_tick(prev_close * 0.90)
    ref = base_ref if base_ref else price
    raw_limit = min(ref * 0.985, sma_20)
    buy_limit = max(round_ngx_tick(raw_limit), ngx_floor)
    tif_label, tif_days = choose_tif(price, buy_limit, volume)
    today = datetime.now()
    expires_on = (today + timedelta(days=tif_days)).strftime("%Y-%m-%d")

    if 0 < buy_limit <= BUDGET_PER_STOCK_NGN:
        units = int(BUDGET_PER_STOCK_NGN // buy_limit)
        is_fractional = False
    else:
        units = round(BUDGET_PER_STOCK_NGN / buy_limit, 4) if buy_limit > 0 else 0
        is_fractional = True

    return {
        "limit_price": buy_limit,
        "units": units,
        "is_fractional": is_fractional,
        "tif": tif_label,
        "created_at": today.strftime("%Y-%m-%d"),
        "expires_on": expires_on,
        "tranche": 1
    }

def format_ticket(order: dict) -> str:
    lp = order["limit_price"]
    units = order["units"]
    if order["is_fractional"]:
        return f"<code>1 unit @ ₦{lp:,.2f}</code> <i>(exceeds ₦5k budget; {units} fractional units)</i> | <b>{order['tif']}</b> (exp {order['expires_on']})"
    total = units * lp
    return f"<code>{units:,} units @ ₦{lp:,.2f}</code> (Total: ₦{total:,.2f}) | <b>{order['tif']}</b> (exp {order['expires_on']})"

def evaluate_dca_state(ticker: str, price: float, prev_close: float, sma_20: float, volume: float, sentiment: str, active_orders: dict) -> tuple:
    today_str = datetime.now().strftime("%Y-%m-%d")
    existing = active_orders.get(ticker)

    if not existing:
        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume)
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
            block = f"✅ <b>Previous Order FILLED</b> @ <code>₦{active_lp:,.2f}</code>\n⏸️ <b>Action:</b> HOLD CASH — Do not set Tranche #{next_tranche} yet due to Bearish news flow."
            ai_note = f"{ticker}: Tranche #{next_tranche-1} FILLED at ₦{active_lp:,.2f}; holding off next order due to Bearish sentiment."
            return block, ai_note

        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume, base_ref=active_lp * 0.98)
        new_ord["tranche"] = next_tranche
        active_orders[ticker] = new_ord
        block = f"✅ <b>Previous Order FILLED</b> @ <code>₦{active_lp:,.2f}</code>\n➕ <b>Action:</b> ADD DCA TRANCHE #{next_tranche}\n🎯 <b>New Limit Ticket:</b> {format_ticket(new_ord)}"
        ai_note = f"{ticker}: Previous limit FILLED at ₦{active_lp:,.2f}; added Tranche #{next_tranche} at ₦{new_ord['limit_price']:,.2f} ({new_ord['tif']})."
        return block, ai_note

    if is_expired or dist_pct > 5.0:
        reason = "TIF expired" if is_expired else f"price moved +{dist_pct:.1f}% above bid"
        if sentiment == "Bearish":
            block = f"⏳ <b>Active Order:</b> {format_ticket(existing)}\n⏸️ <b>Action:</b> HOLD / DO NOT CHASE ({reason}; sentiment is Bearish—keep bid low)."
            ai_note = f"{ticker}: Active bid ₦{active_lp:,.2f} ({reason}), holding low due to Bearish sentiment."
            return block, ai_note

        new_ord = build_new_order(ticker, price, prev_close, sma_20, volume)
        new_ord["tranche"] = existing.get("tranche", 1)
        active_orders[ticker] = new_ord
        block = f"🔄 <b>Action:</b> REPLACE ORDER ({reason})\n🎯 <b>Updated Limit Ticket:</b> {format_ticket(new_ord)}"
        ai_note = f"{ticker}: Replaced order ({reason}) to ₦{new_ord['limit_price']:,.2f} ({new_ord['tif']})."
        return block, ai_note

    block = f"⏳ <b>Action:</b> HOLD EXISTING ORDER (<code>{dist_pct:+.2f}%</code> away from fill — do not duplicate)\n🎯 <b>Active Limit Ticket:</b> {format_ticket(existing)}"
    ai_note = f"{ticker}: Holding active bid ₦{active_lp:,.2f} ({dist_pct:+.2f}% from ₦{price:,.2f}, {existing['tif']}), sentiment {sentiment}."
    return block, ai_note

def generate_morning_verdict(asi: float, asi_chg: float, ai_notes: list) -> str:
    prompt = f"NGX All-Share Index (ASI): {asi:,.2f} ({asi_chg:+.2f}%)\nWatchlist DCA Status:\n" + "\n".join(f"- {n}" for n in ai_notes)
    sys_msg = "You are a disciplined Nigerian Exchange (NGX) DCA portfolio strategist. Review the 4 watchlist positions and write a crisp 3-4 line Morning Trade Verdict: 1) Name the #1 priority ticker to focus on today and why, 2) Summarize which open orders should simply be held without adding new ones."
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": prompt}
        ],
        temperature=0.3,
        max_tokens=180
    )
    return html.escape(next(iter(response.choices)).message.content.strip())

def analyze_ticker(ticker: str, quote: dict, history: dict, active_orders: dict, all_headlines: list) -> tuple:
    price = float(quote.get("price", quote.get("last_price", quote.get("close", 0))))
    prev_close = float(quote.get("previous_close", price))
    change_pct = float(quote.get("change_percent", quote.get("change_pct", 0)))
    volume = float(quote.get("volume", 0))

    sma_20, rsi_14 = update_and_get_technicals(ticker, price, history)
    ngx_floor = round_ngx_tick(prev_close * 0.90)
    ngx_ceiling = round_ngx_tick(prev_close * 1.10)

    news_summary, sentiment = summarize_news(ticker, all_headlines)
    dca_block, ai_note = evaluate_dca_state(ticker, price, prev_close, sma_20, volume, sentiment, active_orders)

    lines = [
        f"📊 <b>{ticker}</b> — ₦{price:,.2f} ({change_pct:+.2f}%)",
        f"• <b>Stats:</b> Prev Close: <code>₦{prev_close:,.2f}</code> | Vol: <code>{volume:,.0f}</code>",
        f"• <b>Technicals:</b> RSI: <code>{rsi_14}</code> | SMA: <code>₦{sma_20:,.2f}</code>",
        f"• <b>NGX Band:</b> ₦{ngx_floor:,.2f} – ₦{ngx_ceiling:,.2f}",
        dca_block,
        f"📰 <b>News:</b>\n{news_summary}\n"
    ]
    return "\n".join(lines), ai_note

def send_telegram_report():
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
    history = load_json(HISTORY_FILE)
    active_orders = load_json(ORDERS_FILE)

    asi = float(mkt.get("asi", 0))
    asi_chg = float(mkt.get("asi_change_percent", mkt.get("asi_change_pct", 0)))
    vol = float(mkt.get("volume", 0))

    report = [
        "🇳🇬 <b>NGX DCA DESK — DAILY BRIEF &amp; ORDER TRACKER</b>",
        f"📈 <b>ASI:</b> {asi:,.2f} ({asi_chg:+.2f}%) | <b>Vol:</b> {vol:,.0f}\n",
        "━━━━━━━━━━━━━━━━━━━━"
    ]

    ai_notes = []
    for ticker in WATCHLIST:
        try:
            block, note = analyze_ticker(ticker, quotes_map[ticker], history, active_orders, all_headlines)
            report.append(block)
            report.append("━━━━━━━━━━━━━━━━━━━━")
            ai_notes.append(note)
        except Exception as e:
            report.append(f"⚠️ <b>{ticker}:</b> Error ({html.escape(str(e))})\n")

    print("Generating AI Morning Trade Verdict...")
    verdict = generate_morning_verdict(asi, asi_chg, ai_notes)
    report.append(f"🧠 <b>AI MORNING TRADE VERDICT</b>\n{verdict}\n")
    report.append("━━━━━━━━━━━━━━━━━━━━")
    report.append("⚡ <b>Usage:</b> Only <code>2 / 3,000</code> NGN Market API calls used this run")

    save_json(HISTORY_FILE, history)
    save_json(ORDERS_FILE, active_orders)

    res = requests.post(
        f"{TG_BASE_URL}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID, "text": "\n".join(report), "parse_mode": "HTML"}
    ).json()
    print("Telegram response:", res.get("ok"), res.get("description", ""))

if __name__ == "__main__":
    try:
        send_telegram_report()
    except Exception:
        traceback.print_exc()

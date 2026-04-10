import os
import json
import logging
import requests
from flask import Flask, request, jsonify
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from apscheduler.schedulers.background import BackgroundScheduler
from functools import wraps
from tradovate import authenticate, get_account_id, place_bracket_order, place_t2_order, move_stop_to_breakeven, close_position
from tradovate_ws import tradovate_ws, register_fill_callback, track_order

load_dotenv()

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DISCORD_WEBHOOK_URL  = os.getenv("DISCORD_WEBHOOK_URL")   # 30m swing signals channel
DISCORD_BRIEFING_URL = os.getenv("DISCORD_BRIEFING_URL")  # calendar / briefing channel
DISCORD_INTRADAY_URL = os.getenv("DISCORD_INTRADAY_URL")  # 5m intraday signals channel
DISCORD_OPTIONS_URL  = os.getenv("DISCORD_OPTIONS_URL")   # index options signals channel
WEBHOOK_SECRET       = os.getenv("WEBHOOK_SECRET")

# Instruments supported for direct Tradovate execution
TRADOVATE_INSTRUMENTS = {"MES1!", "MYM1!", "MNQ1!", "MCL1!", "MGC1!"}

# Per-instrument contract quantity
# Override via env vars e.g. TRADOVATE_QTY_MNQ=2, TRADOVATE_QTY_MYM=4
TRADOVATE_QTY_MAP = {
    "MNQ1!": int(os.getenv("TRADOVATE_QTY_MNQ", 2)),
    "MYM1!": int(os.getenv("TRADOVATE_QTY_MYM", 4)),
    "MES1!": int(os.getenv("TRADOVATE_QTY_MES", 1)),
    "MCL1!": int(os.getenv("TRADOVATE_QTY_MCL", 1)),
    "MGC1!": int(os.getenv("TRADOVATE_QTY_MGC", 1)),
}

ET = ZoneInfo("America/New_York")

# ─────────────────────────────────────────────
# IP WHITELISTING
# TradingView webhook IPs — update if they change
# https://www.tradingview.com/support/solutions/43000529348
# ─────────────────────────────────────────────
TRADINGVIEW_IPS = {
    "52.89.214.238",
    "34.212.75.30",
    "54.218.53.128",
    "52.32.178.7",
}

ENABLE_IP_WHITELIST = os.getenv("ENABLE_IP_WHITELIST", "false").lower() == "true"

def check_ip():
    """Block requests from IPs not in the TradingView whitelist."""
    if not ENABLE_IP_WHITELIST:
        return None
    # Support proxied IPs (Render uses a proxy)
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    # X-Forwarded-For can be a comma separated list — take the first
    ip = ip.split(",")[0].strip()
    if ip not in TRADINGVIEW_IPS:
        app.logger.warning(f"Blocked request from unauthorized IP: {ip}")
        return jsonify({"error": "forbidden"}), 403
    return None


# ─────────────────────────────────────────────
# RATE LIMITING
# Simple in-memory rate limiter
# Max 10 requests per minute per IP
# ─────────────────────────────────────────────
from collections import defaultdict
import time

_rate_limit_store = defaultdict(list)
RATE_LIMIT        = int(os.getenv("RATE_LIMIT", 10))       # requests
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", 60)) # seconds

def check_rate_limit():
    """Simple sliding window rate limiter."""
    ip  = request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()
    now = time.time()

    # Clean old entries outside the window
    _rate_limit_store[ip] = [t for t in _rate_limit_store[ip] if now - t < RATE_LIMIT_WINDOW]

    if len(_rate_limit_store[ip]) >= RATE_LIMIT:
        app.logger.warning(f"Rate limit exceeded for IP: {ip}")
        return jsonify({"error": "rate limit exceeded"}), 429

    _rate_limit_store[ip].append(now)
    return None


# ─────────────────────────────────────────────
# PAYLOAD VALIDATION
# Required fields for a valid signal
# ─────────────────────────────────────────────
REQUIRED_FIELDS = {"ticker", "side", "entry", "stop", "target1", "target2"}
VALID_SIDES     = {"BUY", "SELL"}
VALID_TICKERS   = TRADOVATE_INSTRUMENTS | {"SPY", "QQQ", "DIA"}

def validate_payload(data: dict) -> tuple[bool, str]:
    """Validate incoming signal payload."""
    # Check required fields present
    missing = REQUIRED_FIELDS - data.keys()
    if missing:
        return False, f"Missing required fields: {missing}"

    # Check side is valid
    side = str(data.get("side", "")).upper()
    if side not in VALID_SIDES:
        return False, f"Invalid side: {side}"

    # Check numeric fields are actually numeric
    for field in ("entry", "stop", "target1", "target2"):
        try:
            float(data[field])
        except (TypeError, ValueError):
            return False, f"Field '{field}' must be numeric"

    # Check stop makes sense relative to entry
    entry  = float(data["entry"])
    stop   = float(data["stop"])
    target1 = float(data["target1"])

    if side == "BUY" and stop >= entry:
        return False, "Stop must be below entry for BUY signals"
    if side == "SELL" and stop <= entry:
        return False, "Stop must be above entry for SELL signals"
    if side == "BUY" and target1 <= entry:
        return False, "Target1 must be above entry for BUY signals"
    if side == "SELL" and target1 >= entry:
        return False, "Target1 must be below entry for SELL signals"

    return True, ""

# ─────────────────────────────────────────────
# RISK MANAGEMENT STATE
# ─────────────────────────────────────────────
risk_state = {
    "daily_loss":        0.0,  # cumulative loss today in dollars
    "consecutive_losses": 0,   # current consecutive loss streak
    "trading_paused":    False, # whether trading is paused
    "pause_reason":      "",   # reason for pause
    "last_reset":        None, # date of last daily reset
    "trade_history":     [],   # list of recent trade outcomes
}

DAILY_LOSS_LIMIT       = float(os.getenv("DAILY_LOSS_LIMIT", 200))
CONSECUTIVE_LOSS_LIMIT = int(os.getenv("CONSECUTIVE_LOSS_LIMIT", 3))
NEWS_WINDOW_MINUTES    = int(os.getenv("NEWS_WINDOW_MINUTES", 30))

# ─────────────────────────────────────────────
# HIGH IMPACT NEWS TIMES (ET)
# Format: (hour, minute) — add to this list as needed
# These are recurring weekly/monthly events
# ─────────────────────────────────────────────
RECURRING_NEWS = [
    # NFP — first Friday of month 8:30am ET
    # CPI — usually mid month 8:30am ET
    # Fed rate decision — 2:00pm ET
    # These are handled dynamically via the economic calendar API
]

# ─────────────────────────────────────────────
# ECONOMIC CALENDAR
# Uses free tradingeconomics or fallback to hardcoded dates
# ─────────────────────────────────────────────
_news_cache = {
    "events":     [],
    "fetched_at": None,
}

def fetch_economic_calendar() -> list:
    """
    Fetch today's high impact economic events.
    Uses RapidAPI Economic Calendar if key is available,
    otherwise falls back to hardcoded high impact times.
    Returns list of dicts: {time: datetime, title: str, forecast: str, previous: str}
    """
    now   = datetime.now(tz=ET)
    today = now.date()

    # Refresh cache once per day
    if _news_cache["fetched_at"] and _news_cache["fetched_at"].date() == today:
        return _news_cache["events"]

    events = []

    # Try RapidAPI first
    try:
        api_key = os.getenv("RAPIDAPI_KEY")
        if api_key:
            resp = requests.get(
                "https://ultimate-economic-calendar.p.rapidapi.com/economic-events/tradingview",
                headers={
                    "Content-Type":    "application/json",
                    "X-RapidAPI-Key":  api_key,
                    "X-RapidAPI-Host": "ultimate-economic-calendar.p.rapidapi.com",
                },
                params={"countries": "US"},
                timeout=5
            )
            if resp.ok:
                data   = resp.json()
                result = data.get("result", [])
                app.logger.info(f"RapidAPI returned {len(result)} total US events")
                for event in result:
                    try:
                        dt         = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(ET)
                        title      = event.get("title", event.get("indicator", "High Impact Event"))
                        forecast   = str(event.get("forecast", "—")) if event.get("forecast") is not None else "—"
                        previous   = str(event.get("previous", "—")) if event.get("previous") is not None else "—"
                        importance = int(event.get("importance", -1))
                        # importance >= 1 = meaningful market moving events
                        # importance == 2 = major releases like NFP
                        if importance >= 1 and dt.date() == today:
                            events.append({
                                "time":       dt,
                                "title":      title,
                                "forecast":   forecast,
                                "previous":   previous,
                                "importance": importance,
                            })
                    except Exception:
                        pass

                if events:
                    app.logger.info(f"Loaded {len(events)} high impact events from RapidAPI")
                    _news_cache["events"]     = events
                    _news_cache["fetched_at"] = now
                    return events

    except Exception as e:
        app.logger.warning(f"RapidAPI calendar failed: {e} — using hardcoded times")

    # Fallback — hardcoded recurring high impact times
    recurring = [
        (8,  30, "Major Economic Release (8:30am ET)"),
        (10,  0, "Major Economic Release (10:00am ET)"),
        (14,  0, "Fed Rate Decision / FOMC"),
        (14, 30, "Fed Press Conference"),
    ]

    for hour, minute, title in recurring:
        events.append({
            "time":     datetime(today.year, today.month, today.day, hour, minute, tzinfo=ET),
            "title":    title,
            "forecast": "—",
            "previous": "—",
        })

    _news_cache["events"]     = events
    _news_cache["fetched_at"] = now
    app.logger.info(f"Economic calendar loaded: {len(events)} events today (hardcoded fallback)")
    return events


def is_near_news(signal_time: datetime) -> tuple[bool, str]:
    """Check if signal is within NEWS_WINDOW_MINUTES of a high impact event."""
    events = fetch_economic_calendar()
    window = timedelta(minutes=NEWS_WINDOW_MINUTES)

    for event in events:
        diff = abs(signal_time - event["time"])
        if diff <= window:
            return True, f"Near {event['title']} at {event['time'].strftime('%H:%M ET')}"
    return False, ""


# ─────────────────────────────────────────────
# OPENING RANGE FILTER
# Skip signals between 9:30-9:45am ET
# ─────────────────────────────────────────────
def is_opening_range(signal_time: datetime) -> bool:
    """Returns True if signal is in the 9:30-9:45am ET opening range."""
    et_time = signal_time.astimezone(ET)
    if et_time.hour == 9 and 30 <= et_time.minute < 45:
        return True
    return False


# ─────────────────────────────────────────────
# DAILY RESET
# ─────────────────────────────────────────────
def check_daily_reset():
    """Reset daily loss counter at start of each trading day."""
    today = datetime.now(tz=ET).date()
    if risk_state["last_reset"] != today:
        risk_state["daily_loss"]         = 0.0
        risk_state["consecutive_losses"] = 0
        risk_state["last_reset"]         = today
        if risk_state["trading_paused"] and "Daily loss" in risk_state["pause_reason"]:
            risk_state["trading_paused"] = False
            risk_state["pause_reason"]   = ""
            app.logger.info("Daily reset — trading resumed")
            send_discord_notification("🔄 Daily Reset", "Trading resumed for new session.", 0x00C851)


# ─────────────────────────────────────────────
# RISK CHECKS
# ─────────────────────────────────────────────
def check_risk(signal_time: datetime) -> tuple[bool, str]:
    """
    Run all risk checks. Returns (ok, reason).
    ok=True means signal can proceed.
    ok=False means signal should be blocked.
    """
    check_daily_reset()

    # 1. Trading paused
    if risk_state["trading_paused"]:
        return False, f"Trading paused: {risk_state['pause_reason']}"

    # 2. Opening range filter
    if is_opening_range(signal_time):
        return False, "Opening range filter (9:30-9:45am ET)"

    # 3. News filter
    near_news, news_reason = is_near_news(signal_time)
    if near_news:
        return False, news_reason

    return True, ""


def record_loss(amount: float):
    """Record a loss and check if limits are breached."""
    risk_state["daily_loss"]         += amount
    risk_state["consecutive_losses"] += 1
    risk_state["trade_history"].append({"outcome": "loss", "amount": amount, "time": datetime.now(tz=ET).isoformat()})

    app.logger.warning(f"Loss recorded: ${amount} | Daily: ${risk_state['daily_loss']} | Consecutive: {risk_state['consecutive_losses']}")

    # Check daily loss limit
    if risk_state["daily_loss"] >= DAILY_LOSS_LIMIT:
        risk_state["trading_paused"] = True
        risk_state["pause_reason"]   = f"Daily loss limit hit (${risk_state['daily_loss']:.2f})"
        send_discord_notification("🛑 Daily Loss Limit Hit", f"Trading paused for today.\nTotal loss: **${risk_state['daily_loss']:.2f}**\nLimit: **${DAILY_LOSS_LIMIT}**", 0xFF4444)

    # Check consecutive loss circuit breaker
    elif risk_state["consecutive_losses"] >= CONSECUTIVE_LOSS_LIMIT:
        risk_state["trading_paused"] = True
        risk_state["pause_reason"]   = f"{risk_state['consecutive_losses']} consecutive losses"
        send_discord_notification("⚡ Circuit Breaker Triggered", f"Trading paused after **{risk_state['consecutive_losses']} consecutive losses**.\nReview before resuming.", 0xFF8800)


def record_win():
    """Record a win and reset consecutive loss counter."""
    risk_state["consecutive_losses"] = 0
    risk_state["trade_history"].append({"outcome": "win", "time": datetime.now(tz=ET).isoformat()})


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────
def parse_signal_time(ts) -> datetime:
    if not ts:
        return datetime.now(tz=timezone.utc)
    try:
        return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc)
    except Exception:
        return datetime.now(tz=timezone.utc)


def parse_signal_time_str(ts) -> str:
    dt = parse_signal_time(ts)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def verify_secret() -> bool:
    if not WEBHOOK_SECRET:
        return True
    incoming = request.headers.get("X-Webhook-Secret") or request.args.get("secret")
    return incoming == WEBHOOK_SECRET


def send_discord_notification(title: str, message: str, color: int = 0x00C851):
    """Send a system notification to the briefing/calendar Discord channel."""
    if not DISCORD_BRIEFING_URL:
        app.logger.warning("DISCORD_BRIEFING_URL is not set — notification not sent")
        return
    embed = {
        "embeds": [{
            "title":       title,
            "description": message,
            "color":       color,
            "footer":      {"text": "SSMB Risk Manager"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
    except Exception as e:
        app.logger.error(f"Discord notification failed: {e}")


def send_to_briefing_channel(embed: dict):
    """Send any embed to the briefing/calendar channel."""
    if not DISCORD_BRIEFING_URL:
        app.logger.warning("DISCORD_BRIEFING_URL is not set")
        return
    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
    except requests.RequestException as e:
        app.logger.error(f"Briefing channel delivery failed: {e}")


# ─────────────────────────────────────────────
# DISCORD SIGNAL EMBED
# ─────────────────────────────────────────────
def format_discord_embed(data: dict, blocked: bool = False, block_reason: str = "") -> dict:
    side        = data.get("side", "UNKNOWN")
    ticker      = data.get("ticker", "?")
    entry       = data.get("entry")
    stop        = data.get("stop")
    target1     = data.get("target1")
    target2     = data.get("target2")
    strength    = data.get("signal_strength")
    adx         = data.get("adx", "—")
    key_level   = data.get("key_level", "")
    interval    = data.get("interval", "?")
    ts          = data.get("time")
    option_type = data.get("option_type", "")
    vol_regime  = data.get("vol_regime", "")
    strike      = data.get("suggested_strike", "")
    delta_tier  = data.get("delta_tier", "")
    dte_min     = data.get("dte_min", "")
    dte_max     = data.get("dte_max", "")

    is_buy   = side.upper() == "BUY"
    color    = 0x00C851 if (is_buy and not blocked) else 0xFF4444 if not blocked else 0x888888
    arrow    = "🟢" if (is_buy and not blocked) else "🔴" if not blocked else "⛔"
    stars    = {5: "★★★★★", 4: "★★★★", 3: "★★★", 2: "★★", 1: "★"}.get(int(strength), "—") if strength is not None else "—"
    time_str = parse_signal_time_str(ts)

    # Options signal title includes option type
    if option_type:
        title = f"{arrow}  {option_type} — {ticker}  ({interval}m)"
    else:
        title = f"{arrow}  {side} — {ticker}  ({interval}m)"
    if blocked:
        title += "  [BLOCKED]"

    fields = [
        {"name": "Entry",    "value": str(entry),   "inline": True},
        {"name": "Stop",     "value": str(stop),    "inline": True},
        {"name": "T1",       "value": str(target1), "inline": True},
        {"name": "T2",       "value": str(target2), "inline": True},
        {"name": "ADX",      "value": str(adx),     "inline": True},
        {"name": "Strength", "value": stars,        "inline": True},
    ]

    # Options-specific fields
    if option_type:
        if strike:
            fields.append({"name": "Strike",     "value": str(strike),                          "inline": True})
        if delta_tier:
            fields.append({"name": "Delta",      "value": delta_tier,                            "inline": True})
        if dte_min and dte_max:
            fields.append({"name": "DTE",        "value": f"{dte_min}–{dte_max} days",           "inline": True})
        if vol_regime:
            vol_icon = "📈" if "expand" in vol_regime.lower() else "📉" if "contract" in vol_regime.lower() else "➡️"
            fields.append({"name": "IV Regime",  "value": f"{vol_icon} {vol_regime}",            "inline": True})

    if key_level:
        fields.append({"name": "Key Level", "value": key_level, "inline": True})

    if blocked and block_reason:
        fields.append({"name": "⛔ Blocked Reason", "value": block_reason, "inline": False})

    fields.append({"name": "Time", "value": time_str, "inline": False})

    return {
        "embeds": [{
            "title":  title,
            "color":  color,
            "fields": fields,
            "footer": {"text": "SSMB • TradingView"}
        }]
    }


def send_to_discord(embed: dict, interval: str = "30", option_type: str = "") -> bool:
    """Route signal to correct Discord channel based on timeframe and type."""
    if option_type and DISCORD_OPTIONS_URL:
        url = DISCORD_OPTIONS_URL
    elif str(interval) == "5" and DISCORD_INTRADAY_URL:
        url = DISCORD_INTRADAY_URL
    elif DISCORD_WEBHOOK_URL:
        url = DISCORD_WEBHOOK_URL
    else:
        app.logger.error("No Discord webhook URL configured")
        return False
    try:
        resp = requests.post(url, json=embed, timeout=5)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        app.logger.error(f"Discord delivery failed: {e}")
        return False


# ─────────────────────────────────────────────
# TRADOVATE ORDER EXECUTION
# ─────────────────────────────────────────────

# Track open orders for breakeven and T2 management
# Format: {ticker: {"order_id": int, "entry": float, "stop": float, "target1": float, "target2": float, "side": str, "qty": int}}
_open_orders = {}


def reconcile_position(ticker: str) -> bool:
    """
    Cross-check in-memory state against Tradovate's actual position.
    If the app thinks a position is open but Tradovate shows net qty == 0,
    clear the stale state so the next signal can proceed.
    Returns True if a stale position was cleared, False otherwise.
    """
    if ticker not in _open_orders:
        return False

    try:
        from tradovate import get_positions, get_active_contract_name
        active_symbol = get_active_contract_name(ticker)
        positions     = get_positions()

        # Tradovate position objects have a 'contractId' (int) and sometimes 'contractName'
        # Match on contractName if available, else fall back to string comparison
        clean_active = active_symbol.upper().replace("1!", "").replace("!", "")
        live_position = None
        for p in positions:
            contract_name = str(p.get("contractName") or p.get("symbol") or "").upper()
            if not contract_name:
                continue
            clean_contract = contract_name.replace("1!", "").replace("!", "")
            if clean_active == clean_contract or clean_active in clean_contract or clean_contract in clean_active:
                live_position = p
                break

        net_pos = int(live_position.get("netPos", 0)) if live_position else 0

        if net_pos == 0:
            app.logger.warning(
                f"Reconciliation: {ticker} shows open in memory but Tradovate netPos={net_pos} — clearing stale state"
            )
            _open_orders.pop(ticker, None)
            send_discord_notification(
                f"🔄 Position Reconciled — {ticker}",
                f"Stale in-memory position cleared.\nTradovate shows no open position for **{active_symbol}**.",
                0xFF8800,
            )
            return True

        app.logger.info(f"Reconciliation: {ticker} confirmed open — netPos={net_pos}")
        return False

    except Exception as e:
        app.logger.error(f"Reconciliation check failed for {ticker}: {e}")
        return False


def forward_to_tradovate(data: dict) -> bool:
    """Place a bracket order directly on Tradovate."""
    ticker  = data.get("ticker", "")
    side    = data.get("side", "").upper()
    stop    = data.get("stop")
    target1 = data.get("target1")
    target2 = data.get("target2")
    entry   = data.get("entry")

    if ticker not in TRADOVATE_INSTRUMENTS:
        app.logger.info(f"{ticker} not configured for Tradovate — skipping")
        return False

    if not all([side, stop, target1, target2, entry]):
        app.logger.error(f"Missing required fields for Tradovate order: {data}")
        return False

    # One position at a time per instrument
    # Reconcile first — clears stale state if position was manually closed in Tradovate
    if ticker in _open_orders:
        reconcile_position(ticker)

    if ticker in _open_orders:
        app.logger.info(f"Position already open for {ticker} — skipping signal")
        return False

    # Per-instrument contract quantity
    qty = TRADOVATE_QTY_MAP.get(ticker, int(os.getenv("TRADOVATE_QTY", 2)))

    try:
        result = place_bracket_order(
            symbol  = ticker,
            side    = side,
            qty     = qty,
            entry   = float(entry),
            stop    = float(stop),
            target1 = float(target1),
            target2 = float(target2),
        )

        order_id = result.get("orderId") or result.get("id")
        oso1_id  = result.get("oso1Id")   # T1 limit
        oso2_id  = result.get("oso2Id")   # stop

        if order_id:
            _open_orders[ticker] = {
                "order_id":      order_id,
                "entry":         float(entry),
                "stop":          float(stop),
                "target1":       float(target1),
                "target2":       float(target2),
                "side":          side,
                "qty":           qty,
                "stop_order_id": oso2_id,   # track stop ID for cancellation on T1
                "t1_order_id":   oso1_id,   # track T1 ID for cancellation on stop
            }
            track_order(order_id, ticker, side, float(entry), "entry")
        if oso1_id:
            track_order(oso1_id, ticker, side, float(entry), "target1")
        if oso2_id:
            track_order(oso2_id, ticker, side, float(entry), "stop")

        app.logger.info(f"Tradovate order placed: {ticker} {side} {qty}x | order_id={order_id}")
        return True

    except Exception as e:
        app.logger.error(f"Tradovate order failed for {ticker}: {e}")
        url = DISCORD_INTRADAY_URL if str(data.get("interval", "30")) == "5" else DISCORD_WEBHOOK_URL
        if url:
            embed = {
                "embeds": [{
                    "title":       f"🚨 Order Failed — {ticker}",
                    "description": f"Side: {side}\nError: {str(e)}",
                    "color":       0xFF0000,
                    "footer":      {"text": "SSMB Risk Manager"},
                    "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
                }]
            }
            try:
                requests.post(url, json=embed, timeout=5)
            except Exception:
                pass
        return False


# ─────────────────────────────────────────────
# ROUTES
# ─────────────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    # IP whitelist check
    ip_block = check_ip()
    if ip_block:
        return ip_block

    # Rate limit check
    rate_block = check_rate_limit()
    if rate_block:
        return rate_block

    # Secret check
    if not verify_secret():
        app.logger.warning("Rejected — invalid secret")
        return jsonify({"error": "unauthorized"}), 401

    # Parse JSON
    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception as e:
        app.logger.error(f"Failed to parse JSON: {e}")
        return jsonify({"error": "invalid JSON"}), 400

    # Payload validation
    valid, validation_error = validate_payload(data)
    if not valid:
        app.logger.warning(f"Invalid payload: {validation_error}")
        return jsonify({"error": validation_error}), 400

    app.logger.info(f"Received alert: {json.dumps(data)}")

    # Parse signal time
    signal_time = parse_signal_time(data.get("time"))

    # Run risk checks
    ok, block_reason = check_risk(signal_time)

    # Always post to Discord — blocked signals show in grey with reason
    embed = format_discord_embed(data, blocked=not ok, block_reason=block_reason)
    send_to_discord(embed, interval=data.get("interval", "30"), option_type=data.get("option_type", ""))

    if not ok:
        app.logger.warning(f"Signal blocked: {block_reason}")
        return jsonify({"status": "blocked", "reason": block_reason}), 200

    # Place order directly on Tradovate
    # Options signals are manual — only route futures instruments
    option_type = data.get("option_type", "")
    if not option_type:
        forward_to_tradovate(data)

    return jsonify({"status": "ok"}), 200


@app.route("/event", methods=["POST"])
def event():
    """
    Receives stop/target hit events.
    Used to track trade outcomes and trigger breakeven stop management.
    """
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception as e:
        return jsonify({"error": "invalid JSON"}), 400

    event_type = data.get("event", "").upper()
    ticker     = data.get("ticker", "")
    app.logger.info(f"Received event: {event_type} for {ticker}")

    if event_type == "STOP_HIT":
        try:
            loss = abs(float(data.get("entry", 0)) - float(data.get("level", 0)))
            record_loss(loss)
        except Exception:
            record_loss(0)
        _open_orders.pop(ticker, None)

    elif event_type == "TARGET1_FILLED":
        record_win()
        # Move stop to breakeven after T1
        order_info = _open_orders.get(ticker)
        if order_info:
            try:
                move_stop_to_breakeven(
                    symbol = ticker,
                    entry  = order_info["entry"],
                    side   = order_info["side"],
                )
                app.logger.info(f"Breakeven stop set for {ticker} at {order_info['entry']}")
                send_discord_notification(
                    f"🔒 Breakeven Set — {ticker}",
                    f"T1 filled — stop moved to breakeven at **{order_info['entry']}**",
                    0x00C851
                )
            except Exception as e:
                app.logger.error(f"Breakeven stop failed for {ticker}: {e}")

    elif event_type == "TARGET2_FILLED":
        record_win()
        _open_orders.pop(ticker, None)

    return jsonify({"status": "ok"}), 200


@app.route("/resume", methods=["POST"])
def resume():
    """Manually resume trading after a pause. Requires secret."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    risk_state["trading_paused"]     = False
    risk_state["pause_reason"]       = ""
    risk_state["consecutive_losses"] = 0

    send_discord_notification("✅ Trading Resumed", "Manual resume triggered.", 0x00C851)
    app.logger.info("Trading manually resumed")
    return jsonify({"status": "resumed"}), 200


@app.route("/clear_position/<ticker>", methods=["POST"])
def clear_position_route(ticker: str):
    """
    Manually clear a stale in-memory position for a ticker.
    Use after manually closing a position in Tradovate to unblock the signal handler.
    Requires webhook secret.
    Example: POST /clear_position/MNQ1!
    """
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    ticker = ticker.upper()

    if ticker not in _open_orders:
        return jsonify({"status": "not_found", "message": f"No open position tracked for {ticker}"}), 404

    cleared = dict(_open_orders.pop(ticker))
    app.logger.warning(f"Manual position clear: {ticker} | was: {cleared}")

    send_discord_notification(
        f"🗑️ Position Manually Cleared — {ticker}",
        f"In-memory position state for **{ticker}** was force-cleared via API.\nNext signal will proceed normally.",
        0xFF8800,
    )

    return jsonify({
        "status":  "cleared",
        "ticker":  ticker,
        "cleared": cleared,
    }), 200


@app.route("/positions", methods=["GET"])
def positions_route():
    """
    Returns current in-memory tracked positions.
    Useful for debugging reconciliation issues.
    """
    return jsonify({
        "tracked_positions": {
            ticker: {k: v for k, v in info.items()}
            for ticker, info in _open_orders.items()
        },
        "count": len(_open_orders),
    }), 200


# ─────────────────────────────────────────────
# MORNING BRIEFING
# ─────────────────────────────────────────────

def send_morning_briefing():
    """
    Posts a morning briefing to Discord at 7:30am ET
    showing today's high impact economic events and
    the suppression windows around them.
    """
    if not DISCORD_WEBHOOK_URL:
        return

    now   = datetime.now(tz=ET)
    today = now.strftime("%A, %B %d %Y")

    # Skip weekends
    if now.weekday() >= 5:
        return

    events = fetch_economic_calendar()

    # Build event list
    event_lines = []
    for event in sorted(events, key=lambda e: e["time"]):
        suppress_start = (event["time"] - timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
        suppress_end   = (event["time"] + timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
        forecast   = event.get("forecast", "—")
        previous   = event.get("previous", "—")
        importance = event.get("importance", 1)
        icon       = "🔴" if importance >= 2 else "⚠️"
        line = f"{icon} **{event['time'].strftime('%H:%M ET')}** — {event['title']}"
        if forecast != "—" or previous != "—":
            line += f"\n↳ Forecast: {forecast} | Previous: {previous}"
        line += f"\n↳ Signals suppressed {suppress_start}–{suppress_end} ET"
        event_lines.append(line)

    if not event_lines:
        events_text = "No major events detected today."
    else:
        events_text = "\n".join(event_lines)

    # Session windows
    session_text = (
        "🟢 **Morning:** 8:00am – 11:00am ET\n"
        "🔵 **Afternoon:** 1:30pm – 3:00pm ET\n"
        "🔴 **Hard Close:** 3:30pm ET\n"
        "🚫 **Opening Range Blocked:** 9:30 – 9:45am ET"
    )

    # Risk state
    risk_text = (
        f"Daily Loss Limit: **${DAILY_LOSS_LIMIT}**\n"
        f"Circuit Breaker: **{CONSECUTIVE_LOSS_LIMIT} consecutive losses**\n"
        f"Status: {'🔴 PAUSED' if risk_state['trading_paused'] else '🟢 ACTIVE'}"
    )

    embed = {
        "embeds": [{
            "title": f"📋  SSMB Morning Briefing — {today}",
            "color": 0x5865F2,
            "fields": [
                {"name": "📅 High Impact Events", "value": events_text,   "inline": False},
                {"name": "⏰ Session Windows",     "value": session_text,  "inline": False},
                {"name": "🛡️ Risk Management",    "value": risk_text,     "inline": False},
            ],
            "footer":    {"text": "SSMB • Good luck today 🤙"},
            "timestamp": now.isoformat(),
        }]
    }

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
        app.logger.info("Morning briefing sent to Discord")
    except requests.RequestException as e:
        app.logger.error(f"Morning briefing failed: {e}")


# ─────────────────────────────────────────────
# PRE-EVENT WARNINGS
# Fires 30 minutes before each high impact event
# ─────────────────────────────────────────────

# Track which events we've already warned about today
_warned_events = set()

def send_pre_event_warnings():
    if not DISCORD_BRIEFING_URL:
        return

    now    = datetime.now(tz=ET)
    today  = now.date()
    events = fetch_economic_calendar()

    # Reset warned events at start of each day
    global _warned_events
    if not hasattr(send_pre_event_warnings, "_last_reset") or send_pre_event_warnings._last_reset != today:
        _warned_events = set()
        send_pre_event_warnings._last_reset = today

    for event in events:
        diff     = event["time"] - now
        event_id = event["time"].isoformat()  # unique key per event

        # Fire warning when event is 28-32 minutes away and not already warned
        if timedelta(minutes=28) <= diff <= timedelta(minutes=32) and event_id not in _warned_events:
            _warned_events.add(event_id)  # mark as warned immediately

            suppress_start = (event["time"] - timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
            suppress_end   = (event["time"] + timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
            forecast       = event.get("forecast", "—")
            previous       = event.get("previous", "—")

            embed = {
                "embeds": [{
                    "title": "⚠️  High Impact Event in 30 Minutes",
                    "color": 0xFF8800,
                    "fields": [
                        {"name": "Event",              "value": event["title"],                         "inline": False},
                        {"name": "Event Time",         "value": event["time"].strftime("%H:%M ET"),     "inline": True},
                        {"name": "Suppression Window", "value": f"{suppress_start}–{suppress_end} ET", "inline": True},
                        {"name": "Forecast",           "value": forecast,                               "inline": True},
                        {"name": "Previous",           "value": previous,                               "inline": True},
                        {"name": "Action",             "value": "Signals will be blocked during this window. Existing positions are unaffected.", "inline": False},
                    ],
                    "footer":    {"text": "SSMB Risk Manager"},
                    "timestamp": now.isoformat(),
                }]
            }

            try:
                resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
                resp.raise_for_status()
                app.logger.info(f"Pre-event warning sent for {event['time'].strftime('%H:%M ET')}")
            except requests.RequestException as e:
                app.logger.error(f"Pre-event warning failed: {e}")


# ─────────────────────────────────────────────
# WEBSOCKET FILL HANDLER
# ─────────────────────────────────────────────

def handle_tradovate_fill(fill: dict):
    """
    Called by WebSocket when an order fill is received.
    Routes to correct Discord channel and triggers risk/breakeven logic.
    """
    symbol     = fill.get("symbol", "?")
    order_type = fill.get("order_type", "")
    fill_price = fill.get("fill_price", 0)
    side       = fill.get("side", "")
    entry      = fill.get("entry", 0)

    app.logger.info(f"Fill handler: {order_type} {symbol} @ {fill_price}")

    if order_type == "entry":
        title = f"✅ Entry Filled — {symbol}"
        color = 0x00C851 if side.upper() == "BUY" else 0xFF4444
        # Update entry price with actual fill price for accurate breakeven
        if symbol in _open_orders:
            _open_orders[symbol]["entry"] = float(fill_price)
            app.logger.info(f"Updated entry price for {symbol} to actual fill: {fill_price}")

    elif order_type == "target1":
        title = f"🎯 T1 Hit — {symbol}"
        color = 0x00C851
        record_win()
        order_info = _open_orders.get(symbol)
        if order_info:
            try:
                # Cancel the original stop (was protecting 2 contracts)
                # T2 order will carry its own breakeven stop for the runner
                original_stop_id = order_info.get("stop_order_id")
                if original_stop_id:
                    try:
                        from tradovate import cancel_order
                        cancel_order(original_stop_id)
                        app.logger.info(f"Cancelled original stop {original_stop_id} for {symbol}")
                    except Exception as e:
                        app.logger.warning(f"Could not cancel original stop: {e}")

                # Place T2 limit order with breakeven stop as bracket
                # The bracket stop auto-cancels when T2 fills
                t2_result = place_t2_order(
                    symbol  = symbol,
                    side    = order_info["side"],
                    qty     = 1,
                    target2 = order_info["target2"],
                    stop    = order_info["entry"],  # breakeven price
                )
                t2_order_id  = t2_result.get("orderId") or t2_result.get("id")
                t2_stop_id   = t2_result.get("oso1Id")  # breakeven stop
                if t2_order_id:
                    track_order(
                        t2_order_id, symbol,
                        order_info["side"],
                        order_info["entry"],
                        "target2"
                    )
                    app.logger.info(f"T2 order placed for {symbol}: {t2_order_id}")
                if t2_stop_id:
                    track_order(
                        t2_stop_id, symbol,
                        order_info["side"],
                        order_info["entry"],
                        "stop"
                    )
                    app.logger.info(f"T2 breakeven stop tracked for {symbol}: {t2_stop_id}")
                # Store both T2 and stop IDs for cross-cancellation
                if symbol in _open_orders:
                    _open_orders[symbol]["t2_stop_id"]  = t2_stop_id
                    _open_orders[symbol]["t2_order_id"] = t2_order_id

            except Exception as e:
                app.logger.error(f"T1 follow-up failed for {symbol}: {e}")

    elif order_type == "target2":
        title = f"🏆 T2 Hit — {symbol}"
        color = 0x00C851
        record_win()
        # Cancel breakeven stop since T2 filled
        order_info = _open_orders.get(symbol)
        if order_info:
            t2_stop_id = order_info.get("t2_stop_id")
            if t2_stop_id:
                try:
                    from tradovate import cancel_order
                    cancel_order(t2_stop_id)
                    app.logger.info(f"Cancelled breakeven stop {t2_stop_id} after T2 hit for {symbol}")
                except Exception as e:
                    app.logger.warning(f"Could not cancel breakeven stop: {e}")
        _open_orders.pop(symbol, None)

    elif order_type == "stop":
        title = f"🛑 Stop Hit — {symbol}"
        color = 0xFF4444
        loss  = abs(float(entry) - float(fill_price))
        record_loss(loss)
        order_info = _open_orders.get(symbol)
        if order_info:
            from tradovate import cancel_order
            # Cancel T1 if still open (stop hit before T1)
            t1_order_id = order_info.get("t1_order_id")
            if t1_order_id:
                try:
                    cancel_order(t1_order_id)
                    app.logger.info(f"Cancelled T1 {t1_order_id} after stop hit for {symbol}")
                except Exception as e:
                    app.logger.warning(f"Could not cancel T1 after stop: {e}")
            # Cancel T2 limit if still open (breakeven stop hit after T1)
            t2_order_id = order_info.get("t2_order_id")
            if t2_order_id:
                try:
                    cancel_order(t2_order_id)
                    app.logger.info(f"Cancelled T2 {t2_order_id} after breakeven stop hit for {symbol}")
                except Exception as e:
                    app.logger.warning(f"Could not cancel T2 after stop: {e}")
        _open_orders.pop(symbol, None)

    else:
        title = f"📋 Order Filled — {symbol}"
        color = 0x888888

    # Route to correct Discord channel based on interval
    interval = fill.get("interval", "30") if "interval" in fill else "30"
    clean    = symbol.replace("1!", "").replace("!", "")
    # Intraday instruments on 5m strategy
    intraday_instruments = {"MNQ", "MNQM6", "MYM", "MYMM6", "MES", "MESM6",
                            "MCL", "MCLM6", "MGC", "MGCM6"}
    url = DISCORD_INTRADAY_URL if clean in intraday_instruments else DISCORD_WEBHOOK_URL
    if not url:
        return

    embed = {
        "embeds": [{
            "title": title,
            "color": color,
            "fields": [
                {"name": "Symbol",     "value": symbol,          "inline": True},
                {"name": "Fill Price", "value": str(fill_price), "inline": True},
                {"name": "Side",       "value": side,            "inline": True},
            ],
            "footer":    {"text": "SSMB • Tradovate"},
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(url, json=embed, timeout=5)
    except Exception as e:
        app.logger.error(f"Fill Discord notification failed: {e}")


def start_tradovate_ws():
    """Start the Tradovate WebSocket connection."""
    try:
        token = authenticate()
        register_fill_callback(handle_tradovate_fill)
        tradovate_ws.start(token)
        app.logger.info("Tradovate WebSocket started")
    except Exception as e:
        app.logger.error(f"Failed to start Tradovate WS: {e}")


# ─────────────────────────────────────────────
# SCHEDULER
# ─────────────────────────────────────────────
scheduler = BackgroundScheduler(timezone=ET)

def hard_close_all_positions():
    """
    Hard close at 3:30pm ET — liquidate all open positions and cancel open orders.
    Fires EOD summary after closing.
    """
    app.logger.info("Hard close triggered — liquidating all positions")

    if not _open_orders:
        app.logger.info("Hard close: no open positions to close")
        send_eod_summary()
        return

    from tradovate import close_position, cancel_order, get_open_orders

    # Cancel all open orders first
    try:
        open_orders = get_open_orders()
        for order in open_orders:
            try:
                cancel_order(order["id"])
                app.logger.info(f"Hard close: cancelled order {order['id']}")
            except Exception as e:
                app.logger.error(f"Hard close: failed to cancel order {order['id']}: {e}")
    except Exception as e:
        app.logger.error(f"Hard close: failed to fetch open orders: {e}")

    # Liquidate all tracked positions
    closed = []
    for ticker in list(_open_orders.keys()):
        try:
            close_position(ticker)
            app.logger.info(f"Hard close: liquidated {ticker}")
            closed.append(ticker)
            _open_orders.pop(ticker, None)
        except Exception as e:
            app.logger.error(f"Hard close: failed to close {ticker}: {e}")

    # Notify Discord
    if DISCORD_BRIEFING_URL:
        closed_str = ", ".join(closed) if closed else "None"
        embed = {
            "embeds": [{
                "title":       "🔴 Hard Close — 3:30pm ET",
                "description": f"All positions closed for end of day.\nClosed: **{closed_str}**",
                "color":       0xFF4444,
                "footer":      {"text": "SSMB Risk Manager"},
                "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
            }]
        }
        try:
            requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        except Exception:
            pass

    # Pause trading for the rest of the day
    risk_state["trading_paused"] = True
    risk_state["pause_reason"]   = "Hard close — end of day"

    # Send EOD summary after closing
    send_eod_summary()
    """Send end of day P&L and trade summary to Discord briefing channel."""
    if not DISCORD_BRIEFING_URL:
        return

    now   = datetime.now(tz=ET)
    today = now.strftime("%A, %B %d %Y")

    history = risk_state.get("trade_history", [])

    # Only count today's trades
    today_str  = now.strftime("%Y-%m-%d")
    today_trades = [t for t in history if t.get("time", "").startswith(today_str)]

    wins   = [t for t in today_trades if t["outcome"] == "win"]
    losses = [t for t in today_trades if t["outcome"] == "loss"]

    total      = len(today_trades)
    win_count  = len(wins)
    loss_count = len(losses)
    win_rate   = (win_count / total * 100) if total > 0 else 0
    daily_loss = risk_state.get("daily_loss", 0.0)

    # P&L — we track losses in dollar amounts, wins we don't yet have dollar amounts
    # Show what we have
    if total == 0:
        summary_text = "No trades taken today."
        color = 0x888888
    elif win_rate >= 60:
        color = 0x00C851
    elif win_rate >= 40:
        color = 0xFF8800
    else:
        color = 0xFF4444

    status_icon = "🟢" if not risk_state["trading_paused"] else "🔴"

    fields = [
        {"name": "📊 Trades Taken",  "value": str(total),                           "inline": True},
        {"name": "✅ Wins",           "value": str(win_count),                        "inline": True},
        {"name": "❌ Losses",         "value": str(loss_count),                       "inline": True},
        {"name": "🎯 Win Rate",       "value": f"{win_rate:.0f}%",                    "inline": True},
        {"name": "💸 Realized Loss",  "value": f"${daily_loss:.2f}",                  "inline": True},
        {"name": f"{status_icon} Status", "value": risk_state.get("pause_reason") or "Active", "inline": True},
    ]

    embed = {
        "embeds": [{
            "title":     f"📋 SSMB EOD Summary — {today}",
            "color":     color,
            "fields":    fields,
            "footer":    {"text": "SSMB • Good work today 🤙"},
            "timestamp": now.isoformat(),
        }]
    }

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
        app.logger.info("EOD summary sent to Discord")
    except requests.RequestException as e:
        app.logger.error(f"EOD summary failed: {e}")


# Morning briefing — 7:30am ET weekdays
scheduler.add_job(
    send_morning_briefing,
    trigger="cron",
    hour=7,
    minute=30,
    day_of_week="mon-fri",
)

# Pre-event warnings — runs every minute during market hours
scheduler.add_job(
    send_pre_event_warnings,
    trigger="cron",
    hour="7-16",
    minute="*",
    day_of_week="mon-fri",
)

# EOD hard close — 3:30pm ET weekdays
# Liquidates all positions, cancels orders, then fires EOD summary
scheduler.add_job(
    hard_close_all_positions,
    trigger="cron",
    hour=15,
    minute=30,
    day_of_week="mon-fri",
)

scheduler.start()

# Start Tradovate WebSocket for real-time fill monitoring
start_tradovate_ws()


@app.route("/status", methods=["GET"])
def status():
    """Returns current risk state."""
    return jsonify({
        "trading_paused":     risk_state["trading_paused"],
        "pause_reason":       risk_state["pause_reason"],
        "daily_loss":         risk_state["daily_loss"],
        "consecutive_losses": risk_state["consecutive_losses"],
        "daily_loss_limit":   DAILY_LOSS_LIMIT,
        "consecutive_limit":  CONSECUTIVE_LOSS_LIMIT,
        "last_reset":         str(risk_state["last_reset"]),
    }), 200


@app.route("/briefing", methods=["GET"])
def briefing():
    """Manually trigger the morning briefing."""
    send_morning_briefing()
    return jsonify({"status": "ok"}), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

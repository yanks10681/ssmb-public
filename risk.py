import logging
import threading
from datetime import datetime, timedelta, timezone

from config import ET, CONSECUTIVE_LOSS_LIMIT
from state import risk_state, _open_orders, news_state
from discord import send_discord_notification
from econ_calendar import is_near_news
from tradovate import close_position, cancel_order, get_open_orders, get_live_position_symbols
from tradovate_ws import reset_daily_state
from persistence import save_state

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# FILTERS
# ─────────────────────────────────────────────

def is_opening_range(signal_time: datetime) -> bool:
    """Return True if signal is in the 9:30–9:45am ET opening range."""
    et_time = signal_time.astimezone(ET)
    return et_time.hour == 9 and 30 <= et_time.minute < 45


# ─────────────────────────────────────────────
# DAILY RESET
# ─────────────────────────────────────────────

def check_daily_reset():
    """Reset daily loss counter at the start of each trading day."""
    today = datetime.now(tz=ET).date()
    if risk_state["last_reset"] != today:
        risk_state["daily_loss"]         = 0.0
        risk_state["consecutive_losses"] = 0
        risk_state["last_reset"]         = today
        if risk_state["trading_paused"] and "Daily loss" in risk_state["pause_reason"]:
            risk_state["trading_paused"] = False
            risk_state["pause_reason"]   = ""
            log.info("Daily reset — trading resumed")
            send_discord_notification("🔄 Daily Reset", "Trading resumed for new session.", 0x00C851)
        reset_daily_state()
        save_state()


# ─────────────────────────────────────────────
# RISK CHECKS
# ─────────────────────────────────────────────

def check_risk(signal_time: datetime, ticker: str = "", skip_opening_range: bool = False) -> tuple[bool, str]:
    """
    Run all pre-signal risk checks.
    Returns (ok, reason): ok=True means signal may proceed.
    skip_opening_range: set True for EXT-3 Gap and Go to bypass the 9:30-9:45am filter.
    """
    check_daily_reset()

    if risk_state["trading_paused"]:
        return False, f"Trading paused: {risk_state['pause_reason']}"

    if not skip_opening_range and is_opening_range(signal_time):
        return False, "Opening range filter (9:30-9:45am ET)"

    near_news, news_reason = is_near_news(signal_time)
    if near_news:
        return False, news_reason

    suppressed, suppress_reason = check_news_suppression(ticker)
    if suppressed:
        return False, suppress_reason

    return True, ""


# ─────────────────────────────────────────────
# NEWS SUPPRESSION (Mila integration)
# ─────────────────────────────────────────────

def apply_news_suppression(classification: dict):
    """Called by Mila when a classified article warrants risk action."""
    action      = classification.get("recommended_action", "ignore")
    duration    = int(classification.get("suppress_duration_minutes", 0))
    instruments = classification.get("affected_instruments", [])
    expiry      = (datetime.now(tz=timezone.utc) + timedelta(minutes=duration)).isoformat() if duration > 0 else None

    if action == "suppress_all" and expiry:
        news_state["suppress_all"]        = True
        news_state["suppress_all_expiry"] = expiry
        log.warning(f"News suppression: ALL instruments suppressed for {duration}m")

    elif action == "suppress_affected" and expiry:
        for inst in instruments:
            clean = inst.replace("1!", "").replace("!", "")
            news_state["suppress_instruments"][clean] = expiry
        log.warning(f"News suppression: {instruments} suppressed for {duration}m")

    elif action == "tighten_stops" and expiry:
        for inst in instruments:
            clean = inst.replace("1!", "").replace("!", "")
            news_state["tighten_instruments"][clean] = expiry
        log.info(f"News suppression: stops tightened for {instruments}")


def check_news_suppression(ticker: str) -> tuple[bool, str]:
    """
    Check whether a news suppression is active for the given ticker.
    Returns (suppressed, reason). Called from check_risk().
    """
    now   = datetime.now(tz=timezone.utc)
    clean = ticker.replace("1!", "").replace("!", "")

    if news_state.get("suppress_all"):
        expiry_str = news_state.get("suppress_all_expiry")
        if expiry_str:
            expiry = datetime.fromisoformat(expiry_str)
            if now < expiry:
                return True, f"News suppression active — all instruments until {expiry.strftime('%H:%M')} UTC"
            else:
                news_state["suppress_all"]        = False
                news_state["suppress_all_expiry"] = None

    if clean and clean in news_state.get("suppress_instruments", {}):
        expiry_str = news_state["suppress_instruments"][clean]
        expiry     = datetime.fromisoformat(expiry_str)
        if now < expiry:
            return True, f"News suppression active — {clean} until {expiry.strftime('%H:%M')} UTC"
        else:
            news_state["suppress_instruments"].pop(clean, None)

    return False, ""


# ─────────────────────────────────────────────
# POSITION CLOSE LOGIC
# ─────────────────────────────────────────────

def _cancel_and_close_all(label: str, exclude_symbols: set | None = None) -> list:
    """
    Cancel all open orders then liquidate all tracked positions.
    exclude_symbols: symbols to skip (e.g. runners held overnight).
    Returns list of tickers successfully closed.
    """
    exclude = exclude_symbols or set()

    try:
        for order in get_open_orders():
            try:
                cancel_order(order["id"])
                log.info(f"{label}: cancelled order {order['id']}")
            except Exception as e:
                log.error(f"{label}: failed to cancel {order['id']}: {e}")
    except Exception as e:
        log.error(f"{label}: failed to fetch open orders: {e}")

    closed = []
    for ticker in list(_open_orders.keys()):
        if ticker in exclude:
            log.info(f"{label}: skipping {ticker} (held overnight)")
            continue
        try:
            close_position(ticker)
            log.info(f"{label}: liquidated {ticker}")
            closed.append(ticker)
            _open_orders.pop(ticker, None)
        except Exception as e:
            log.error(f"{label}: failed to close {ticker}: {e}")

    # Safety net — close any live Tradovate positions not tracked in _open_orders
    try:
        for symbol in get_live_position_symbols():
            if symbol in exclude:
                continue
            try:
                close_position(symbol)
                log.info(f"{label}: liquidated untracked position {symbol}")
                closed.append(symbol)
            except Exception as e:
                log.error(f"{label}: failed to close untracked {symbol}: {e}")
    except Exception as e:
        log.error(f"{label}: failed to fetch live positions for safety net: {e}")

    return closed


def _emergency_close_all(reason: str):
    """
    Delegate to Nieves for the full shutdown sequence (Tradovate + Tradier close,
    Discord alert, nieves_events log). Runs in a background thread so it doesn't
    block the Flask request handler.
    """
    def _do_close():
        import nieves
        nieves.trigger_shutdown(reason)

    threading.Thread(target=_do_close, daemon=True, name="NievesShutdown").start()


# ─────────────────────────────────────────────
# TRADE OUTCOME RECORDING
# ─────────────────────────────────────────────

def record_loss(amount: float):
    """Record a loss, check limits, and trigger circuit breaker if needed."""
    risk_state["daily_loss"]         += amount
    risk_state["consecutive_losses"] += 1
    risk_state["trade_history"].append({
        "outcome": "loss",
        "amount":  amount,
        "time":    datetime.now(tz=ET).isoformat(),
    })

    log.warning(
        f"Loss recorded: ${amount} | "
        f"Daily: ${risk_state['daily_loss']} | "
        f"Consecutive: {risk_state['consecutive_losses']}"
    )

    limit = risk_state.get("daily_loss_limit", 200)
    if risk_state["daily_loss"] >= limit:
        risk_state["trading_paused"] = True
        risk_state["pause_reason"]   = f"Daily loss limit hit (${risk_state['daily_loss']:.2f})"
        save_state()
        send_discord_notification(
            "🛑 Daily Loss Limit Hit",
            f"Trading paused for today.\nTotal loss: **${risk_state['daily_loss']:.2f}**\nLimit: **${limit}**",
            0xFF4444,
        )
        _emergency_close_all("Daily loss limit")

    elif risk_state["consecutive_losses"] >= CONSECUTIVE_LOSS_LIMIT:
        risk_state["trading_paused"] = True
        risk_state["pause_reason"]   = f"{risk_state['consecutive_losses']} consecutive losses"
        save_state()
        send_discord_notification(
            "⚡ Circuit Breaker Triggered",
            f"Trading paused after **{risk_state['consecutive_losses']} consecutive losses**.\nReview before resuming.",
            0xFF8800,
        )
        _emergency_close_all(f"{risk_state['consecutive_losses']} consecutive losses")

    else:
        save_state()


def record_win():
    """Record a win and reset the consecutive loss counter."""
    risk_state["consecutive_losses"] = 0
    risk_state["trade_history"].append({
        "outcome": "win",
        "time":    datetime.now(tz=ET).isoformat(),
    })
    save_state()

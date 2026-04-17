import logging
import threading
from datetime import datetime

from config import ET, CONSECUTIVE_LOSS_LIMIT
from state import risk_state, _open_orders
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

def check_risk(signal_time: datetime) -> tuple[bool, str]:
    """
    Run all pre-signal risk checks.
    Returns (ok, reason): ok=True means signal may proceed.
    """
    check_daily_reset()

    if risk_state["trading_paused"]:
        return False, f"Trading paused: {risk_state['pause_reason']}"

    if is_opening_range(signal_time):
        return False, "Opening range filter (9:30-9:45am ET)"

    near_news, news_reason = is_near_news(signal_time)
    if near_news:
        return False, news_reason

    return True, ""


# ─────────────────────────────────────────────
# POSITION CLOSE LOGIC
# ─────────────────────────────────────────────

def _cancel_and_close_all(label: str) -> list:
    """
    Cancel all open orders then liquidate all tracked positions.
    Returns list of tickers successfully closed.
    """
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
    Cancel orders and close all positions in a background thread.
    Called when the daily loss limit or circuit breaker is triggered.
    """
    def _do_close():
        log.warning(f"Emergency close triggered: {reason}")
        closed = _cancel_and_close_all("Emergency close")
        if closed:
            send_discord_notification(
                f"🚨 Emergency Close — {reason}",
                f"All positions liquidated.\nClosed: **{', '.join(closed)}**",
                0xFF4444,
            )
        log.warning(f"Emergency close complete. Closed: {closed}")

    threading.Thread(target=_do_close, daemon=True, name="EmergencyClose").start()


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

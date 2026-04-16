import logging
import requests
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from config import (
    ET, DISCORD_WEBHOOK_URL, DISCORD_BRIEFING_URL,
    NEWS_WINDOW_MINUTES, DAILY_LOSS_LIMIT, CONSECUTIVE_LOSS_LIMIT,
)
from state import risk_state
from econ_calendar import fetch_economic_calendar
from risk import _cancel_and_close_all
from db import upsert_daily_state, get_trades_for_date, get_latest_regime

log = logging.getLogger(__name__)

_warned_events: set = set()

scheduler = BackgroundScheduler(timezone=ET)


# ─────────────────────────────────────────────
# SCHEDULED JOBS
# ─────────────────────────────────────────────

def send_morning_briefing():
    """Post a morning briefing to Discord at 7:30am ET showing today's economic events."""
    if not DISCORD_WEBHOOK_URL:
        return

    now = datetime.now(tz=ET)
    if now.weekday() >= 5:
        return

    today  = now.strftime("%A, %B %d %Y")
    events = fetch_economic_calendar()

    event_lines = []
    for event in sorted(events, key=lambda e: e["time"]):
        suppress_start = (event["time"] - timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
        suppress_end   = (event["time"] + timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
        forecast   = event.get("forecast", "—")
        previous   = event.get("previous", "—")
        icon       = "🔴" if event.get("importance", 1) >= 2 else "⚠️"
        line = f"{icon} **{event['time'].strftime('%H:%M ET')}** — {event['title']}"
        if forecast != "—" or previous != "—":
            line += f"\n↳ Forecast: {forecast} | Previous: {previous}"
        line += f"\n↳ Signals suppressed {suppress_start}–{suppress_end} ET"
        event_lines.append(line)

    events_text  = "\n".join(event_lines) if event_lines else "No major events detected today."
    session_text = (
        "🟢 **Morning:** 8:00am – 11:00am ET\n"
        "🔵 **Afternoon:** 1:30pm – 3:00pm ET\n"
        "🔴 **Hard Close:** 3:30pm ET\n"
        "🚫 **Opening Range Blocked:** 9:30 – 9:45am ET"
    )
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
                {"name": "📅 High Impact Events", "value": events_text,  "inline": False},
                {"name": "⏰ Session Windows",     "value": session_text, "inline": False},
                {"name": "🛡️ Risk Management",    "value": risk_text,    "inline": False},
            ],
            "footer":    {"text": "SSMB • Good luck today 🤙"},
            "timestamp": now.isoformat(),
        }]
    }

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
        log.info("Morning briefing sent to Discord")
    except requests.RequestException as e:
        log.error(f"Morning briefing failed: {e}")


def send_pre_event_warnings():
    """Fire a warning to Discord ~30 minutes before each high-impact economic event."""
    if not DISCORD_BRIEFING_URL:
        return

    global _warned_events
    now   = datetime.now(tz=ET)
    today = now.date()

    if not hasattr(send_pre_event_warnings, "_last_reset") or send_pre_event_warnings._last_reset != today:
        _warned_events = set()
        send_pre_event_warnings._last_reset = today

    for event in fetch_economic_calendar():
        diff     = event["time"] - now
        event_id = event["time"].isoformat()

        if timedelta(minutes=28) <= diff <= timedelta(minutes=32) and event_id not in _warned_events:
            _warned_events.add(event_id)

            suppress_start = (event["time"] - timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")
            suppress_end   = (event["time"] + timedelta(minutes=NEWS_WINDOW_MINUTES)).strftime("%H:%M")

            embed = {
                "embeds": [{
                    "title": "⚠️  High Impact Event in 30 Minutes",
                    "color": 0xFF8800,
                    "fields": [
                        {"name": "Event",              "value": event["title"],                         "inline": False},
                        {"name": "Event Time",         "value": event["time"].strftime("%H:%M ET"),     "inline": True},
                        {"name": "Suppression Window", "value": f"{suppress_start}–{suppress_end} ET", "inline": True},
                        {"name": "Forecast",           "value": event.get("forecast", "—"),             "inline": True},
                        {"name": "Previous",           "value": event.get("previous", "—"),             "inline": True},
                        {"name": "Action",             "value": "Signals will be blocked during this window. Existing positions are unaffected.", "inline": False},
                    ],
                    "footer":    {"text": "SSMB Risk Manager"},
                    "timestamp": now.isoformat(),
                }]
            }
            try:
                resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
                resp.raise_for_status()
                log.info(f"Pre-event warning sent for {event['time'].strftime('%H:%M ET')}")
            except requests.RequestException as e:
                log.error(f"Pre-event warning failed: {e}")


def send_eod_summary():
    """Send end-of-day P&L and trade summary to the Discord briefing channel."""
    if not DISCORD_BRIEFING_URL:
        return

    now       = datetime.now(tz=ET)
    today     = now.strftime("%A, %B %d %Y")
    today_str = now.strftime("%Y-%m-%d")

    # Pull from trade_log (source of truth)
    today_trades = get_trades_for_date(today_str)
    closed       = [t for t in today_trades if t.get("exit_reason")]
    wins         = [t for t in closed if t.get("pnl", 0) > 0]
    losses       = [t for t in closed if t.get("pnl", 0) <= 0]
    total        = len(closed)
    win_count    = len(wins)
    loss_count   = len(losses)
    win_rate     = (win_count / total * 100) if total > 0 else 0
    gross_pnl    = sum(t.get("pnl", 0) for t in closed)

    # Persist to daily_state
    latest_regime = get_latest_regime("daily")
    regime_bias   = latest_regime["bias"] if latest_regime else None
    try:
        upsert_daily_state(
            trade_date          = today_str,
            total_trades        = total,
            winning_trades      = win_count,
            gross_pnl           = round(gross_pnl, 2),
            consecutive_losses  = risk_state.get("consecutive_losses", 0),
            circuit_breaker_hit = 1 if risk_state.get("trading_paused") else 0,
            regime_bias         = regime_bias,
        )
    except Exception as e:
        log.error(f"Failed to upsert daily_state: {e}")

    if total == 0:
        color = 0x888888
    elif win_rate >= 60:
        color = 0x00C851
    elif win_rate >= 40:
        color = 0xFF8800
    else:
        color = 0xFF4444

    pnl_str     = f"+${gross_pnl:.2f}" if gross_pnl >= 0 else f"-${abs(gross_pnl):.2f}"
    status_icon = "🟢" if not risk_state["trading_paused"] else "🔴"

    embed = {
        "embeds": [{
            "title": f"📋 SSMB EOD Summary — {today}",
            "color": color,
            "fields": [
                {"name": "📊 Trades Taken",       "value": str(total),                                "inline": True},
                {"name": "✅ Wins",                "value": str(win_count),                             "inline": True},
                {"name": "❌ Losses",              "value": str(loss_count),                            "inline": True},
                {"name": "🎯 Win Rate",            "value": f"{win_rate:.0f}%",                         "inline": True},
                {"name": "💰 Gross P&L",           "value": pnl_str,                                    "inline": True},
                {"name": f"{status_icon} Status", "value": risk_state.get("pause_reason") or "Active", "inline": True},
            ],
            "footer":    {"text": "SSMB • Good work today 🤙"},
            "timestamp": now.isoformat(),
        }]
    }

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
        log.info("EOD summary sent to Discord")
    except requests.RequestException as e:
        log.error(f"EOD summary failed: {e}")


def hard_close_all_positions():
    """
    Hard close at 3:30pm ET — liquidate all open positions and cancel open orders.
    Fires EOD summary after closing.
    """
    log.info("Hard close triggered — liquidating all positions")

    closed = _cancel_and_close_all("Hard close")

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

    risk_state["trading_paused"] = True
    risk_state["pause_reason"]   = "Hard close — end of day"

    send_eod_summary()


# ─────────────────────────────────────────────
# SCHEDULE SETUP
# ─────────────────────────────────────────────

scheduler.add_job(send_morning_briefing,    trigger="cron", hour=7,  minute=30, day_of_week="mon-fri")
scheduler.add_job(send_pre_event_warnings,  trigger="cron", hour="7-16", minute="*", day_of_week="mon-fri")
scheduler.add_job(hard_close_all_positions, trigger="cron", hour=15, minute=30, day_of_week="mon-fri")

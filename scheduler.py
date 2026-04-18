import logging
import requests
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from config import (
    ET, DISCORD_WEBHOOK_URL, DISCORD_BRIEFING_URL,
    NEWS_WINDOW_MINUTES, DAILY_LOSS_LIMIT, CONSECUTIVE_LOSS_LIMIT,
)
from state import risk_state, _open_orders, session_config
from econ_calendar import fetch_economic_calendar
from risk import _cancel_and_close_all
from db import upsert_daily_state, get_trades_for_date, get_latest_regime
from utils import get_vix
import andres_config as runner_cfg
import cynthia
import andres
import eod_agent
import nieves

log = logging.getLogger(__name__)

_warned_events: set = set()

scheduler = BackgroundScheduler(timezone=ET)


# ─────────────────────────────────────────────
# SCHEDULED JOBS
# ─────────────────────────────────────────────

def send_morning_briefing():
    """Run Cynthia (Morning Intelligence Agent) and post briefing to Discord at 7:30am ET."""
    cynthia.run()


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
            size_mode           = session_config.get("size_mode"),
            vix_level           = session_config.get("vix_level"),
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


def _decide_runner_overnight() -> set[str]:
    """
    Determine which runner symbols should be held overnight at 3:30pm.
    Returns set of symbol keys to exclude from the hard close.
    Rules (spec §EXT-1):
      VIX < 20  → hold (wider trail)
      VIX 20-30 → hold (tighter trail)
      VIX > 30  → flatten
      Any Tier 1 econ event tonight or pre-market tomorrow → flatten regardless of VIX
    """
    candidates = {
        sym for sym, info in _open_orders.items()
        if info.get("runner_qty", 0) > 0 and info.get("t2_filled")
    }
    if not candidates:
        return set()

    vix_data  = get_vix()
    vix_level = vix_data.get("level")

    if vix_level is None or vix_level > runner_cfg.RUNNER_VIX_FLATTEN_THRESHOLD:
        log.info(f"Runner overnight: VIX={vix_level} → flatten all runners")
        return set()

    # Check for Tier 1 events after market close through next pre-market
    now          = datetime.now(tz=ET)
    events       = fetch_economic_calendar()
    has_key_event = any(
        event["time"] > now and
        any(kw in event["title"].lower() for kw in runner_cfg.TIER1_KEYWORDS)
        for event in events
    )
    if has_key_event:
        log.info("Runner overnight: Tier 1 event detected → flatten all runners")
        return set()

    log.info(f"Runner overnight: VIX={vix_level:.1f}, no key events → holding runners: {candidates}")
    for sym in candidates:
        _open_orders[sym]["held_overnight"] = True
    return candidates


def hard_close_all_positions():
    """
    Hard close at 3:30pm ET.
    EXT-1: runners that pass VIX/calendar check are held overnight.
    Nieves handles the full shutdown sequence: close + Discord alert + nieves_events log.
    EOD summary fires after Nieves completes.
    """
    log.info("Hard close triggered — delegating to Nieves")

    held_runners = _decide_runner_overnight()
    nieves.trigger_shutdown("Hard close 3:30pm ET", exclude_symbols=held_runners)

    if held_runners and DISCORD_BRIEFING_URL:
        held_str = ", ".join(held_runners)
        embed = {
            "embeds": [{
                "title":       "🏃 Runners Held Overnight",
                "description": f"VIX/calendar check passed — holding: **{held_str}**",
                "color":       0x5865F2,
                "footer":      {"text": "SSMB • EXT-1"},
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

def start_scheduler():
    """
    Register all cron jobs and start the scheduler.
    Called once from app.startup() inside the gunicorn worker (post_fork).
    Jobs are NOT registered at module level to avoid duplicate registration
    when gunicorn.conf.py imports this module in the master process before forking.
    replace_existing=True is a safety net in case this is somehow called twice.
    """
    if scheduler.running:
        return

    scheduler.add_job(
        send_morning_briefing, trigger="cron",
        hour=7, minute=30, day_of_week="mon-fri",
        id="morning_briefing", replace_existing=True,
    )
    scheduler.add_job(
        andres.run, trigger="cron",
        hour=9, minute=15, day_of_week="mon-fri",
        id="andres_run", replace_existing=True,
    )
    scheduler.add_job(
        nieves.activate, trigger="cron",
        hour=9, minute=25, day_of_week="mon-fri",
        id="nieves_activate", replace_existing=True,
    )
    scheduler.add_job(
        send_pre_event_warnings, trigger="cron",
        hour="7-16", minute="*", day_of_week="mon-fri",
        id="pre_event_warnings", replace_existing=True,
    )
    scheduler.add_job(
        hard_close_all_positions, trigger="cron",
        hour=15, minute=30, day_of_week="mon-fri",
        id="hard_close", replace_existing=True,
    )
    scheduler.add_job(
        eod_agent.run_eod, trigger="cron",
        hour=15, minute=35, day_of_week="mon-fri",
        id="eod_reconciliation", replace_existing=True,
    )
    scheduler.start()

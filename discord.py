import logging
import requests
from datetime import datetime, timezone

from config import (
    DISCORD_WEBHOOK_URL,
    DISCORD_BRIEFING_URL,
    DISCORD_INTRADAY_URL,
    DISCORD_OPTIONS_URL,
)

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# TIME HELPERS
# ─────────────────────────────────────────────

def parse_signal_time(ts) -> datetime:
    if not ts:
        return datetime.now(tz=timezone.utc)
    try:
        return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc)
    except Exception:
        return datetime.now(tz=timezone.utc)


def parse_signal_time_str(ts) -> str:
    return parse_signal_time(ts).strftime("%Y-%m-%d %H:%M UTC")


# ─────────────────────────────────────────────
# SEND HELPERS
# ─────────────────────────────────────────────

def send_discord_notification(title: str, message: str, color: int = 0x00C851):
    """Send a system notification embed to the briefing/calendar channel."""
    if not DISCORD_BRIEFING_URL:
        log.warning("DISCORD_BRIEFING_URL is not set — notification not sent")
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
        log.error(f"Discord notification failed: {e}")


def send_to_briefing_channel(embed: dict):
    """Send any embed dict to the briefing/calendar channel."""
    if not DISCORD_BRIEFING_URL:
        log.warning("DISCORD_BRIEFING_URL is not set")
        return
    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
    except requests.RequestException as e:
        log.error(f"Briefing channel delivery failed: {e}")


def send_to_discord(embed: dict, interval: str = "30", option_type: str = "") -> bool:
    """Route a signal embed to the correct Discord channel based on timeframe and type."""
    if option_type and DISCORD_OPTIONS_URL:
        url = DISCORD_OPTIONS_URL
    elif str(interval) == "5" and DISCORD_INTRADAY_URL:
        url = DISCORD_INTRADAY_URL
    elif DISCORD_WEBHOOK_URL:
        url = DISCORD_WEBHOOK_URL
    else:
        log.error("No Discord webhook URL configured")
        return False
    try:
        resp = requests.post(url, json=embed, timeout=5)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.error(f"Discord delivery failed: {e}")
        return False


# ─────────────────────────────────────────────
# EMBED FORMATTERS
# ─────────────────────────────────────────────

def format_discord_embed(data: dict, blocked: bool = False, block_reason: str = "") -> dict:
    """Format a TradingView signal payload into a Discord embed."""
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

    strategy = "Adrienne" if option_type else ("Mando" if str(interval) == "5" else "Fredo")

    if option_type:
        title = f"{arrow}  {option_type} — {ticker}  ({interval}m)"
    else:
        title = f"{arrow}  {side} — {ticker}  ({interval}m)"
    if blocked:
        title += "  [BLOCKED]"

    fields = [
        {"name": "Strategy", "value": strategy,     "inline": True},
        {"name": "Entry",    "value": str(entry),   "inline": True},
        {"name": "Stop",     "value": str(stop),    "inline": True},
        {"name": "T1",       "value": str(target1), "inline": True},
        {"name": "T2",       "value": str(target2), "inline": True},
        {"name": "ADX",      "value": str(adx),     "inline": True},
        {"name": "Strength", "value": stars,        "inline": True},
    ]

    if option_type:
        if strike:
            fields.append({"name": "Strike",    "value": str(strike),                 "inline": True})
        if delta_tier:
            fields.append({"name": "Delta",     "value": delta_tier,                  "inline": True})
        if dte_min and dte_max:
            fields.append({"name": "DTE",       "value": f"{dte_min}–{dte_max} days", "inline": True})
        if vol_regime:
            vol_icon = "📈" if "expand" in vol_regime.lower() else "📉" if "contract" in vol_regime.lower() else "➡️"
            fields.append({"name": "IV Regime", "value": f"{vol_icon} {vol_regime}",  "inline": True})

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
            "footer": {"text": "SSMB • TradingView"},
        }]
    }

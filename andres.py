"""
Andres — Pre-Session Position Manager.
Runs at 9:15am ET, reads Cynthia's briefing, applies the decision matrix,
and configures session parameters (contract sizes, strategy toggles, loss limit).
"""

import json
import logging
from datetime import datetime, timedelta, timezone

import requests

import andres_config as cfg
from config import ET, DISCORD_BRIEFING_URL, DAILY_LOSS_LIMIT
from db import (
    get_latest_cynthia_briefing, get_recent_daily_states, get_recent_eod_sessions,
    insert_session, get_latest_session,
)
from econ_calendar import fetch_economic_calendar
from persistence import save_state
from state import risk_state, strategy_enabled, session_config
from utils import get_vix

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# MAIN ENTRY POINT
# ─────────────────────────────────────────────

def run(force: bool = False):
    """Called by scheduler at 9:15am ET Mon–Fri."""
    now = datetime.now(tz=ET)
    if now.weekday() >= 5 and not force:
        log.info("Andres: weekend — skipping")
        return None

    today_str = now.strftime("%Y-%m-%d")
    log.info("Andres: starting pre-session configuration")

    recent_grades = get_recent_eod_sessions(days=5)
    briefing_row  = _get_cynthia_briefing(today_str)

    if briefing_row is None:
        return _fallback_mode("Cynthia briefing unavailable for today", today_str, now, recent_grades)

    if _is_stale(briefing_row, now):
        return _fallback_mode(
            f"Cynthia briefing is stale (older than {cfg.STALE_HOURS}h)",
            today_str, now, recent_grades,
        )

    briefing  = briefing_row.get("payload", {})
    vix_data  = get_vix()
    vix_level = vix_data.get("level")
    prior     = get_recent_daily_states(days=5)
    events    = fetch_economic_calendar()

    size_mode   = _determine_size_mode(briefing, prior, vix_level, events, now, recent_grades)
    config      = _build_session_config(briefing, size_mode, vix_level, now, today_str, events, prior, recent_grades)

    _apply_session_config(config)
    _log_to_db(config, briefing_row, vix_level)
    _post_discord(config)

    log.info(
        f"Andres: session configured — mode={size_mode} "
        f"loss_limit={config['daily_loss_limit']} "
        f"confidence={config['cynthia_confidence']}"
    )
    return config


# ─────────────────────────────────────────────
# BRIEFING RETRIEVAL
# ─────────────────────────────────────────────

def _get_cynthia_briefing(today_str: str) -> dict | None:
    try:
        row = get_latest_cynthia_briefing(briefing_date=today_str)
        if row:
            log.info(f"Andres: Cynthia briefing found for {today_str}")
        else:
            log.warning(f"Andres: no Cynthia briefing found for {today_str}")
        return row
    except Exception as e:
        log.error(f"Andres: failed to read Cynthia briefing — {e}")
        return None


def _is_stale(briefing_row: dict, now: datetime) -> bool:
    created_at = briefing_row.get("created_at")
    if not created_at:
        return True
    try:
        ts      = datetime.fromisoformat(created_at)
        elapsed = (now.astimezone(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds() / 3600
        if elapsed > cfg.STALE_HOURS:
            log.warning(f"Andres: briefing is {elapsed:.1f}h old — stale")
            return True
        return False
    except Exception as e:
        log.warning(f"Andres: could not parse briefing timestamp — {e}")
        return True


# ─────────────────────────────────────────────
# DECISION MATRIX
# ─────────────────────────────────────────────

def _determine_size_mode(
    briefing:      dict,
    prior_states:  list,
    vix_level:     float | None,
    events:        list,
    now:           datetime,
    recent_grades: list | None = None,
) -> str:
    confidence  = float(briefing.get("confidence", 0.0))
    regime      = briefing.get("regime", "transitional").lower()
    size_rec    = briefing.get("size_recommendation", "Skip").lower()
    risk_alerts = [a.lower() for a in briefing.get("risk_alerts", [])]

    candidates = []

    # Cynthia says Skip → stand_down
    if size_rec == "skip":
        candidates.append("stand_down")

    # Confidence floor
    if confidence < cfg.CONFIDENCE_STAND_DOWN:
        candidates.append("stand_down")

    # VIX
    if vix_level is not None:
        if vix_level > cfg.VIX_STAND_DOWN_THRESHOLD:
            candidates.append("stand_down")
        elif vix_level > cfg.VIX_REDUCED_THRESHOLD:
            candidates.append("reduced")

    # Economic events near open
    open_time    = now.replace(hour=9, minute=30, second=0, microsecond=0)
    t1_window    = (open_time - timedelta(minutes=30), open_time + timedelta(minutes=30))
    t2_window    = (open_time - timedelta(minutes=60), open_time + timedelta(minutes=60))

    for event in events:
        event_time  = event["time"]
        title_lower = event["title"].lower()
        if t1_window[0] <= event_time <= t1_window[1]:
            if any(kw in title_lower for kw in cfg.TIER1_KEYWORDS):
                candidates.append("stand_down")
            elif any(kw in title_lower for kw in cfg.TIER2_KEYWORDS):
                candidates.append("reduced")
        elif t2_window[0] <= event_time <= t2_window[1]:
            if any(kw in title_lower for kw in cfg.TIER2_KEYWORDS):
                candidates.append("reduced")

    # Tier 1 keywords in Cynthia's risk_alerts
    for alert in risk_alerts:
        if any(kw in alert for kw in cfg.TIER1_KEYWORDS):
            candidates.append("stand_down")
            break

    # Confidence × regime matrix
    if regime == "trending":
        if confidence >= cfg.CONFIDENCE_FULL:
            candidates.append("full")
        elif confidence >= cfg.CONFIDENCE_REDUCED:
            candidates.append("reduced")
        else:
            candidates.append("minimal")
    elif regime == "ranging":
        if confidence >= cfg.CONFIDENCE_REDUCED:
            candidates.append("reduced")
        else:
            candidates.append("minimal")
    else:  # transitional or unknown
        candidates.append("minimal")

    # Prior performance modifiers (daily_state)
    if prior_states:
        recent3     = prior_states[:3]
        cb_hits     = sum(1 for s in recent3 if s.get("circuit_breaker_hit"))
        if cb_hits >= cfg.CIRCUIT_BREAKER_STREAK_THRESHOLD:
            candidates.append("reduced")

        recent5      = prior_states[:5]
        total_trades = sum(s.get("total_trades", 0) for s in recent5)
        total_wins   = sum(s.get("winning_trades", 0) for s in recent5)
        if total_trades > 0 and (total_wins / total_trades) < cfg.WIN_RATE_MINIMAL_THRESHOLD:
            candidates.append("minimal")

    # Cathy session grade feedback — consecutive WEAK/REVIEW streak caps at reduced
    if recent_grades:
        streak = 0
        for g in recent_grades:  # ordered newest first
            if g.get("session_grade") in cfg.WEAK_GRADES:
                streak += 1
            else:
                break
        if streak >= cfg.WEAK_GRADE_STREAK_THRESHOLD:
            candidates.append("reduced")
            log.info(f"Andres: {streak} consecutive WEAK/REVIEW grades from Cathy → adding 'reduced' candidate")

    # Most conservative wins
    for mode in ("stand_down", "minimal", "reduced", "full"):
        if mode in candidates:
            return mode

    return "full"


# ─────────────────────────────────────────────
# CONFIG BUILDER
# ─────────────────────────────────────────────

def _build_session_config(
    briefing:      dict,
    size_mode:     str,
    vix_level:     float | None,
    now:           datetime,
    today_str:     str,
    events:        list,
    prior_states:  list | None = None,
    recent_grades: list | None = None,
) -> dict:
    confidence   = float(briefing.get("confidence", 0.0))
    regime       = briefing.get("regime", "unknown")
    cynthia_bias = briefing.get("bias", "Neutral")

    # Instrument sizes
    instruments = {}
    for key, sizes in cfg.INSTRUMENT_SIZES.items():
        contracts = sizes[size_mode]
        instruments[key] = {"contracts": contracts, "enabled": contracts > 0}

    # Strategy enablement
    strategies = {"Mando": True, "Fredo": True, "Adrienne": True}

    if size_mode == "stand_down":
        strategies = {"Mando": False, "Fredo": False, "Adrienne": False}
    else:
        # Mando off on minimal + ranging
        if size_mode == "minimal" and regime == "ranging":
            strategies["Mando"] = False

        # Adrienne off if any Tier 1 event today
        for event in events:
            if any(kw in event["title"].lower() for kw in cfg.TIER1_KEYWORDS):
                strategies["Adrienne"] = False
                break

    # Daily loss limit
    loss_limit = round(DAILY_LOSS_LIMIT * cfg.LOSS_LIMIT_MULTIPLIERS[size_mode], 2)

    # EXT-1: Runner contract — only in full mode with high confidence and manageable VIX
    runner_enabled = (
        size_mode == "full"
        and confidence >= cfg.CONFIDENCE_FULL
        and vix_level is not None
        and vix_level <= cfg.RUNNER_VIX_FLATTEN_THRESHOLD
    )

    # EXT-2: Second Day Play — trending regime, directional bias, profitable prior day, no CB hit
    prior_day      = (prior_states or [])[0] if prior_states else None
    second_day_mode = (
        size_mode in ("full", "reduced")
        and regime == "trending"
        and cynthia_bias in ("Bullish", "Bearish")
        and confidence >= cfg.CONFIDENCE_FULL
        and prior_day is not None
        and prior_day.get("gross_pnl", 0) >= cfg.SECOND_DAY_MIN_PRIOR_PNL
        and not prior_day.get("circuit_breaker_hit")
    )

    # EXT-3: Gap and Go — Cynthia flagged risk OR Tier 1/2 event today
    has_catalyst   = bool(briefing.get("risk_alerts"))
    has_econ_event = any(
        any(kw in event["title"].lower() for kw in cfg.TIER1_KEYWORDS | cfg.TIER2_KEYWORDS)
        for event in events
    )
    gap_and_go_enabled = has_catalyst or has_econ_event

    # Compute grade streak for notes
    grade_streak = 0
    for g in (recent_grades or []):
        if g.get("session_grade") in cfg.WEAK_GRADES:
            grade_streak += 1
        else:
            break

    notes = _generate_notes(briefing, size_mode, vix_level, runner_enabled, second_day_mode, gap_and_go_enabled, grade_streak)

    return {
        "session_date":            today_str,
        "configured_by":           "andres",
        "configuration_timestamp": now.isoformat(),
        "cynthia_confidence":      confidence,
        "cynthia_bias":            cynthia_bias,
        "regime":                  regime,
        "vix_level":               vix_level,
        "size_mode":               size_mode,
        "daily_loss_limit":        loss_limit,
        "instruments":             instruments,
        "strategies":              strategies,
        "runner_enabled":          runner_enabled,
        "runner_contracts":        1 if runner_enabled else 0,
        "second_day_mode":         second_day_mode,
        "gap_and_go_enabled":      gap_and_go_enabled,
        "grade_streak":            grade_streak,
        "andres_notes":            notes,
    }


def _generate_notes(
    briefing:           dict,
    size_mode:          str,
    vix_level:          float | None,
    runner_enabled:     bool = False,
    second_day_mode:    bool = False,
    gap_and_go_enabled: bool = False,
    grade_streak:       int = 0,
) -> str:
    bias       = briefing.get("bias", "Neutral")
    regime     = briefing.get("regime", "unknown")
    confidence = float(briefing.get("confidence", 0.0))
    size_rec   = briefing.get("size_recommendation", "—")

    mode_labels = {
        "full":       "Full size authorized.",
        "reduced":    "Reduced size — elevated risk or moderate confidence.",
        "minimal":    "Minimal size — low confidence or unfavorable regime.",
        "stand_down": "Session closed — stand-down conditions met.",
    }

    parts = [mode_labels.get(size_mode, "")]
    parts.append(f"Cynthia: {bias} bias, {regime} regime, confidence {confidence:.0%}.")
    if vix_level is not None:
        parts.append(f"VIX: {vix_level:.2f}.")
    if size_rec.lower() != size_mode and size_rec.lower() != "full":
        parts.append(f"Cynthia recommended {size_rec}.")
    if runner_enabled:
        parts.append("Runner contract active — trailing stop beyond T2.")
    if second_day_mode:
        parts.append("Second Day Play enabled — pullback re-entry mode active.")
    if gap_and_go_enabled:
        parts.append("Gap and Go enabled — opening range filter bypass available on catalyst gap.")
    if grade_streak >= cfg.WEAK_GRADE_STREAK_THRESHOLD:
        parts.append(f"⚠️ Cathy flagged {grade_streak} consecutive WEAK/REVIEW sessions — size capped at reduced.")

    return " ".join(parts)


# ─────────────────────────────────────────────
# APPLY CONFIG TO RUNTIME STATE
# ─────────────────────────────────────────────

def _apply_session_config(config: dict):
    session_config.clear()
    session_config.update(config)

    for name, enabled in config["strategies"].items():
        if name in strategy_enabled:
            strategy_enabled[name] = enabled

    # EXT-2: sync SecondDay toggle from session config
    strategy_enabled["SecondDay"] = bool(config.get("second_day_mode", False))

    risk_state["daily_loss_limit"] = config["daily_loss_limit"]
    save_state()

    log.info(
        f"Andres: applied config — strategies={config['strategies']} "
        f"loss_limit={config['daily_loss_limit']}"
    )


# ─────────────────────────────────────────────
# PERSISTENCE
# ─────────────────────────────────────────────

def _log_to_db(config: dict, briefing_row: dict, vix_level: float | None = None):
    try:
        insert_session(
            session_date       = config["session_date"],
            configured_at      = config["configuration_timestamp"],
            cynthia_confidence = config["cynthia_confidence"],
            cynthia_bias       = config.get("cynthia_bias"),
            regime             = config["regime"],
            vix_level          = config.get("vix_level", vix_level),
            size_mode          = config["size_mode"],
            daily_loss_limit   = config["daily_loss_limit"],
            runner_enabled     = bool(config.get("runner_enabled")),
            second_day_mode    = bool(config.get("second_day_mode")),
            gap_and_go_enabled = bool(config.get("gap_and_go_enabled")),
            instruments        = config["instruments"],
            strategies         = config["strategies"],
            andres_notes       = config["andres_notes"],
            fallback_mode      = False,
            inputs             = {"briefing": briefing_row.get("payload", {})},
        )
    except Exception as e:
        log.error(f"Andres: failed to log session to SQLite — {e}")


def load_todays_session():
    """Load today's session config from SQLite on startup (if Andres already ran)."""
    from datetime import date
    today_str = date.today().isoformat()
    try:
        row = get_latest_session(session_date=today_str)
        if not row:
            return
        # Reconstruct config dict and apply
        config = {
            "session_date":            row["session_date"],
            "configured_by":           "andres",
            "configuration_timestamp": row["configured_at"],
            "cynthia_confidence":      row["cynthia_confidence"],
            "cynthia_bias":            row.get("cynthia_bias"),
            "regime":                  row["regime"],
            "vix_level":               row.get("vix_level"),
            "size_mode":               row["size_mode"],
            "daily_loss_limit":        row["daily_loss_limit"],
            "runner_enabled":          bool(row.get("runner_enabled")),
            "second_day_mode":         bool(row.get("second_day_mode")),
            "gap_and_go_enabled":      bool(row.get("gap_and_go_enabled")),
            "instruments":             row["instruments"],
            "strategies":              row["strategies"],
            "andres_notes":            row.get("andres_notes", ""),
        }
        session_config.update(config)
        risk_state["daily_loss_limit"] = config["daily_loss_limit"]
        for name, enabled in config["strategies"].items():
            if name in strategy_enabled:
                strategy_enabled[name] = enabled
        strategy_enabled["SecondDay"] = bool(config.get("second_day_mode", False))
        log.info(
            f"Andres: restored session config from SQLite — "
            f"mode={config['size_mode']} runner={config.get('runner_enabled', False)} "
            f"second_day={config.get('second_day_mode', False)} "
            f"gap_and_go={config.get('gap_and_go_enabled', False)}"
        )
    except Exception as e:
        log.warning(f"Andres: could not restore session config — {e}")


# ─────────────────────────────────────────────
# DISCORD
# ─────────────────────────────────────────────

def _post_discord(config: dict):
    if not DISCORD_BRIEFING_URL:
        return

    mode        = config["size_mode"]
    mode_emoji  = {"full": "✅", "reduced": "⚠️", "minimal": "🟡", "stand_down": "🛑"}.get(mode, "❓")
    instruments = config["instruments"]
    strategies  = config["strategies"]

    inst_lines  = [
        f"**{k}**: {v['contracts']}ct {'✅' if v['enabled'] else '❌'}"
        for k, v in instruments.items()
    ]
    strat_lines = [
        f"**{k}**: {'✅' if v else '❌'}"
        for k, v in strategies.items()
    ]

    fields = [
        {"name": f"{mode_emoji} Mode",       "value": mode.replace("_", " ").title(), "inline": True},
        {"name": "Confidence",               "value": f"{config['cynthia_confidence']:.0%}",         "inline": True},
        {"name": "Regime",                   "value": config.get("regime", "—").title(),              "inline": True},
        {"name": "📊 Instruments",           "value": "\n".join(inst_lines),                          "inline": True},
        {"name": "🎯 Strategies",            "value": "\n".join(strat_lines),                         "inline": True},
        {"name": "💰 Daily Loss Limit",      "value": f"${config['daily_loss_limit']:.0f}",                                   "inline": True},
        {"name": "🏃 Runner",               "value": "✅ Active" if config.get("runner_enabled")     else "❌ Off", "inline": True},
        {"name": "📅 Second Day",           "value": "✅ Active" if config.get("second_day_mode")   else "❌ Off", "inline": True},
        {"name": "⚡ Gap & Go",             "value": "✅ Active" if config.get("gap_and_go_enabled") else "❌ Off", "inline": True},
        {"name": "📊 Cathy Grade Streak",   "value": f"⚠️ {config['grade_streak']} WEAK/REVIEW" if config.get("grade_streak", 0) >= cfg.WEAK_GRADE_STREAK_THRESHOLD else f"{config.get('grade_streak', 0)} (ok)", "inline": True},
        {"name": "📝 Notes",                "value": config.get("andres_notes", "—"),                                "inline": False},
    ]

    color = {"full": 0x00C851, "reduced": 0xFF8800, "minimal": 0xFFCC00, "stand_down": 0xFF4444}.get(mode, 0x888888)

    embed = {
        "embeds": [{
            "title":     f"🤵 Andres Session Configuration — {config['session_date']}",
            "color":     color,
            "fields":    fields,
            "footer":    {"text": "SSMB • Andres"},
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
        log.info("Andres: session config posted to Discord")
    except requests.RequestException as e:
        log.error(f"Andres: Discord post failed — {e}")


# ─────────────────────────────────────────────
# FALLBACK MODE
# ─────────────────────────────────────────────

def _fallback_mode(reason: str, today_str: str, now: datetime, recent_grades: list | None = None) -> dict:
    log.warning(f"Andres: fallback mode — {reason}")

    config = {
        "session_date":            today_str,
        "configured_by":           "andres_fallback",
        "configuration_timestamp": now.isoformat(),
        "cynthia_confidence":      None,
        "regime":                  "unknown",
        "size_mode":               "minimal",
        "daily_loss_limit":        round(DAILY_LOSS_LIMIT * cfg.LOSS_LIMIT_MULTIPLIERS["minimal"], 2),
        "instruments":             {k: {"contracts": v["minimal"], "enabled": v["minimal"] > 0}
                                    for k, v in cfg.INSTRUMENT_SIZES.items()},
        "strategies":              {"Mando": True, "Fredo": True, "Adrienne": True},
        "andres_notes":            f"Fallback mode: {reason}",
    }

    _apply_session_config(config)

    try:
        insert_session(
            session_date       = today_str,
            configured_at      = now.isoformat(),
            cynthia_confidence = None,
            regime             = None,
            size_mode          = "minimal",
            daily_loss_limit   = config["daily_loss_limit"],
            instruments        = config["instruments"],
            strategies         = config["strategies"],
            andres_notes       = config["andres_notes"],
            fallback_mode      = True,
            fallback_reason    = reason,
        )
    except Exception as e:
        log.error(f"Andres: failed to log fallback session — {e}")

    if DISCORD_BRIEFING_URL:
        streak = 0
        for g in (recent_grades or []):
            if g.get("session_grade") in cfg.WEAK_GRADES:
                streak += 1
            else:
                break
        grade_value = f"⚠️ {streak} WEAK/REVIEW" if streak >= cfg.WEAK_GRADE_STREAK_THRESHOLD else f"{streak} (ok)"

        embed = {
            "embeds": [{
                "title":       "⚠️ Andres Fallback Mode Active",
                "description": f"{reason}\n\nMinimum parameters applied. All strategies enabled at minimal size.",
                "color":       0xFF8800,
                "fields": [
                    {"name": "📊 Cathy Grade Streak", "value": grade_value, "inline": True},
                ],
                "footer":      {"text": "SSMB • Andres"},
                "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
            }]
        }
        try:
            requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        except Exception:
            pass

    return config

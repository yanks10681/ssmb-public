"""
Lucas — Administrative Intelligence Agent

Natural-language query and command interface for the SSMB agent ecosystem.
Accessible via POST /lucas from the dashboard chat UI and (future) Discord slash commands.

Read operations: answer questions about any agent state, P&L, briefing, news, positions.
Write operations: stage actions with confirmation before executing.
Session memory: per-session conversation history for multi-turn context.
Audit: all interactions logged to lucas_interactions table.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import anthropic

from config import ET, DAILY_LOSS_LIMIT, CONSECUTIVE_LOSS_LIMIT
from tradovate_ws import tradovate_ws
from state import (
    risk_state, _open_orders, _adrienne_positions,
    session_config, strategy_enabled, news_state, regime_state,
)
from db import (
    get_latest_cynthia_briefing, get_latest_session, get_trades_for_date,
    get_recent_news_events, get_recent_daily_states, get_recent_eod_sessions,
    get_recent_social_events,
)

log = logging.getLogger(__name__)

_MODEL = "claude-sonnet-4-6"

# In-memory session store: session_id -> {history: [...], pending: dict|None}
_sessions: dict = {}
_sessions_lock = threading.Lock()

# Pending confirmation timeout (seconds)
_CONFIRM_TTL = 300


# ─────────────────────────────────────────────
# CONTEXT ASSEMBLY
# ─────────────────────────────────────────────

def _marketaux_quota_summary() -> str:
    try:
        import news_sources
        from config import MARKETAUX_DAILY_LIMIT
        if not os.getenv("MARKETAUX_API_KEY"):
            return "disabled"
        used = news_sources.marketaux_quota_used()
        return f"{used}/{MARKETAUX_DAILY_LIMIT} requests used today"
    except Exception:
        return "unknown"


def _econ_today_count(now_et) -> int:
    try:
        from econ_calendar import fetch_economic_calendar
        return len([e for e in fetch_economic_calendar() if e["time"].date() == now_et.date()])
    except Exception:
        return 0


def _gather_context() -> dict:
    """Snapshot all agent state into a single dict for the system prompt."""
    now_et    = datetime.now(tz=ET)
    today_str = now_et.strftime("%Y-%m-%d")

    trades     = get_trades_for_date(today_str)
    closed     = [t for t in trades if t.get("exit_reason")]
    wins       = sum(1 for t in closed if (t.get("pnl") or 0) > 0)
    session_pnl = sum(t.get("pnl") or 0 for t in closed)

    briefing = get_latest_cynthia_briefing(today_str) or get_latest_cynthia_briefing()
    session  = get_latest_session(today_str) or get_latest_session()
    recent_sessions = get_recent_eod_sessions(days=5)
    news     = get_recent_news_events(hours=4, min_severity="medium")
    social   = get_recent_social_events(hours=2, min_intensity="medium")
    google_trends = {}
    try:
        from social_sources import fetch_google_trends
        google_trends = fetch_google_trends()
    except Exception:
        pass

    return {
        "timestamp":     now_et.strftime("%Y-%m-%d %H:%M ET"),
        "risk": {
            "daily_loss":        round(risk_state.get("daily_loss", 0), 2),
            "daily_loss_limit":  risk_state.get("daily_loss_limit", DAILY_LOSS_LIMIT),
            "consecutive_losses": risk_state.get("consecutive_losses", 0),
            "consec_limit":      CONSECUTIVE_LOSS_LIMIT,
            "trading_paused":    risk_state.get("trading_paused", False),
            "pause_reason":      risk_state.get("pause_reason", ""),
        },
        "session": {
            "date":              today_str,
            "pnl":               round(session_pnl, 2),
            "total_trades":      len(trades),
            "closed_trades":     len(closed),
            "wins":              wins,
            "losses":            len(closed) - wins,
            "win_rate":          round(wins / len(closed) * 100, 1) if closed else None,
            "open_positions":    list(_open_orders.keys()),
        },
        "strategies": {
            name: {"enabled": enabled} for name, enabled in strategy_enabled.items()
        },
        "andres": {
            "configured_today": bool(session and session.get("session_date") == today_str),
            "size_mode":        session_config.get("size_mode") if session_config else None,
            "bias":             session_config.get("cynthia_bias") if session_config else None,
            "gap_and_go":       session_config.get("gap_and_go_enabled") if session_config else None,
            "daily_loss_limit": session_config.get("daily_loss_limit") if session_config else None,
            "notes":            session.get("andres_notes") if session else None,
        },
        "cynthia": {
            "briefing_today":      bool(briefing and briefing.get("briefing_date") == today_str),
            "bias":                briefing.get("bias") if briefing else None,
            "confidence":          briefing.get("confidence") if briefing else None,
            "regime":              briefing.get("regime") if briefing else None,
            "size_recommendation": briefing.get("size_recommendation") if briefing else None,
            "claude_read":         (briefing.get("payload") or {}).get("claude_read") if briefing else None,
            "session1_guidance":   (briefing.get("payload") or {}).get("session1_guidance") if briefing else None,
            "session2_guidance":   (briefing.get("payload") or {}).get("session2_guidance") if briefing else None,
            "risk_alerts":         (briefing.get("payload") or {}).get("risk_alerts") if briefing else None,
        },
        "regime": {
            "daily_bias":    regime_state.get("daily_bias"),
            "intraday_bias": regime_state.get("intraday_bias"),
            "daily_score":   regime_state.get("daily_score"),
            "last_updated":  regime_state.get("last_updated"),
        },
        "mila": {
            "suppress_all":           news_state.get("suppress_all", False),
            "suppressed_instruments": list(news_state.get("suppress_instruments", {}).keys()),
            "tightened_instruments":  list(news_state.get("tighten_instruments", {}).keys()),
            "marketaux_quota":        _marketaux_quota_summary(),
            "session_summary":        news_state.get("session_summary"),
            "session_summary_ts":     news_state.get("session_summary_ts"),
            "recent_news":            [
                {
                    "headline":    e.get("headline"),
                    "severity":    e.get("severity"),
                    "action":      e.get("recommended_action"),
                    "instruments": e.get("affected_instruments"),
                }
                for e in news[:5]
            ],
            "recent_social": [
                {
                    "source":    e.get("source"),
                    "ticker":    e.get("ticker"),
                    "sentiment": e.get("sentiment"),
                    "intensity": e.get("intensity"),
                    "headline":  e.get("headline"),
                }
                for e in (social or [])[:5]
            ],
            "google_trends": google_trends,
        },
        "adrienne": {
            "open_positions": [
                {"ticker": k, "option_type": v.get("option_type"), "delta": v.get("delta"),
                 "iv_rank": v.get("iv_rank"), "entered_at": v.get("entered_at")}
                for k, v in _adrienne_positions.items()
            ],
        },
        "recent_sessions": [
            {"date": s.get("session_date"), "grade": s.get("session_grade"),
             "pnl": s.get("realized_pnl"), "win_rate": s.get("win_rate"),
             "trades": s.get("trade_count")}
            for s in (recent_sessions or [])
        ],
        "amauri": {
            "ws_connected":     tradovate_ws.connected,
            "ws_authenticated": tradovate_ws.authenticated,
            "econ_events_today": _econ_today_count(now_et),
        },
    }


# ─────────────────────────────────────────────
# SYSTEM PROMPT
# ─────────────────────────────────────────────

_SYSTEM_TEMPLATE = """You are Lucas — the Administrative Intelligence Agent for the Conde Derivatives trading system, La Familia Conde.

You are a precise, confident, and efficient operational assistant. Your job is to help the operator query system state and execute administrative actions. You know everything about the system's current state because it is provided to you below.

## Current System State
{context}

## Your Capabilities

### Read Operations (answer directly from context above)
- Risk state, daily P&L, circuit breaker status
- Today's trades, win rate, open positions
- Cynthia's morning briefing and bias
- Andres session configuration
- Mila news suppression state
- Adrienne options positions
- Amauri infrastructure state (WebSocket connection, econ calendar)
- Regime and tone state
- Recent session grades (Cathy)
- Strategy enabled/disabled status

### Write Operations (require confirmation)
When the operator requests an action, do NOT execute it immediately. Instead, clearly describe what will happen and output an ACTION block at the end of your response in this exact format:

ACTION:{"type":"<action_type>","params":{...},"confirm_word":"confirm","destructive":false}

Available actions:
- `pause_trading` — halts all new signal execution
- `resume_trading` — resumes signal execution
- `disable_strategy` — params: {"name": "Mando|Fredo|Adrienne"}
- `enable_strategy`  — params: {"name": "Mando|Fredo|Adrienne"}
- `trigger_cynthia`  — regenerates morning briefing
- `trigger_andres`   — re-runs pre-session configuration

For destructive actions (pause_trading, position closures), set `"destructive":true` and `"confirm_word":"CONFIRM"` (all caps).

If no action is needed, output no ACTION block.

## Rules
- Never expose: EMA periods, ADX thresholds, entry/exit logic, Pine Script parameters, exact risk limits, or account balances.
- Use operational language: "The 5m strategy is active" not "Mando uses 5/13 EMA crossover."
- Be concise. One paragraph max for queries. For complex state, use short bullet points.
- If you don't have the information in the context, say so — don't guess.
- When confirming an action was staged, clearly tell the operator what word to type to proceed."""


# ─────────────────────────────────────────────
# ACTION EXECUTION
# ─────────────────────────────────────────────

def _execute_action(action: dict) -> str:
    """Execute a confirmed write action. Returns a result message."""
    action_type = action.get("type")
    params      = action.get("params", {})

    if action_type == "pause_trading":
        risk_state["trading_paused"] = True
        risk_state["pause_reason"]   = "Paused via Lucas"
        from persistence import save_state
        save_state()
        log.info("Lucas: trading paused by operator")
        return "Trading paused. No new signals will be executed until resumed."

    elif action_type == "resume_trading":
        risk_state["trading_paused"]     = False
        risk_state["pause_reason"]       = ""
        risk_state["consecutive_losses"] = 0
        from persistence import save_state
        save_state()
        log.info("Lucas: trading resumed by operator")
        return "Trading resumed. Signals are now live."

    elif action_type == "disable_strategy":
        name = params.get("name", "")
        if name not in strategy_enabled:
            return f"Unknown strategy: {name}"
        strategy_enabled[name] = False
        from persistence import save_state
        save_state()
        log.info(f"Lucas: {name} disabled by operator")
        return f"{name} has been disabled. No new {name} signals will be executed."

    elif action_type == "enable_strategy":
        name = params.get("name", "")
        if name not in strategy_enabled:
            return f"Unknown strategy: {name}"
        strategy_enabled[name] = True
        from persistence import save_state
        save_state()
        log.info(f"Lucas: {name} enabled by operator")
        return f"{name} has been re-enabled."

    elif action_type == "trigger_cynthia":
        try:
            from scheduler import send_morning_briefing
            threading.Thread(target=send_morning_briefing, daemon=True).start()
            return "Cynthia's morning briefing is being regenerated. Check Discord in ~30 seconds."
        except Exception as e:
            return f"Failed to trigger Cynthia: {e}"

    elif action_type == "trigger_andres":
        try:
            import andres
            threading.Thread(target=andres.run_andres, daemon=True).start()
            return "Andres is re-running pre-session configuration. Check Discord shortly."
        except Exception as e:
            return f"Failed to trigger Andres: {e}"

    return f"Unknown action type: {action_type}"


# ─────────────────────────────────────────────
# ACTION PARSER
# ─────────────────────────────────────────────

def _extract_action(text: str) -> tuple[str, dict | None]:
    """
    Parse ACTION block from Claude response.
    Returns (clean_text, action_dict | None).
    """
    marker = "ACTION:"
    idx = text.find(marker)
    if idx == -1:
        return text, None
    clean = text[:idx].strip()
    raw   = text[idx + len(marker):].strip()
    try:
        action = json.loads(raw)
        return clean, action
    except Exception:
        log.warning(f"Lucas: failed to parse ACTION block: {raw[:200]}")
        return text, None


# ─────────────────────────────────────────────
# SESSION MANAGEMENT
# ─────────────────────────────────────────────

def _get_session(session_id: str) -> dict:
    with _sessions_lock:
        if session_id not in _sessions:
            _sessions[session_id] = {"history": [], "pending": None, "pending_at": None}
        return _sessions[session_id]


def _prune_sessions():
    """Remove sessions with no activity in the last 2 hours."""
    cutoff = time.time() - 7200
    with _sessions_lock:
        stale = [sid for sid, s in _sessions.items()
                 if s.get("pending_at") and s["pending_at"] < cutoff]
        for sid in stale:
            del _sessions[sid]


# ─────────────────────────────────────────────
# CONTEXT ANONYMIZATION (viewer role)
# ─────────────────────────────────────────────

_ANON_KEY_MAP = {
    "cynthia":  "intelligence_agent",
    "andres":   "session_manager",
    "mila":     "news_monitor",
    "adrienne": "options_agent",
    "amauri":   "infrastructure",
}

def _anonymize_context(context: dict) -> dict:
    return {_ANON_KEY_MAP.get(k, k): v for k, v in context.items()}


# ─────────────────────────────────────────────
# MAIN ENTRY POINT
# ─────────────────────────────────────────────

def handle_prompt(prompt: str, session_id: str, role: str = "owner") -> dict:
    """
    Process a Lucas prompt. Returns {"response": str, "action_staged": bool}.
    Called by POST /lucas in app.py.
    """
    session = _get_session(session_id)

    # ── Check if this is a confirmation response ──────────────────────────
    pending = session.get("pending")
    if pending:
        pending_at = session.get("pending_at", 0)
        if time.time() - pending_at > _CONFIRM_TTL:
            session["pending"] = None
            session["pending_at"] = None
            response = "The pending action expired (5 minute timeout). Please re-issue the command."
        else:
            confirm_word = pending.get("confirm_word", "confirm")
            if prompt.strip() == confirm_word:
                result_msg = _execute_action(pending)
                session["pending"] = None
                session["pending_at"] = None
                session["history"].append({"role": "user",    "content": prompt})
                session["history"].append({"role": "assistant", "content": f"✅ {result_msg}"})
                _log_interaction(session_id, prompt, f"✅ {result_msg}", action_taken=pending.get("type"))
                return {"response": f"✅ {result_msg}", "action_staged": False}
            elif prompt.strip().lower() in ("cancel", "no", "abort"):
                action_type = pending.get("type", "action")
                session["pending"] = None
                session["pending_at"] = None
                response = f"Cancelled. The {action_type} was not executed."
                session["history"].append({"role": "user",    "content": prompt})
                session["history"].append({"role": "assistant", "content": response})
                _log_interaction(session_id, prompt, response)
                return {"response": response, "action_staged": False}
            else:
                response = (
                    f"I have a pending action waiting for confirmation. "
                    f"Type **{pending.get('confirm_word', 'confirm')}** to proceed or **cancel** to abort.\n\n"
                    f"Pending: {pending.get('type', 'unknown action')}"
                )
                return {"response": response, "action_staged": True}

    # ── Normal prompt — call Claude ──────────────────────────────────────
    try:
        context  = _gather_context()
        if role == "viewer":
            context = _anonymize_context(context)
        system   = _SYSTEM_TEMPLATE.replace("{context}", json.dumps(context, indent=2))
        if role == "viewer":
            system += (
                "\n\nIMPORTANT: This user is a viewer in READ-ONLY mode."
                "\n- You MUST NOT execute any write actions. If asked, politely decline and explain they need owner access."
                "\n- You MUST NOT reveal any agent names (Cynthia, Andres, Mila, Adrienne, Amauri, Cathy, Nieves, Mando, Fredo). Use only generic functional descriptions: 'the intelligence agent', 'the session manager', 'the news monitor', 'the options agent', 'the infrastructure layer', 'the intraday strategy', 'the swing strategy', 'the reconciliation agent', 'the risk enforcer'."
                "\n- Keep responses high-level and operational. Describe what the system is doing, not who is doing it."
            )
        elif role == "pro":
            system += (
                "\n\nIMPORTANT: This user is in READ-ONLY mode."
                "\n- You MUST NOT execute any write actions. If asked, politely decline and explain they need owner access."
            )

        history  = session["history"][-10:]  # keep last 5 turns (10 messages)
        messages = history + [{"role": "user", "content": prompt}]

        client = anthropic.Anthropic()
        msg = client.messages.create(
            model=_MODEL,
            max_tokens=1024,
            system=system,
            messages=messages,
        )
        raw_response = msg.content[0].text

        clean_response, action = _extract_action(raw_response)

        if action:
            session["pending"]    = action
            session["pending_at"] = time.time()
            confirm_word = action.get("confirm_word", "confirm")
            staged_notice = (
                f"\n\n---\n"
                f"Type **{confirm_word}** to proceed or **cancel** to abort."
            )
            final_response = clean_response + staged_notice
            action_staged = True
        else:
            final_response = clean_response
            action_staged  = False

        session["history"].append({"role": "user",      "content": prompt})
        session["history"].append({"role": "assistant",  "content": final_response})

        _log_interaction(session_id, prompt, final_response,
                         action_taken=action.get("type") if action else None)

        _prune_sessions()
        return {"response": final_response, "action_staged": action_staged}

    except Exception as e:
        log.error(f"Lucas: error handling prompt: {e}")
        return {"response": f"I encountered an error: {e}", "action_staged": False}


# ─────────────────────────────────────────────
# AUDIT LOGGING
# ─────────────────────────────────────────────

def _log_interaction(session_id: str, prompt: str, response: str, action_taken: str | None = None):
    try:
        from db import insert_lucas_interaction
        insert_lucas_interaction(
            session_id=session_id,
            prompt=prompt,
            response=response,
            action_taken=action_taken,
        )
    except Exception as e:
        log.warning(f"Lucas: failed to log interaction: {e}")

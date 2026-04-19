"""
Signal Commentary Agent — async post-execution analysis for Mando and Fredo signals.

After order placement, runs in a daemon thread to call Claude Haiku with full context:
signal payload + indicators, Andres session config, Cynthia brief, current risk state.
Posts a commentary embed to the same Discord channel as the signal.

Gated by SIGNAL_COMMENTARY=true env var. Never blocks the execution path.
"""

import json
import logging
import threading
import time

import anthropic

from config import ET, DISCORD_WEBHOOK_URL, DISCORD_INTRADAY_URL, SIGNAL_COMMENTARY
from discord import send_to_discord
from db import get_latest_session, get_latest_cynthia_briefing
from state import session_config

log = logging.getLogger(__name__)

_MODEL = "claude-haiku-4-5-20251001"

_SYSTEM = """You are a quantitative trading analyst reviewing a futures signal.
Given the signal, session context, and risk state, produce a structured JSON commentary.
Be concise and precise. Output ONLY valid JSON with these exact keys:
{
  "alignment": "strong|moderate|weak|conflicted",
  "confidence": "high|medium|low",
  "indicator_notes": "2-3 sentences on what the indicators say",
  "session_notes": "1-2 sentences on how session context bears on this trade",
  "watch_for": "1-2 sentences on what to monitor post-entry",
  "concerns": "key risk or concern, or null if none",
  "one_liner": "≤15 word trade thesis"
}"""


def _build_prompt(payload: dict, risk_ctx: dict) -> str:
    session = get_latest_session()
    briefing = get_latest_cynthia_briefing()

    signal_block = json.dumps({
        k: payload[k] for k in (
            "ticker", "side", "entry", "stop", "target1", "target2",
            "interval", "mode", "signal_strength",
            "adx", "fast_ema", "slow_ema", "htf_ema",
            "vwap", "atr", "macd_hist",
        ) if k in payload
    }, indent=2)

    session_block = json.dumps({
        "size_mode":        session.get("size_mode") if session else None,
        "bias":             session.get("bias") if session else None,
        "regime":           session.get("regime") if session else None,
        "vix":              session.get("vix") if session else None,
        "confidence":       session.get("confidence") if session else None,
        "gap_and_go":       session_config.get("gap_and_go_enabled"),
        "mando_enabled":    session_config.get("mando_enabled"),
        "fredo_enabled":    session_config.get("fredo_enabled"),
    }, indent=2)

    briefing_block = json.dumps({
        "bias":       briefing.get("bias") if briefing else None,
        "confidence": briefing.get("confidence") if briefing else None,
        "summary":    (briefing.get("summary") or "")[:400] if briefing else None,
    }, indent=2)

    risk_block = json.dumps(risk_ctx, indent=2)

    return f"""## Signal
{signal_block}

## Andres Session Config
{session_block}

## Cynthia Morning Brief
{briefing_block}

## Current Risk State
{risk_block}

Analyze and return the JSON commentary."""


def _post_commentary(payload: dict, commentary: dict, interval: str):
    ticker   = payload.get("ticker", "")
    side     = payload.get("side", "BUY")
    one_liner = commentary.get("one_liner", "")
    alignment = commentary.get("alignment", "").upper()
    confidence = commentary.get("confidence", "").upper()
    indicator_notes = commentary.get("indicator_notes", "")
    session_notes   = commentary.get("session_notes", "")
    watch_for       = commentary.get("watch_for", "")
    concerns        = commentary.get("concerns")

    color = {"STRONG": 0x00d26a, "MODERATE": 0xf0b429, "WEAK": 0xff6b35, "CONFLICTED": 0xcc3300}.get(alignment, 0x5865f2)

    fields = [
        {"name": "Thesis",           "value": one_liner,       "inline": False},
        {"name": "Alignment",        "value": alignment,       "inline": True},
        {"name": "Confidence",       "value": confidence,      "inline": True},
        {"name": "Indicators",       "value": indicator_notes, "inline": False},
        {"name": "Session Context",  "value": session_notes,   "inline": False},
        {"name": "Watch For",        "value": watch_for,       "inline": False},
    ]
    if concerns:
        fields.append({"name": "⚠ Concerns", "value": concerns, "inline": False})

    embed = {
        "title":       f"🧠 Signal Commentary — {ticker} {side}",
        "description": "*Async analysis by Signal Agent*",
        "color":       color,
        "fields":      fields,
        "footer":      {"text": "signal_agent · claude-haiku"},
    }

    send_to_discord(embed, interval=interval)


def _worker(payload: dict, risk_ctx: dict):
    client = anthropic.Anthropic()
    prompt = _build_prompt(payload, risk_ctx)
    msg    = None
    for attempt, delay in enumerate((1, 2, 4, None)):
        try:
            msg = client.messages.create(
                model=_MODEL,
                max_tokens=512,
                system=_SYSTEM,
                messages=[{"role": "user", "content": prompt}],
            )
            break
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as e:
            if delay is None:
                log.error(f"signal_agent: API failed after retries for {payload.get('ticker')}: {e}")
                return
            log.warning(f"signal_agent: transient error (attempt {attempt + 1}/3) — retrying in {delay}s")
            time.sleep(delay)
        except Exception as e:
            log.error(f"signal_agent: commentary failed for {payload.get('ticker')}: {e}")
            return

    if msg is None:
        return

    try:
        raw = msg.content[0].text.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        commentary = json.loads(raw)
        interval   = str(payload.get("interval", "30"))
        _post_commentary(payload, commentary, interval)
    except Exception as e:
        log.error(f"signal_agent: response parse failed for {payload.get('ticker')}: {e}")


def run_signal_commentary(payload: dict, risk_ctx: dict):
    """Spawn a daemon thread to generate and post signal commentary. Non-blocking."""
    if not SIGNAL_COMMENTARY:
        return
    t = threading.Thread(target=_worker, args=(payload, risk_ctx), daemon=True)
    t.start()

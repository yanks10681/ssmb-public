"""
Cynthia — Morning Intelligence Agent
Assembles pre-market context, calls Claude API for the daily briefing,
and posts the result to Discord #market-briefings.
"""

import json
import logging
import os
import time
import requests
from datetime import datetime, timezone

import anthropic

from config import ET, DISCORD_BRIEFING_URL
from econ_calendar import fetch_economic_calendar
from tradovate import get_overnight_quotes
from utils import get_vix
from db import get_recent_daily_states, get_latest_regime, insert_cynthia_briefing, get_recent_news_events, get_recent_nieves_events
from state import regime_state

log = logging.getLogger(__name__)

_MODEL = "claude-opus-4-6"


# ─────────────────────────────────────────────
# DATA FORMATTERS (prompt assembly)
# ─────────────────────────────────────────────

def _fmt_events(events: list) -> str:
    if not events:
        return "No high-impact events today."
    lines = []
    for e in sorted(events, key=lambda x: x["time"]):
        line = f"  {e['time'].strftime('%H:%M ET')} — {e['title']}"
        if e.get("forecast"):
            line += f" (Forecast: {e['forecast']}, Prev: {e.get('previous', '—')})"
        lines.append(line)
    return "\n".join(lines)


def _fmt_futures(quotes: list) -> str:
    if not quotes:
        return "  Unavailable"
    lines = []
    for q in quotes:
        price   = q.get("price")
        change  = q.get("change")
        chg_pct = q.get("change_pct")
        if price is None:
            lines.append(f"  {q['symbol']}: N/A")
        else:
            arrow   = "▲" if (change or 0) >= 0 else "▼"
            chg_str = f"{change:+.2f} ({chg_pct:+.2f}%)" if change is not None else ""
            lines.append(f"  {q['symbol']}: {price:,.2f} {arrow} {chg_str}".rstrip())
    return "\n".join(lines)


def _fmt_vix(vix: dict) -> str:
    level = vix.get("level")
    if level is None:
        return "  Unavailable"
    delta     = vix.get("delta", 0) or 0
    delta_pct = vix.get("delta_pct", 0) or 0
    arrow     = "▲" if delta >= 0 else "▼"
    return f"  {level:.2f} {arrow} {delta:+.2f} ({delta_pct:+.2f}%)"


def _fmt_prior(states: list) -> str:
    if not states:
        return "  No prior session data available."
    lines = []
    for s in states:
        date    = s.get("date", "?")
        total   = s.get("total_trades", 0)
        wins    = s.get("winning_trades", 0)
        pnl     = s.get("gross_pnl", 0) or 0
        cb_hit  = s.get("circuit_breaker_hit", 0)
        wr      = f"{wins / total * 100:.0f}%" if total > 0 else "—"
        pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
        cb_str  = " ⚠ CIRCUIT BREAKER" if cb_hit else ""
        lines.append(f"  {date}: {total} trades, {wr} win rate, {pnl_str}{cb_str}")
    return "\n".join(lines)


def _fmt_news(events: list) -> str:
    if not events:
        return "  No high or critical news events in the last 24 hours."
    lines = []
    for e in events[:10]:  # cap at 10 so prompt stays concise
        sev  = e.get("severity", "?").upper()
        head = e.get("alert_headline") or e.get("headline", "?")
        bias = e.get("direction_bias", "—")
        lines.append(f"  [{sev}] {head} (bias: {bias})")
    return "\n".join(lines)


def _fmt_nieves(events: list) -> str:
    if not events:
        return "  No circuit breaker activations in the last 24 hours."
    lines = []
    for e in events:
        ts      = e.get("triggered_at", "?")[:16].replace("T", " ")
        trigger = e.get("trigger_type", "?")
        pnl     = e.get("pnl_at_trigger", 0) or 0
        pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
        status  = e.get("closure_status", "?")
        lines.append(f"  [{ts} ET] {trigger} — P&L at trigger: {pnl_str}, closure: {status}")
    return "\n".join(lines)


def _fmt_regime(daily: dict | None, intraday: dict | None) -> str:
    lines = []
    if daily:
        lines.append(f"  Daily regime: bias={daily.get('bias', '?')}, score={daily.get('score', '?')}")
    else:
        lines.append("  Daily regime: No data (treat as neutral)")

    if intraday:
        internals = intraday.get("internals_status", "?")
        vwap      = intraday.get("vwap_position", "?")
        lines.append(
            f"  Intraday tone: bias={intraday.get('bias', '?')}, "
            f"score={intraday.get('score', '?')}, "
            f"internals={internals}, VWAP={vwap}"
        )
    else:
        lines.append("  Intraday tone: No data (treat as neutral)")

    return "\n".join(lines)


def _fmt_trends(trends: dict) -> str:
    if not trends:
        return "  Google Trends data unavailable."
    lines = []
    for term, data in trends.items():
        flag = " ⬆ TRENDING" if data.get("trending") else ""
        lines.append(
            f"  {term}: current={data.get('current', '?')}, "
            f"24h avg={data.get('avg_24h', '?')}{flag}"
        )
    return "\n".join(lines) if lines else "  No notable search trends."


# ─────────────────────────────────────────────
# PROMPT BUILDER
# ─────────────────────────────────────────────

def _build_prompt(today: str, events_text: str, futures_text: str,
                  vix_text: str, prior_text: str, regime_text: str,
                  news_text: str = "", nieves_text: str = "",
                  trends_text: str = "") -> str:
    return f"""Today is {today} (Eastern Time).

ACTIVE SSMB STRATEGIES:
  Mando  — 5m intraday momentum. Instruments: MNQ (2 ct), MYM (4 ct). Fully automated.
  Fredo  — 30m swing. Instruments: MES (1 ct), MYM (4 ct). Patient setups, doesn't chase.
  MCL    — Micro Crude Oil (1 ct). Follows Mando timeframe.
  MGC    — Micro Gold (1 ct). Follows Mando timeframe.
  Options context only (no execution): SPY, QQQ, DIA

TODAY'S HIGH-IMPACT ECONOMIC CALENDAR:
{events_text}

BREAKING NEWS (last 24h, high/critical only):
{news_text}

PRIOR SESSION CIRCUIT BREAKER / SHUTDOWN EVENTS:
{nieves_text}

OVERNIGHT FUTURES (vs prior settlement):
{futures_text}

VIX:
{vix_text}

PRIOR SESSION PERFORMANCE (most recent 3 trading days):
{prior_text}

MARKET REGIME & INTERNALS:
{regime_text}

GOOGLE TRENDS (overnight search interest):
{trends_text}

TASK:
Synthesize the above data into a pre-market briefing for SSMB. Assess directional bias, \
position sizing, session-specific guidance, and active risk flags for today's trading session.

Respond with ONLY a JSON object — no preamble, no markdown fences, no explanation. \
Use exactly this schema:

{{
  "bias": "Bullish" | "Bearish" | "Neutral",
  "regime": "trending" | "ranging" | "transitional",
  "size_recommendation": "Full" | "Half" | "Skip",
  "session1_guidance": "RTH open through 11am ET — guidance for Mando (5m MNQ/MYM) and Fredo (30m MES/MYM)",
  "session2_guidance": "11am–2pm ET — continuation or fade context for both strategies",
  "risk_alerts": ["alert string", ...],
  "claude_read": "2–3 sentence narrative: the story behind today's setup",
  "confidence": 0.0–1.0
}}

Regime definitions:
- trending: clear directional momentum, breakout or strong continuation in play
- ranging: price oscillating in a band, no clear directional edge
- transitional: mixed signals, regime changing or ambiguous

Sizing rules:
- Skip: confidence < 0.35 OR a critical scheduled event dominates risk
- Half: confidence 0.35–0.54 OR regime is choppy/conflicted
- Full: confidence ≥ 0.55 AND regime is clean and directional

risk_alerts: empty array [] if no significant flags. Include VIX spikes, econ events,
regime conflicts, breadth divergence, or anything that warrants caution.

confidence: your genuine read on how clear and actionable the setup is (0 = no read, 1 = very high conviction)."""


# ─────────────────────────────────────────────
# DISCORD EMBED BUILDER
# ─────────────────────────────────────────────

def _confidence_bar(confidence: float) -> str:
    filled = round(confidence * 10)
    return "■" * filled + "□" * (10 - filled) + f"  {confidence * 100:.0f}%"


def _bias_emoji(bias: str) -> str:
    return {"Bullish": "🟢", "Bearish": "🔴", "Neutral": "🟡"}.get(bias, "⚪")


def _size_emoji(size: str) -> str:
    return {"Full": "✅", "Half": "⚠️", "Skip": "🚫"}.get(size, "❓")


def _embed_color(confidence: float) -> int:
    if confidence >= 0.70:
        return 0x00C851  # green
    if confidence >= 0.40:
        return 0xFF8800  # yellow/amber
    return 0xFF4444      # red


def format_briefing_embed(
    briefing:      dict,
    quotes:        list,
    vix:           dict,
    events:        list,
    today:         str,
    nieves_events: list | None = None,
) -> dict:
    confidence = float(briefing.get("confidence", 0.5))
    bias       = briefing.get("bias", "Neutral")
    size_rec   = briefing.get("size_recommendation", "Half")
    s1         = briefing.get("session1_guidance", "—")
    s2         = briefing.get("session2_guidance", "—")
    alerts     = briefing.get("risk_alerts", [])
    read_text  = briefing.get("claude_read", "")

    fields = [
        {"name": f"{_bias_emoji(bias)} Bias",
         "value": bias,
         "inline": True},
        {"name": f"{_size_emoji(size_rec)} Position Size",
         "value": size_rec,
         "inline": True},
        {"name": "\u200b", "value": "\u200b", "inline": True},  # spacer
        {"name": "⏰ Session 1 — Open to 11am ET",
         "value": s1,
         "inline": False},
        {"name": "🕐 Session 2 — 11am to 2pm ET",
         "value": s2,
         "inline": False},
    ]

    if alerts:
        alert_text = "\n".join(f"• {a}" for a in alerts)
        fields.append({"name": "🚨 Risk Alerts", "value": alert_text, "inline": False})

    if nieves_events:
        nieves_lines = []
        for e in nieves_events:
            ts      = (e.get("triggered_at") or "")[:16].replace("T", " ")
            trigger = e.get("trigger_type", "?")
            pnl     = e.get("pnl_at_trigger", 0) or 0
            pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
            nieves_lines.append(f"🛑 {trigger} at {ts} ET — P&L: {pnl_str}")
        fields.append({"name": "⚡ Yesterday's Shutdowns", "value": "\n".join(nieves_lines), "inline": False})

    # Futures field
    futures_lines = []
    for q in quotes:
        price   = q.get("price")
        change  = q.get("change")
        chg_pct = q.get("change_pct")
        if price is None:
            futures_lines.append(f"**{q['symbol']}**: N/A")
        else:
            arrow   = "▲" if (change or 0) >= 0 else "▼"
            chg_str = f"{change:+.2f} ({chg_pct:+.2f}%)" if change is not None else ""
            futures_lines.append(f"**{q['symbol']}**: {price:,.2f} {arrow} {chg_str}".rstrip())
    if futures_lines:
        fields.append({"name": "📈 Overnight Futures", "value": "\n".join(futures_lines), "inline": False})

    # VIX field
    vix_level = vix.get("level")
    if vix_level is not None:
        vix_delta   = vix.get("delta", 0) or 0
        vix_pct     = vix.get("delta_pct", 0) or 0
        vix_arrow   = "▲" if vix_delta >= 0 else "▼"
        vix_val_str = f"{vix_level:.2f} {vix_arrow} {vix_delta:+.2f} ({vix_pct:+.2f}%)"
    else:
        vix_val_str = "Unavailable"
    fields.append({"name": "😰 VIX", "value": vix_val_str, "inline": True})

    # Calendar field
    event_lines = []
    for e in sorted(events, key=lambda x: x["time"]):
        icon = "🔴" if e.get("importance", 1) >= 2 else "⚠️"
        event_lines.append(f"{icon} {e['time'].strftime('%H:%M ET')} — {e['title']}")
    cal_text = "\n".join(event_lines) if event_lines else "No high-impact events today"
    fields.append({"name": "📅 Calendar", "value": cal_text, "inline": False})

    # Claude's Read — in description
    description = f"*{read_text}*" if read_text else None

    embed = {
        "embeds": [{
            "title":       f"🌅 SSMB Morning Briefing — {today}",
            "description": description,
            "color":       _embed_color(confidence),
            "fields":      fields,
            "footer":      {"text": f"Cynthia  •  Confidence: {_confidence_bar(confidence)}"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    return embed


# ─────────────────────────────────────────────
# MAIN ENTRY POINT
# ─────────────────────────────────────────────

def run(force: bool = False) -> dict | None:
    """
    Assemble inputs, call Claude API, format Discord embed, post to #market-briefings.
    Returns the structured briefing dict, or None on failure.
    Skips silently on weekends unless force=True.
    """
    now = datetime.now(tz=ET)
    if now.weekday() >= 5 and not force:
        log.info("Cynthia: weekend — skipping briefing")
        return None

    today = now.strftime("%A, %B %d %Y")
    log.info("Cynthia: assembling morning briefing inputs")

    # ── 1. Economic calendar ──────────────────
    try:
        events = fetch_economic_calendar()
    except Exception as e:
        log.warning(f"Cynthia: econ calendar failed — {e}")
        events = []

    # ── 2. Overnight futures quotes ───────────
    try:
        quotes = get_overnight_quotes()
    except Exception as e:
        log.warning(f"Cynthia: overnight quotes failed — {e}")
        quotes = []

    # ── 3. VIX ────────────────────────────────
    vix = get_vix()

    # ── 4. Prior performance (last 3 days) ────
    try:
        prior_states = get_recent_daily_states(days=3)
    except Exception as e:
        log.warning(f"Cynthia: prior states fetch failed — {e}")
        prior_states = []

    # ── 5. Recent breaking news (Mila) ───────
    try:
        recent_news = get_recent_news_events(hours=24, min_severity="high")
    except Exception as e:
        log.warning(f"Cynthia: recent news fetch failed — {e}")
        recent_news = []

    # ── 5b. Prior session Nieves events ──────
    try:
        nieves_events = get_recent_nieves_events(days=1)
    except Exception as e:
        log.warning(f"Cynthia: Nieves events fetch failed — {e}")
        nieves_events = []

    # ── 5c. Google Trends (overnight supplement) ──
    google_trends = {}
    try:
        from social_sources import fetch_google_trends
        google_trends = fetch_google_trends()
    except Exception as e:
        log.debug(f"Cynthia: Google Trends unavailable — {e}")

    # ── 6. Daily regime (in-memory → SQLite fallback) ──
    daily_regime = None
    if regime_state.get("daily_bias"):
        daily_regime = {
            "bias":  regime_state["daily_bias"],
            "score": regime_state["daily_score"],
        }
    else:
        try:
            row = get_latest_regime("daily")
            if row:
                daily_regime = {"bias": row["bias"], "score": row["score"]}
        except Exception as e:
            log.warning(f"Cynthia: daily regime SQLite fallback failed — {e}")

    # ── 7. Intraday tone (in-memory → SQLite fallback) ──
    intraday_tone = None
    if regime_state.get("intraday_bias"):
        intraday_tone = {
            "bias":             regime_state["intraday_bias"],
            "score":            regime_state["intraday_score"],
            "internals_status": regime_state.get("internals_status"),
            "vwap_position":    regime_state.get("vwap_position"),
        }
    else:
        try:
            row = get_latest_regime("intraday")
            if row:
                payload = json.loads(row.get("payload_json", "{}"))
                intraday_tone = {
                    "bias":             row["bias"],
                    "score":            row["score"],
                    "internals_status": row.get("internals_status"),
                    "vwap_position":    payload.get("vwap_position"),
                }
        except Exception as e:
            log.warning(f"Cynthia: intraday regime SQLite fallback failed — {e}")

    # ── Build prompt ──────────────────────────
    prompt = _build_prompt(
        today        = today,
        events_text  = _fmt_events(events),
        futures_text = _fmt_futures(quotes),
        vix_text     = _fmt_vix(vix),
        prior_text   = _fmt_prior(prior_states),
        regime_text  = _fmt_regime(daily_regime, intraday_tone),
        news_text    = _fmt_news(recent_news),
        nieves_text  = _fmt_nieves(nieves_events),
        trends_text  = _fmt_trends(google_trends),
    )

    # ── Claude API call ───────────────────────
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        log.error("Cynthia: ANTHROPIC_API_KEY not set")
        _post_error("ANTHROPIC_API_KEY is not configured.")
        return None

    client   = anthropic.Anthropic(api_key=api_key)
    response = None
    for attempt, delay in enumerate((1, 2, 4, None)):
        try:
            with client.messages.stream(
                model     = _MODEL,
                max_tokens= 2048,
                thinking  = {"type": "adaptive", "budget_tokens": 1024},
                system    = (
                    "You are Cynthia, the Morning Intelligence Agent for SSMB — "
                    "a systematic futures trading system. "
                    "You produce concise, actionable pre-market briefings. "
                    "You are measured, data-driven, and never speculate beyond what the data supports."
                ),
                messages=[{"role": "user", "content": prompt}],
            ) as stream:
                response = stream.get_final_message()
            break
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as e:
            if delay is None:
                log.error(f"Cynthia: Claude API failed after retries — {e}")
                _post_error(str(e))
                return None
            log.warning(f"Cynthia: transient API error (attempt {attempt + 1}/3) — retrying in {delay}s")
            time.sleep(delay)
        except Exception as e:
            log.error(f"Cynthia: Claude API call failed — {e}")
            _post_error(str(e))
            return None

    # Extract text blocks only (skip thinking blocks)
    text_parts = [b.text for b in response.content if hasattr(b, "text")]
    raw        = "\n".join(text_parts).strip()

    # Strip accidental markdown fences
    if raw.startswith("```"):
        parts = raw.split("```")
        raw   = parts[1].lstrip("json").strip() if len(parts) > 1 else raw

    try:
        briefing = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error(f"Cynthia: JSON parse error — {e}")
        _post_error(f"Claude response was not valid JSON: {e}")
        return None

    log.info(f"Cynthia: bias={briefing.get('bias')} size={briefing.get('size_recommendation')} confidence={briefing.get('confidence')}")

    # ── Build and post Discord embed ──────────
    if not DISCORD_BRIEFING_URL:
        log.warning("Cynthia: DISCORD_BRIEFING_URL not set — skipping post")
        return briefing

    embed = format_briefing_embed(
        briefing      = briefing,
        quotes        = quotes,
        vix           = vix,
        events        = events,
        today         = today,
        nieves_events = nieves_events,
    )

    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=10)
        resp.raise_for_status()
        log.info("Cynthia: briefing posted to Discord")
    except requests.RequestException as e:
        log.error(f"Cynthia: Discord post failed — {e}")

    # Persist for Andres to consume at 9:15am
    try:
        insert_cynthia_briefing(
            briefing_date       = now.strftime("%Y-%m-%d"),
            created_at          = datetime.now(tz=timezone.utc).isoformat(),
            bias                = briefing.get("bias"),
            confidence          = briefing.get("confidence"),
            size_recommendation = briefing.get("size_recommendation"),
            regime              = briefing.get("regime"),
            vix_level           = vix.get("level"),
            payload             = briefing,
        )
    except Exception as e:
        log.error(f"Cynthia: failed to persist briefing to SQLite — {e}")

    return briefing


def _post_error(message: str):
    """Post a plain error notice to the briefing channel."""
    if not DISCORD_BRIEFING_URL:
        return
    embed = {
        "embeds": [{
            "title":       "⚠️ Morning Briefing Unavailable",
            "description": f"Cynthia encountered an error and could not generate today's briefing.\n\n`{message}`",
            "color":       0xFF4444,
            "footer":      {"text": "SSMB • Cynthia"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
    except Exception:
        pass

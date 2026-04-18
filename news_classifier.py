"""
Mila — News Classifier
Claude API wrapper for severity classification of filtered news articles.
Falls back to keyword-based classification when Claude is unavailable.
"""

import json
import logging
import os

import anthropic

log = logging.getLogger(__name__)

_MODEL      = "claude-haiku-4-5-20251001"
_MAX_TOKENS = 512

VALID_SEVERITIES = {"critical", "high", "medium", "low", "noise"}
VALID_ACTIONS    = {"suppress_all", "suppress_affected", "tighten_stops", "monitor", "ignore"}

_CRITICAL_KEYWORDS = frozenset({"emergency", "crash", "collapse", "bank run", "circuit breaker", "trading halt"})
_HIGH_KEYWORDS     = frozenset({
    "fomc", "fed rate", "federal reserve", "nfp", "non-farm", "nonfarm",
    "cpi", "core cpi", "pce", "core pce", "opec surprise",
})


def classify_article(
    headline:            str,
    summary:             str,
    matched_instruments: list[str],
    regime:              str,
    open_positions:      dict,
) -> dict | None:
    """
    Classify a relevant news article by severity.
    Returns classification dict, or None on unrecoverable error.
    Falls back to keyword classification when ANTHROPIC_API_KEY is absent.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return _keyword_fallback(headline, matched_instruments)

    instruments_str = ", ".join(
        k for k in matched_instruments if not k.startswith("_")
    ) or "General market"

    prompt = f"""You are a real-time news classifier for a systematic futures trading system.

ACTIVE INSTRUMENTS: MNQ (Nasdaq micro), MYM (Dow micro), MES (S&P micro), MCL (Crude micro), MGC (Gold micro)
CURRENT REGIME: {regime or "unknown"}
OPEN POSITIONS: {json.dumps(open_positions) if open_positions else "none"}
MATCHED INSTRUMENTS: {instruments_str}

HEADLINE: {headline}
SUMMARY: {summary[:500] if summary else "(none)"}

Classify this news event. Respond ONLY with valid JSON, no preamble or markdown:
{{
    "severity": "critical|high|medium|low|noise",
    "affected_instruments": ["MNQ", "MES"],
    "direction_bias": "bullish|bearish|mixed|unclear",
    "confidence": 0.0,
    "recommended_action": "suppress_all|suppress_affected|tighten_stops|monitor|ignore",
    "suppress_duration_minutes": 0,
    "reasoning": "one sentence",
    "alert_headline": "concise rewritten headline"
}}

SEVERITY DEFINITIONS:
- critical: Market-wide shock. Fed emergency action, major geopolitical event, systemic risk. Use suppress_all.
- high: Significant event. Major earnings miss, OPEC surprise, unexpected data print >2σ. Use suppress_affected.
- medium: Notable but expected-range. Scheduled data slightly off consensus. Use tighten_stops.
- low: Mild relevance. Analyst upgrades, minor corporate news. Use monitor.
- noise: No trading relevance despite keyword match. Use ignore.

Be conservative — false positives (unnecessary suppression) are cheaper than false negatives."""

    try:
        client   = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model      = _MODEL,
            max_tokens = _MAX_TOKENS,
            messages   = [{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        if raw.startswith("```"):
            parts = raw.split("```")
            raw   = parts[1].lstrip("json").strip() if len(parts) > 1 else raw

        return _validate(json.loads(raw))

    except json.JSONDecodeError as e:
        log.error(f"Mila classifier: JSON parse error — {e}")
        return _keyword_fallback(headline, matched_instruments)
    except Exception as e:
        log.error(f"Mila classifier: Claude API error — {e}")
        return _keyword_fallback(headline, matched_instruments)


def _validate(result: dict) -> dict:
    result.setdefault("severity",                  "medium")
    result.setdefault("affected_instruments",      [])
    result.setdefault("direction_bias",            "unclear")
    result.setdefault("confidence",                0.5)
    result.setdefault("recommended_action",        "monitor")
    result.setdefault("suppress_duration_minutes", 0)
    result.setdefault("reasoning",                 "")
    result.setdefault("alert_headline",            "")

    if result["severity"] not in VALID_SEVERITIES:
        result["severity"] = "medium"
    if result["recommended_action"] not in VALID_ACTIONS:
        result["recommended_action"] = "monitor"
    result["suppress_duration_minutes"] = max(0, min(60, int(result.get("suppress_duration_minutes", 0))))
    result["confidence"]                = max(0.0, min(1.0, float(result.get("confidence", 0.5))))

    return result


def _keyword_fallback(headline: str, matched_instruments: list[str]) -> dict:
    """Conservative keyword-only classification when Claude is unavailable."""
    text        = headline.lower()
    instruments = [k for k in matched_instruments if not k.startswith("_")]

    if any(kw in text for kw in _CRITICAL_KEYWORDS):
        severity = "critical"
        action   = "suppress_all"
        duration = 30
    elif any(kw in text for kw in _HIGH_KEYWORDS):
        severity = "high"
        action   = "suppress_affected"
        duration = 15
    else:
        severity = "medium"
        action   = "tighten_stops"
        duration = 0

    return {
        "severity":                  severity,
        "affected_instruments":      instruments or ["MNQ", "MYM", "MES", "MCL", "MGC"],
        "direction_bias":            "unclear",
        "confidence":                0.5,
        "recommended_action":        action,
        "suppress_duration_minutes": duration,
        "reasoning":                 "Keyword-based fallback (Claude API unavailable)",
        "alert_headline":            headline,
    }

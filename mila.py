"""
Mila — News Intelligence Agent
Continuously polls financial news sources, filters for instrument relevance,
classifies severity via Claude, alerts Discord, and applies risk suppression.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests

from config import ET, DISCORD_BREAKING_NEWS_URL
from state import news_state, _open_orders, regime_state
from news_sources import poll_finnhub, poll_marketaux, FINNHUB_API_KEY, MARKETAUX_API_KEY, marketaux_quota_used
from news_filter import is_relevant, DeduplicationEngine
from news_classifier import classify_article
from db import insert_news_event, get_news_event_stats

log = logging.getLogger(__name__)

POLL_INTERVAL_FINNHUB = int(os.getenv("NEWS_POLL_INTERVAL_FINNHUB", 30))
_LOOP_SLEEP           = 5


def _marketaux_interval() -> int:
    """Return adaptive Marketaux poll interval based on market session."""
    from config import (ET, MARKETAUX_RTH_INTERVAL, MARKETAUX_PRE_INTERVAL,
                        MARKETAUX_POST_INTERVAL, MARKETAUX_OFF_INTERVAL)
    now     = datetime.now(tz=ET)
    minutes = now.hour * 60 + now.minute
    if 570 <= minutes < 930:    # 9:30am–3:30pm RTH
        return MARKETAUX_RTH_INTERVAL
    elif 360 <= minutes < 570:  # 6:00am–9:30am pre-market
        return MARKETAUX_PRE_INTERVAL
    elif 930 <= minutes < 1080: # 3:30pm–6:00pm post-market
        return MARKETAUX_POST_INTERVAL
    else:
        return MARKETAUX_OFF_INTERVAL


# ─────────────────────────────────────────────
# DISCORD ALERT
# ─────────────────────────────────────────────

_SEVERITY_COLORS = {
    "critical": 0xFF0000,
    "high":     0xFF8C00,
    "medium":   0xFFD700,
    "low":      0x4169E1,
}
_SEVERITY_EMOJI = {
    "critical": "🚨",
    "high":     "⚠️",
    "medium":   "📊",
    "low":      "ℹ️",
}


def _is_active_session() -> bool:
    now = datetime.now(tz=ET)
    if now.weekday() >= 5:
        return False
    return (now.hour == 9 and now.minute >= 15) or (10 <= now.hour < 16)


def _should_alert(severity: str, open_positions: dict) -> bool:
    if severity in ("critical", "high"):
        return True
    if severity == "medium":
        return _is_active_session()
    if severity == "low":
        return bool(open_positions) and _is_active_session()
    return False


def _send_discord_alert(classification: dict, source: str, url: str):
    if not DISCORD_BREAKING_NEWS_URL:
        return

    severity        = classification.get("severity", "medium")
    instruments     = classification.get("affected_instruments", [])
    instruments_str = " | ".join(instruments) if instruments else "—"
    emoji           = _SEVERITY_EMOJI.get(severity, "📰")
    title           = classification.get("alert_headline") or "Market News Alert"

    embed = {
        "embeds": [{
            "title": f"{emoji} {title}",
            "color": _SEVERITY_COLORS.get(severity, 0x888888),
            "fields": [
                {"name": "Severity",    "value": severity.upper(),                                                        "inline": True},
                {"name": "Bias",        "value": classification.get("direction_bias", "—").replace("_", " ").title(),    "inline": True},
                {"name": "Confidence",  "value": f"{classification.get('confidence', 0):.0%}",                           "inline": True},
                {"name": "Instruments", "value": instruments_str,                                                         "inline": True},
                {"name": "Action",      "value": classification.get("recommended_action", "—").replace("_", " ").title(), "inline": True},
                {"name": "Suppress",    "value": f"{classification.get('suppress_duration_minutes', 0)}m",               "inline": True},
                {"name": "Analysis",    "value": classification.get("reasoning", "—"),                                   "inline": False},
            ],
            "footer":    {"text": f"Mila  •  Source: {source}"},
            "url":       url or None,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        resp = requests.post(DISCORD_BREAKING_NEWS_URL, json=embed, timeout=5)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"Mila: Discord alert failed — {e}")


# ─────────────────────────────────────────────
# MAIN AGENT
# ─────────────────────────────────────────────

class MilaAgent:
    def __init__(self):
        self._thread:   threading.Thread | None = None
        self._stop_evt: threading.Event          = threading.Event()
        self._dedup                              = DeduplicationEngine(window_minutes=10)
        self._last_finnhub_ts:    float          = time.time() - 1800  # look back 30min on first poll
        self._last_marketaux_iso: str | None     = None
        self._last_finnhub_poll:    float        = 0.0
        self._last_marketaux_poll:  float        = 0.0

    def start(self):
        if not (os.getenv("FINNHUB_API_KEY") or os.getenv("MARKETAUX_API_KEY")):
            log.info(
                "Mila: no news API keys configured — agent dormant. "
                "Add FINNHUB_API_KEY or MARKETAUX_API_KEY to activate."
            )
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="Mila")
        self._thread.start()
        log.info("Mila: News Intelligence Agent started")

    def stop(self):
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self):
        while not self._stop_evt.is_set():
            now      = time.time()
            articles = []

            if now - self._last_finnhub_poll >= POLL_INTERVAL_FINNHUB:
                new = poll_finnhub(after_ts=self._last_finnhub_ts)
                log.info(f"Mila: Finnhub poll returned {len(new)} new articles")
                articles.extend(new)
                self._last_finnhub_ts   = now
                self._last_finnhub_poll = now

            if now - self._last_marketaux_poll >= _marketaux_interval():
                new = poll_marketaux(after_iso=self._last_marketaux_iso)
                if new is not None:
                    log.info(f"Mila: Marketaux poll returned {len(new)} new articles "
                             f"(quota used: {marketaux_quota_used()}/day)")
                    articles.extend(new)
                    if new:
                        self._last_marketaux_iso = new[0].get("published_at")
                self._last_marketaux_poll = now

            for article in articles:
                try:
                    self._process(article)
                except Exception as e:
                    log.error(f"Mila: unhandled error processing article — {e}")

            self._stop_evt.wait(timeout=_LOOP_SLEEP)

    def _process(self, article: dict):
        headline = article.get("headline", "")
        summary  = article.get("summary", "")
        pub_ts   = article.get("published_ts", time.time())

        if not headline:
            return

        matched = is_relevant(headline, summary)
        if not matched:
            log.debug(f"Mila: filtered (irrelevant) — {headline[:70]}")
            return

        if self._dedup.is_duplicate(headline, pub_ts):
            log.debug(f"Mila: filtered (duplicate) — {headline[:70]}")
            return

        regime    = regime_state.get("daily_bias") or "unknown"
        open_pos  = {sym: info.get("side") for sym, info in _open_orders.items()}

        classification = classify_article(
            headline            = headline,
            summary             = summary,
            matched_instruments = matched,
            regime              = regime,
            open_positions      = open_pos,
        )
        if not classification:
            return

        severity = classification.get("severity", "noise")
        if severity == "noise":
            return

        action   = classification.get("recommended_action", "ignore")
        alerting = _should_alert(severity, open_pos)

        try:
            insert_news_event(
                event_id                  = article["id"],
                source                    = article.get("source", "unknown"),
                headline                  = headline,
                summary                   = summary,
                url                       = article.get("url", ""),
                published_at              = article.get("published_at", ""),
                severity                  = severity,
                affected_instruments      = classification.get("affected_instruments", []),
                direction_bias            = classification.get("direction_bias"),
                confidence                = classification.get("confidence"),
                recommended_action        = action,
                suppress_duration_minutes = classification.get("suppress_duration_minutes", 0),
                reasoning                 = classification.get("reasoning"),
                alert_headline            = classification.get("alert_headline"),
                alert_sent                = alerting,
                regime_at_time            = regime,
                positions_at_time         = open_pos,
            )
        except Exception as e:
            log.warning(f"Mila: failed to persist news event — {e}")

        if action in ("suppress_all", "suppress_affected", "tighten_stops"):
            try:
                from risk import apply_news_suppression
                apply_news_suppression(classification)
                log.info(f"Mila: applied {action} — {headline[:70]}")
            except Exception as e:
                log.error(f"Mila: risk suppression failed — {e}")

        if alerting:
            _send_discord_alert(
                classification = classification,
                source         = article.get("source", "unknown"),
                url            = article.get("url", ""),
            )
            log.info(f"Mila: alerted [{severity}] — {headline[:70]}")
        else:
            log.info(f"Mila: classified [{severity}] (no alert) — {headline[:70]}")


mila_agent = MilaAgent()


def start():
    mila_agent.start()

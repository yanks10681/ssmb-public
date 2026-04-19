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

import anthropic

from config import ET, DISCORD_BREAKING_NEWS_URL, SOCIAL_POLL_INTERVAL_STOCKTWITS, SOCIAL_POLL_INTERVAL_TRENDING
from state import news_state, _open_orders, regime_state
from news_sources import poll_finnhub, poll_marketaux, FINNHUB_API_KEY, MARKETAUX_API_KEY, marketaux_quota_used
from news_filter import is_relevant, DeduplicationEngine
from news_classifier import classify_article
from db import insert_news_event, get_news_event_stats, insert_social_event, get_todays_notable_news
from social_sources import fetch_stocktwits_sentiment, fetch_stocktwits_trending, FUTURES_TO_SOCIAL

log = logging.getLogger(__name__)

POLL_INTERVAL_FINNHUB = int(os.getenv("NEWS_POLL_INTERVAL_FINNHUB", 30))
_LOOP_SLEEP           = 5
_SUMMARY_MIN_INTERVAL = 300   # minimum seconds between summary regenerations (5 min)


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


def _send_social_discord_alert(event: dict):
    if not DISCORD_BREAKING_NEWS_URL:
        return

    intensity   = event.get("intensity", "medium")
    sentiment   = event.get("sentiment", "mixed")
    ticker      = event.get("ticker", "—")
    instrument  = event.get("instrument", "—")
    headline    = event.get("headline", "Social Sentiment Alert")
    detail      = event.get("detail", "")
    url         = event.get("url", "")
    metrics     = event.get("raw_metrics", {})
    ratio       = event.get("sentiment_ratio")

    color = 0xFF8C00 if intensity == "high" else 0xFFD700
    emoji = "📣" if intensity == "high" else "📊"

    fields = [
        {"name": "Instrument", "value": instrument,                                    "inline": True},
        {"name": "Ticker",     "value": ticker,                                        "inline": True},
        {"name": "Intensity",  "value": intensity.upper(),                             "inline": True},
        {"name": "Sentiment",  "value": sentiment.title(),                             "inline": True},
    ]
    if ratio is not None:
        fields.append({"name": "Bull Ratio", "value": f"{ratio:.0%}", "inline": True})
    if metrics.get("velocity_mult"):
        fields.append({"name": "Velocity", "value": f"{metrics['velocity_mult']:.1f}×", "inline": True})
    if detail:
        fields.append({"name": "Detail", "value": detail[:200], "inline": False})

    embed = {
        "embeds": [{
            "title":     f"{emoji} {headline}",
            "color":     color,
            "fields":    fields,
            "footer":    {"text": "Mila  •  StockTwits"},
            "url":       url or None,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        resp = requests.post(DISCORD_BREAKING_NEWS_URL, json=embed, timeout=5)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"Mila: social Discord alert failed — {e}")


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
        self._last_finnhub_ts:       float      = time.time() - 1800  # look back 30min on first poll
        self._last_marketaux_iso:    str | None = None
        self._last_finnhub_poll:     float      = 0.0
        self._last_marketaux_poll:   float      = 0.0
        self._last_stocktwits_poll:  float      = 0.0
        self._last_trending_poll:    float      = 0.0
        self._last_summary_ts:       float      = 0.0
        self._notable_since_summary: int        = 0  # notable events since last summary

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

            # ── StockTwits sentiment ─────────────────────────────────────
            if now - self._last_stocktwits_poll >= SOCIAL_POLL_INTERVAL_STOCKTWITS:
                try:
                    instruments = list(FUTURES_TO_SOCIAL.keys())
                    events = fetch_stocktwits_sentiment(instruments)
                    for ev in events:
                        self._process_social(ev)
                    if events:
                        log.info(f"Mila: StockTwits — {len(events)} sentiment signal(s)")
                except Exception as e:
                    log.debug(f"Mila: StockTwits poll error — {e}")
                self._last_stocktwits_poll = now

            # ── StockTwits trending ──────────────────────────────────────
            if now - self._last_trending_poll >= SOCIAL_POLL_INTERVAL_TRENDING:
                try:
                    events = fetch_stocktwits_trending()
                    for ev in events:
                        self._process_social(ev)
                    if events:
                        log.info(f"Mila: StockTwits trending — {len(events)} matched instrument(s)")
                except Exception as e:
                    log.debug(f"Mila: StockTwits trending error — {e}")
                self._last_trending_poll = now

            # ── Session summary refresh ──────────────────────────────────
            if (self._notable_since_summary > 0
                    and now - self._last_summary_ts >= _SUMMARY_MIN_INTERVAL):
                try:
                    self._refresh_session_summary()
                except Exception as e:
                    log.debug(f"Mila: session summary error — {e}")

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

        if severity in ("medium", "high", "critical"):
            self._notable_since_summary += 1

    def _process_social(self, event: dict):
        """Persist, alert, and optionally suppress based on a social sentiment event."""
        try:
            insert_social_event(
                source           = event["source"],
                instrument       = event.get("instrument"),
                ticker           = event.get("ticker"),
                event_type       = event.get("event_type", "unknown"),
                sentiment        = event.get("sentiment", "mixed"),
                sentiment_ratio  = event.get("sentiment_ratio"),
                intensity        = event.get("intensity", "medium"),
                headline         = event.get("headline", ""),
                raw_metrics      = event.get("raw_metrics", {}),
                alerted          = event.get("intensity") == "high",
            )
        except Exception as e:
            log.warning(f"Mila: failed to persist social event — {e}")

        if event.get("intensity") == "high":
            _send_social_discord_alert(event)
            log.info(f"Mila: social alert [{event.get('intensity')}] — {event.get('headline', '')[:70]}")
        else:
            log.info(f"Mila: social signal [{event.get('intensity')}] — {event.get('headline', '')[:70]}")

    def _refresh_session_summary(self):
        """Generate a Claude Haiku narrative of today's key news and store in news_state."""
        from datetime import date as _date
        today = _date.today().isoformat()
        events = get_todays_notable_news(today)
        if not events:
            return

        bullets = "\n".join(
            f"- [{e['severity'].upper()}] {e['headline']} "
            f"(action: {e.get('recommended_action') or 'monitor'})"
            for e in events[:15]
        )
        prompt = (
            "You are summarizing today's key market news for a futures trading system. "
            "Write a concise 2-3 sentence narrative covering the most important themes. "
            "Focus on what matters for intraday futures trading. Be factual and brief.\n\n"
            f"Today's notable events:\n{bullets}"
        )

        client = anthropic.Anthropic()
        msg = client.messages.create(
            model      = "claude-haiku-4-5-20251001",
            max_tokens = 200,
            messages   = [{"role": "user", "content": prompt}],
        )
        summary = msg.content[0].text.strip()
        news_state["session_summary"]    = summary
        news_state["session_summary_ts"] = datetime.now(tz=timezone.utc).isoformat()
        self._notable_since_summary      = 0
        log.info("Mila: session summary updated")


mila_agent = MilaAgent()


def start():
    mila_agent.start()

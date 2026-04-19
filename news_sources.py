"""
Mila — News Sources
Poll Finnhub and Marketaux for financial news articles.
Returns [] when API keys are not configured (graceful degradation).
"""

import logging
import os
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger(__name__)

def _finnhub_key() -> str | None:
    return os.getenv("FINNHUB_API_KEY")

def _marketaux_key() -> str | None:
    return os.getenv("MARKETAUX_API_KEY")

# Module-level aliases used by mila.py to decide whether to start
FINNHUB_API_KEY   = os.getenv("FINNHUB_API_KEY")
MARKETAUX_API_KEY = os.getenv("MARKETAUX_API_KEY")

_FINNHUB_URL   = "https://finnhub.io/api/v1/news"
_MARKETAUX_URL = "https://api.marketaux.com/v1/news/all"

# ─────────────────────────────────────────────
# MARKETAUX QUOTA TRACKER
# Free tier: 100 req/day, 3 articles/req. Resets midnight UTC.
# ─────────────────────────────────────────────
_marketaux_req_date:  str = ""
_marketaux_req_count: int = 0


def marketaux_quota_used() -> int:
    """Return requests consumed today (resets at midnight UTC)."""
    _sync_quota_date()
    return _marketaux_req_count


def marketaux_quota_ok() -> bool:
    """Return True if daily budget remains."""
    from config import MARKETAUX_DAILY_LIMIT
    _sync_quota_date()
    return _marketaux_req_count < MARKETAUX_DAILY_LIMIT


def _sync_quota_date():
    """Reset counter if calendar date has rolled over (UTC)."""
    global _marketaux_req_date, _marketaux_req_count
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    if today != _marketaux_req_date:
        _marketaux_req_date  = today
        _marketaux_req_count = 0


def _marketaux_consume():
    global _marketaux_req_count
    _marketaux_req_count += 1


def poll_finnhub(after_ts: float) -> list[dict]:
    """
    Fetch general market news from Finnhub published after after_ts (unix timestamp).
    Returns [] when FINNHUB_API_KEY is not set.
    """
    if not _finnhub_key():
        return []

    try:
        resp = requests.get(
            _FINNHUB_URL,
            params={"category": "general", "token": _finnhub_key()},
            timeout=10,
        )
        resp.raise_for_status()
        articles = resp.json()
        if not isinstance(articles, list):
            return []

        result = []
        for a in articles:
            published_ts = a.get("datetime", 0)
            if published_ts <= after_ts:
                continue
            result.append({
                "id":           f"finnhub_{a.get('id', '')}",
                "source":       "finnhub",
                "headline":     a.get("headline", ""),
                "summary":      a.get("summary", ""),
                "url":          a.get("url", ""),
                "published_at": datetime.fromtimestamp(published_ts, tz=timezone.utc).isoformat(),
                "published_ts": float(published_ts),
            })
        return result

    except Exception as e:
        log.warning(f"Finnhub poll failed: {e}")
        return []


def poll_marketaux(after_iso: str | None) -> list[dict]:
    """
    Fetch entity-tagged news from Marketaux published after after_iso (ISO timestamp).
    Returns [] when MARKETAUX_API_KEY is not set or daily quota is exhausted.
    """
    if not _marketaux_key():
        return []

    if not marketaux_quota_ok():
        log.info("Mila: Marketaux daily quota exhausted — skipping poll")
        return []

    try:
        params: dict = {
            "api_token":       _marketaux_key(),
            "filter_entities": "true",
            "language":        "en",
            "limit":           3,  # free tier max per request
        }
        if after_iso:
            # Marketaux rejects microseconds — normalise to seconds precision
            try:
                dt = datetime.fromisoformat(after_iso.replace("Z", "+00:00"))
                params["published_after"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                params["published_after"] = after_iso

        resp = requests.get(_MARKETAUX_URL, params=params, timeout=10)
        resp.raise_for_status()
        _marketaux_consume()

        data     = resp.json()
        articles = data.get("data", [])

        result = []
        for a in articles:
            pub      = a.get("published_at", "")
            headline = a.get("title", "")
            summary  = a.get("description") or a.get("snippet", "")
            result.append({
                "id":           f"marketaux_{a.get('uuid', '')}",
                "source":       "marketaux",
                "headline":     headline,
                "summary":      summary,
                "url":          a.get("url", ""),
                "published_at": pub,
                "published_ts": _iso_to_ts(pub),
            })
        return result

    except Exception as e:
        log.warning(f"Marketaux poll failed: {e}")
        return []


def _iso_to_ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()

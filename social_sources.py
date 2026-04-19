"""
Mila — Social Sentiment Sources
StockTwits sentiment polling and Google Trends (Cynthia supplement).
Reddit excluded pending API registration.
Returns [] gracefully when unavailable or throttled.
"""

import logging
import os
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# TICKER MAPPING
# Futures instruments → social media tickers
# ─────────────────────────────────────────────

FUTURES_TO_SOCIAL: dict[str, list[str]] = {
    "MNQ1!": ["QQQ", "NQ"],
    "MES1!": ["SPY", "ES"],
    "MYM1!": ["DIA", "YM"],
    "MCL1!": ["USO", "CL"],
    "MGC1!": ["GLD", "GC"],
}

# Reverse map: social ticker → futures instrument
_SOCIAL_TO_FUTURES: dict[str, str] = {
    s: f for f, tickers in FUTURES_TO_SOCIAL.items() for s in tickers
}

# Primary social ticker per instrument (most active on StockTwits)
_PRIMARY_SOCIAL: dict[str, str] = {
    "MNQ1!": "QQQ",
    "MES1!": "SPY",
    "MYM1!": "DIA",
    "MCL1!": "USO",
    "MGC1!": "GLD",
}

_STOCKTWITS_BASE = "https://api.stocktwits.com/api/2"

# ─────────────────────────────────────────────
# STOCKTWITS — BASELINE TRACKING
# Rolling message velocity baseline per ticker (simple moving average)
# ─────────────────────────────────────────────

_velocity_baseline: dict[str, float] = {}  # ticker → avg messages/min


def _update_baseline(ticker: str, velocity: float):
    prev = _velocity_baseline.get(ticker)
    if prev is None:
        _velocity_baseline[ticker] = velocity
    else:
        # Exponential moving average (alpha=0.3)
        _velocity_baseline[ticker] = 0.3 * velocity + 0.7 * prev


def _get_baseline(ticker: str) -> float:
    return _velocity_baseline.get(ticker, 1.0)  # default 1 msg/min


# ─────────────────────────────────────────────
# STOCKTWITS — SENTIMENT
# ─────────────────────────────────────────────

def fetch_stocktwits_sentiment(instruments: list[str]) -> list[dict]:
    """
    Poll StockTwits for sentiment on each instrument's primary social ticker.
    Returns list of social_event dicts. Gracefully returns [] on error/throttle.
    """
    results = []
    for instrument in instruments:
        ticker = _PRIMARY_SOCIAL.get(instrument)
        if not ticker:
            continue
        try:
            event = _poll_symbol(ticker, instrument)
            if event:
                results.append(event)
        except Exception as e:
            log.debug(f"StockTwits {ticker} poll error: {e}")
    return results


def _poll_symbol(ticker: str, instrument: str) -> dict | None:
    headers = {}
    app_key = os.getenv("STOCKTWITS_APP_KEY")
    if app_key:
        headers["Authorization"] = f"OAuth {app_key}"

    resp = requests.get(
        f"{_STOCKTWITS_BASE}/streams/symbol/{ticker}.json",
        headers=headers,
        timeout=8,
    )

    if resp.status_code == 429:
        log.warning(f"StockTwits rate limit hit for {ticker} — backing off")
        return None
    resp.raise_for_status()

    data     = resp.json()
    messages = data.get("messages", [])
    if not messages:
        return None

    symbol_info    = data.get("symbol", {})
    watchlist_count = symbol_info.get("watchlist_count", 0)

    # Count sentiment in the last N messages (up to 30)
    sample   = messages[:30]
    bull     = sum(1 for m in sample if (m.get("entities") or {}).get("sentiment", {}).get("basic") == "Bullish")
    bear     = sum(1 for m in sample if (m.get("entities") or {}).get("sentiment", {}).get("basic") == "Bearish")
    total    = bull + bear
    ratio    = bull / total if total > 0 else 0.5

    # Velocity: messages per minute based on timestamps
    velocity = _calc_velocity(messages[:20])
    _update_baseline(ticker, velocity)
    baseline = _get_baseline(ticker)
    velocity_mult = velocity / baseline if baseline > 0 else 1.0

    # Top message body
    top_msg = messages[0].get("body", "") if messages else ""

    intensity, severity = _classify_stocktwits(ratio, velocity_mult)
    if severity == "low":
        return None  # don't surface low-intensity signals

    if bull > bear:
        sentiment = "bullish"
    elif bear > bull:
        sentiment = "bearish"
    else:
        sentiment = "neutral"

    headline = (
        f"{ticker} sentiment {sentiment} — {ratio:.0%} bull ratio, "
        f"{velocity_mult:.1f}× avg activity"
    )

    return {
        "source":           "stocktwits",
        "instrument":       instrument,
        "ticker":           ticker,
        "event_type":       "sentiment_spike",
        "sentiment":        sentiment,
        "sentiment_ratio":  round(ratio, 3),
        "intensity":        intensity,
        "severity":         severity,
        "headline":         headline,
        "detail":           f"Top message: {top_msg[:120]}" if top_msg else "",
        "url":              f"https://stocktwits.com/symbol/{ticker}",
        "timestamp":        datetime.now(tz=timezone.utc).isoformat(),
        "raw_metrics": {
            "bull_count":       bull,
            "bear_count":       bear,
            "total_in_sample":  len(sample),
            "message_velocity": round(velocity, 2),
            "velocity_mult":    round(velocity_mult, 2),
            "watchlist_count":  watchlist_count,
        },
    }


def _calc_velocity(messages: list[dict]) -> float:
    """Messages per minute based on timestamp spread of recent messages."""
    if len(messages) < 2:
        return 0.0
    try:
        newest = datetime.fromisoformat(messages[0]["created_at"].replace("Z", "+00:00"))
        oldest = datetime.fromisoformat(messages[-1]["created_at"].replace("Z", "+00:00"))
        minutes = (newest - oldest).total_seconds() / 60
        return len(messages) / minutes if minutes > 0 else float(len(messages))
    except Exception:
        return 0.0


def _classify_stocktwits(ratio: float, velocity_mult: float) -> tuple[str, str]:
    """Returns (intensity, severity)."""
    extreme = ratio > 0.80 or ratio < 0.20
    skewed  = ratio > 0.70 or ratio < 0.30

    if extreme and velocity_mult >= 2.0:
        return "high", "high"
    elif skewed and velocity_mult >= 1.5:
        return "medium", "medium"
    elif extreme:
        return "medium", "medium"
    else:
        return "low", "low"


# ─────────────────────────────────────────────
# STOCKTWITS — TRENDING
# ─────────────────────────────────────────────

def fetch_stocktwits_trending() -> list[dict]:
    """
    Fetch trending tickers on StockTwits.
    Returns list of social_event dicts for any trending ticker that maps to our instruments.
    """
    try:
        headers = {}
        app_key = os.getenv("STOCKTWITS_APP_KEY")
        if app_key:
            headers["Authorization"] = f"OAuth {app_key}"

        resp = requests.get(
            f"{_STOCKTWITS_BASE}/trending/symbols.json",
            headers=headers,
            timeout=8,
        )
        if resp.status_code == 429:
            log.warning("StockTwits trending rate limit hit")
            return []
        resp.raise_for_status()

        symbols  = resp.json().get("symbols", [])
        results  = []
        for sym in symbols:
            ticker = sym.get("symbol", "")
            if ticker not in _SOCIAL_TO_FUTURES:
                continue
            instrument = _SOCIAL_TO_FUTURES[ticker]
            results.append({
                "source":          "stocktwits",
                "instrument":      instrument,
                "ticker":          ticker,
                "event_type":      "trending",
                "sentiment":       "mixed",
                "sentiment_ratio": None,
                "intensity":       "medium",
                "severity":        "medium",
                "headline":        f"{ticker} is trending on StockTwits",
                "detail":          f"Watchlist count: {sym.get('watchlist_count', '—')}",
                "url":             f"https://stocktwits.com/symbol/{ticker}",
                "timestamp":       datetime.now(tz=timezone.utc).isoformat(),
                "raw_metrics":     {"watchlist_count": sym.get("watchlist_count")},
            })
        return results

    except Exception as e:
        log.debug(f"StockTwits trending poll error: {e}")
        return []


# ─────────────────────────────────────────────
# GOOGLE TRENDS — CYNTHIA SUPPLEMENT
# Heavy cache — poll max once per hour
# ─────────────────────────────────────────────

_trends_cache:      dict | None = None
_trends_cache_ts:   float       = 0.0
_TRENDS_CACHE_TTL = 3600  # 1 hour

_TREND_TERMS = ["NQ futures", "S&P futures", "crude oil futures", "gold futures", "QQQ", "SPY"]


def fetch_google_trends() -> dict:
    """
    Fetch relative search interest for key trading terms (last 24h).
    Returns a dict of term → interest score (0–100) and trending flag.
    Heavily cached — safe to call frequently.
    """
    global _trends_cache, _trends_cache_ts

    if _trends_cache and (time.time() - _trends_cache_ts) < _TRENDS_CACHE_TTL:
        return _trends_cache

    try:
        from pytrends.request import TrendReq
        pt = TrendReq(hl="en-US", tz=300, timeout=(5, 15))
        pt.build_payload(_TREND_TERMS, timeframe="now 1-d", geo="US")
        df = pt.interest_over_time()

        if df.empty:
            return {}

        result = {}
        for term in _TREND_TERMS:
            if term not in df.columns:
                continue
            series   = df[term].dropna()
            current  = int(series.iloc[-1]) if len(series) > 0 else 0
            avg_day  = float(series.mean()) if len(series) > 0 else 0
            trending = current > (avg_day * 1.5) and current > 20
            result[term] = {
                "current":  current,
                "avg_24h":  round(avg_day, 1),
                "trending": trending,
            }

        _trends_cache    = result
        _trends_cache_ts = time.time()
        log.info(f"Google Trends updated: {len(result)} terms")
        return result

    except Exception as e:
        log.debug(f"Google Trends fetch failed: {e}")
        _trends_cache_ts = time.time()  # back off — don't retry until next TTL window
        return _trends_cache or {}

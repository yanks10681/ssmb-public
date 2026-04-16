"""
Utility helpers for Cynthia (morning agent) data assembly.
"""

import logging
import requests

log = logging.getLogger(__name__)

# CBOE VIX data endpoint
_CBOE_VIX_URL = "https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/_VIX.json"


def get_vix() -> dict:
    """
    Fetch current VIX level and delta vs prior day from CBOE.
    Returns: {level: float, prior_close: float, delta: float, delta_pct: float}
    All values None on failure.
    """
    try:
        resp = requests.get(_CBOE_VIX_URL, timeout=10)
        resp.raise_for_status()
        data = resp.json().get("data", [])

        if len(data) < 2:
            log.warning("VIX response has insufficient data points")
            return {"level": None, "prior_close": None, "delta": None, "delta_pct": None}

        # Data is a list of [timestamp, open, high, low, close] entries
        latest      = data[-1]
        prior       = data[-2]
        level       = latest[4]   # close
        prior_close = prior[4]
        delta       = round(level - prior_close, 2)
        delta_pct   = round((delta / prior_close) * 100, 2) if prior_close else None

        log.info(f"VIX: {level} ({delta:+.2f})")
        return {
            "level":       level,
            "prior_close": prior_close,
            "delta":       delta,
            "delta_pct":   delta_pct,
        }

    except Exception as e:
        log.warning(f"VIX fetch failed: {e}")
        return {"level": None, "prior_close": None, "delta": None, "delta_pct": None}

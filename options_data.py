import os
import logging
from datetime import date, datetime, timedelta

import numpy as np
import requests

log = logging.getLogger(__name__)

TRADIER_API_TOKEN = os.environ.get("TRADIER_API_TOKEN")
TRADIER_BASE_URL  = os.environ.get("TRADIER_BASE_URL", "https://api.tradier.com")

if not TRADIER_API_TOKEN:
    raise RuntimeError("TRADIER_API_TOKEN environment variable is not set")

SUPPORTED_TICKERS    = ["SPY", "QQQ", "DIA"]
MAX_SPREAD_PCT       = 0.15
IV_RANK_WINDOW       = 252

_HEADERS = {
    "Authorization": f"Bearer {TRADIER_API_TOKEN}",
    "Accept":        "application/json",
}


# ─────────────────────────────────────────────
# PUBLIC API
# ─────────────────────────────────────────────

def get_snapshot(ticker: str, option_type: str, dte_min: int, dte_max: int) -> dict | None:
    """Orchestrates spot, IV rank, and enriched chain into a single snapshot dict."""
    ticker = ticker.upper()
    if ticker not in SUPPORTED_TICKERS:
        raise ValueError(f"Unsupported ticker: {ticker}. Must be one of {SUPPORTED_TICKERS}")

    spot = get_spot(ticker)
    if spot is None:
        log.warning(f"get_snapshot: could not fetch spot for {ticker}")
        return None

    iv_data = get_iv_rank(ticker)  # None is acceptable — agent handles gracefully

    chain = get_enriched_chain(ticker, option_type, dte_min, dte_max)

    snapshot = {
        "ticker":        ticker,
        "spot":          spot,
        "iv_rank":       iv_data["iv_rank"]       if iv_data else None,
        "iv_percentile": iv_data["iv_percentile"] if iv_data else None,
        "hv_current":    iv_data["hv_current"]    if iv_data else None,
        "hv_mean":       iv_data["hv_mean"]       if iv_data else None,
        "chain":         chain,
    }

    log.info(
        f"Snapshot fetched: {ticker} spot={spot} iv_rank={snapshot['iv_rank']} "
        f"contracts={len(chain)}"
    )
    return snapshot


# ─────────────────────────────────────────────
# EXPIRATIONS
# ─────────────────────────────────────────────

def get_expirations(ticker: str, dte_min: int, dte_max: int) -> list[str]:
    """Return expiration date strings within the DTE window, sorted ascending."""
    try:
        resp = requests.get(
            f"{TRADIER_BASE_URL}/v1/markets/options/expirations",
            headers=_HEADERS,
            params={"symbol": ticker, "includeAllRoots": "true", "strikes": "false"},
            timeout=10,
        )
        resp.raise_for_status()
        dates = resp.json().get("expirations", {}).get("date", [])
    except requests.RequestException as e:
        log.warning(f"get_expirations failed for {ticker}: {e}")
        return []

    today = date.today()
    result = []
    for d in dates:
        try:
            exp = date.fromisoformat(d)
            dte = (exp - today).days
            if dte_min <= dte <= dte_max:
                result.append(d)
        except ValueError:
            pass

    if not result:
        log.warning(f"No expirations found for {ticker} in DTE {dte_min}–{dte_max}")
    else:
        log.info(f"Expirations for {ticker} in DTE {dte_min}–{dte_max}: {result}")

    return sorted(result)


# ─────────────────────────────────────────────
# CHAIN
# ─────────────────────────────────────────────

def get_chain(ticker: str, option_type: str, dte_min: int, dte_max: int) -> list[dict]:
    """Fetch raw options chain across all qualifying expirations."""
    expirations = get_expirations(ticker, dte_min, dte_max)
    if not expirations:
        return []

    today      = date.today()
    opt_type   = option_type.lower()
    contracts  = []

    for expiry in expirations:
        try:
            resp = requests.get(
                f"{TRADIER_BASE_URL}/v1/markets/options/chains",
                headers=_HEADERS,
                params={"symbol": ticker, "expiration": expiry, "greeks": "true"},
                timeout=10,
            )
            resp.raise_for_status()
            options = resp.json().get("options", {}).get("option", [])
            if not options:
                continue

            exp_date = date.fromisoformat(expiry)
            dte      = (exp_date - today).days

            for opt in options:
                if opt.get("option_type", "").lower() != opt_type:
                    continue

                greeks = opt.get("greeks")
                if not greeks:
                    log.warning(
                        f"Missing greeks on {ticker} {expiry} strike={opt.get('strike')} — skipping"
                    )
                    continue

                bid = opt.get("bid") or 0.0
                ask = opt.get("ask") or 0.0
                mid = (bid + ask) / 2
                spread_pct = ((ask - bid) / mid) if mid > 0 else None

                contracts.append({
                    "strike":        float(opt.get("strike", 0)),
                    "expiry":        expiry,
                    "dte":           dte,
                    "bid":           float(bid),
                    "ask":           float(ask),
                    "mid":           round(mid, 4),
                    "spread_pct":    round(spread_pct, 4) if spread_pct is not None else None,
                    "volume":        int(opt.get("volume") or 0),
                    "open_interest": int(opt.get("open_interest") or 0),
                    "iv":            float(opt.get("implied_volatility") or 0),
                    "delta":         greeks.get("delta"),
                    "gamma":         greeks.get("gamma"),
                    "theta":         greeks.get("theta"),
                    "vega":          greeks.get("vega"),
                })

        except requests.RequestException as e:
            log.warning(f"Chain fetch failed for {ticker} {expiry}: {e}")

    return contracts


def get_enriched_chain(ticker: str, option_type: str, dte_min: int, dte_max: int) -> list[dict]:
    """Fetch chain and apply liquidity filters."""
    contracts = get_chain(ticker, option_type, dte_min, dte_max)

    filtered = [
        c for c in contracts
        if c["open_interest"] and c["open_interest"] > 0
        and c["volume"] and c["volume"] > 0
        and c["bid"] and c["bid"] > 0
        and c["iv"] and c["iv"] > 0
        and c["spread_pct"] is not None and c["spread_pct"] <= MAX_SPREAD_PCT
    ]

    if not filtered:
        log.warning(f"No contracts survived liquidity filter for {ticker} {option_type}")

    return filtered


# ─────────────────────────────────────────────
# SPOT
# ─────────────────────────────────────────────

def get_spot(ticker: str) -> float | None:
    """Fetch current spot price from Tradier quotes endpoint."""
    try:
        resp = requests.get(
            f"{TRADIER_BASE_URL}/v1/markets/quotes",
            headers=_HEADERS,
            params={"symbols": ticker, "greeks": "false"},
            timeout=10,
        )
        resp.raise_for_status()
        quote = resp.json().get("quotes", {}).get("quote", {})
        last  = quote.get("last")
        return float(last) if last is not None else None
    except requests.RequestException as e:
        log.warning(f"get_spot failed for {ticker}: {e}")
        return None


# ─────────────────────────────────────────────
# IV RANK (via rolling HV)
# ─────────────────────────────────────────────

def get_iv_rank(ticker: str, window_days: int = IV_RANK_WINDOW) -> dict | None:
    """Compute IV rank and percentile using rolling 30-day HV as IV proxy."""
    try:
        end   = date.today()
        start = end - timedelta(days=window_days + 60)  # buffer for weekends/holidays

        resp = requests.get(
            f"{TRADIER_BASE_URL}/v1/markets/history",
            headers=_HEADERS,
            params={
                "symbol":   ticker,
                "interval": "daily",
                "start":    start.isoformat(),
                "end":      end.isoformat(),
            },
            timeout=15,
        )
        resp.raise_for_status()
        history = resp.json().get("history", {}).get("day", [])
        if not history or len(history) < 32:
            log.warning(f"get_iv_rank: insufficient history for {ticker}")
            return None

        closes      = np.array([float(d["close"]) for d in history])
        log_returns = np.diff(np.log(closes))

        # 30-day rolling HV (annualised)
        hv_series = [
            np.std(log_returns[i - 30:i]) * np.sqrt(252)
            for i in range(30, len(log_returns) + 1)
        ]
        hv_series = np.array(hv_series)

        # Use last window_days values for rank calculation
        window = hv_series[-window_days:] if len(hv_series) >= window_days else hv_series

        hv_current  = float(hv_series[-1])
        hv_52w_high = float(window.max())
        hv_52w_low  = float(window.min())
        hv_mean     = float(window.mean())

        denom      = hv_52w_high - hv_52w_low
        iv_rank    = ((hv_current - hv_52w_low) / denom * 100) if denom > 0 else 50.0
        iv_pct     = float(np.sum(window <= hv_current) / len(window) * 100)

        return {
            "iv_rank":       round(iv_rank, 1),
            "iv_percentile": round(iv_pct, 1),
            "hv_current":    round(hv_current, 4),
            "hv_mean":       round(hv_mean, 4),
            "hv_52w_high":   round(hv_52w_high, 4),
            "hv_52w_low":    round(hv_52w_low, 4),
        }

    except Exception as e:
        log.warning(f"get_iv_rank failed for {ticker}: {e}")
        return None

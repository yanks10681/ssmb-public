import logging
import os

import requests

log = logging.getLogger(__name__)

_TOKEN   = lambda: os.environ.get("TRADIER_API_TOKEN", "")
_ACCOUNT = lambda: os.environ.get("TRADIER_ACCOUNT_ID", "")
_TIMEOUT = 10

def _BASE():
    # TRADIER_TRADING_URL lets you point execution at sandbox while
    # options_data.py keeps hitting the live API for real chain data.
    # Falls back to TRADIER_BASE_URL so existing deploys need no change.
    return os.environ.get(
        "TRADIER_TRADING_URL",
        os.environ.get("TRADIER_BASE_URL", "https://api.tradier.com"),
    )


def _MARKET_BASE():
    # Always use live market data URL for quotes — sandbox doesn't serve real chain data.
    return os.environ.get("TRADIER_BASE_URL", "https://api.tradier.com")


def _headers():
    return {"Authorization": f"Bearer {_TOKEN()}", "Accept": "application/json"}


def _order_headers():
    return {**_headers(), "Content-Type": "application/x-www-form-urlencoded"}


# ─────────────────────────────────────────────
# ORDERS
# ─────────────────────────────────────────────

def place_option_order(
    option_symbol: str,
    side: str,
    qty: int,
    order_type: str = "limit",
    limit_price: float | None = None,
    duration: str = "day",
) -> dict:
    """Place an option order. Returns Tradier order dict (contains 'id'). Raises on failure."""
    if not _TOKEN() or not _ACCOUNT():
        raise RuntimeError("TRADIER_API_TOKEN / TRADIER_ACCOUNT_ID not configured")

    data = {
        "class":         "option",
        "option_symbol": option_symbol,
        "side":          side,
        "quantity":      qty,
        "type":          order_type,
        "duration":      duration,
    }
    if limit_price is not None:
        data["price"] = f"{limit_price:.2f}"

    resp = requests.post(
        f"{_BASE()}/v1/accounts/{_ACCOUNT()}/orders",
        headers=_order_headers(),
        data=data,
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    result = resp.json()
    order  = result.get("order", {})
    if not order.get("id"):
        raise RuntimeError(f"Tradier order placement failed: {result}")
    log.info(f"Tradier: placed {side} {option_symbol} x{qty} type={order_type} → order_id={order['id']}")
    return order


def get_order_status(order_id: int) -> dict:
    """Return the Tradier order dict for a given order ID."""
    resp = requests.get(
        f"{_BASE()}/v1/accounts/{_ACCOUNT()}/orders/{order_id}",
        headers=_headers(),
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json().get("order", {})


def cancel_order(order_id: int) -> bool:
    """Cancel an open order. Returns True on success."""
    try:
        resp = requests.delete(
            f"{_BASE()}/v1/accounts/{_ACCOUNT()}/orders/{order_id}",
            headers=_headers(),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        log.info(f"Tradier: cancelled order {order_id}")
        return True
    except Exception as e:
        log.error(f"Tradier: cancel_order {order_id} failed: {e}")
        return False


# ─────────────────────────────────────────────
# POSITIONS
# ─────────────────────────────────────────────

def get_positions() -> list[dict]:
    """Return list of open option positions from the account."""
    resp = requests.get(
        f"{_BASE()}/v1/accounts/{_ACCOUNT()}/positions",
        headers=_headers(),
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    raw = resp.json().get("positions", {})
    if not raw or raw == "null":
        return []
    pos = raw.get("position", [])
    return [pos] if isinstance(pos, dict) else pos


def get_option_quote(option_symbol: str) -> dict | None:
    """Return bid/ask + Greeks for a specific option symbol, or None on failure."""
    try:
        resp = requests.get(
            f"{_MARKET_BASE()}/v1/markets/quotes",
            headers={**_headers(), "Accept": "application/json"},
            params={"symbols": option_symbol, "greeks": "true"},
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        q = (resp.json().get("quotes") or {}).get("quote")
        if not q:
            return None
        g = q.get("greeks") or {}
        return {
            "bid":   float(q.get("bid")   or 0),
            "ask":   float(q.get("ask")   or 0),
            "last":  float(q.get("last")  or 0),
            "iv":    float(g.get("mid_iv") or q.get("iv") or 0),
            "delta": float(g.get("delta") or 0),
            "theta": float(g.get("theta") or 0),
        }
    except Exception as e:
        log.error(f"Tradier: get_option_quote({option_symbol}) failed: {e}")
        return None


# ─────────────────────────────────────────────
# SYMBOL HELPERS
# ─────────────────────────────────────────────

def build_occ_symbol(ticker: str, expiry: str, option_type: str, strike: float) -> str:
    """
    Build an OCC option symbol.
    e.g. SPY, 2025-05-16, CALL, 580.0 → SPY250516C00580000
    """
    parts      = expiry.split("-")
    yy, mm, dd = parts[0][2:], parts[1], parts[2]
    cp         = "C" if option_type.upper() == "CALL" else "P"
    strike_int = int(round(strike * 1000))
    return f"{ticker}{yy}{mm}{dd}{cp}{strike_int:08d}"

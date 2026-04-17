"""
Persistent state for risk_state and _open_orders.

Backend priority:
  1. Redis  — if REDIS_URL env var is set (recommended for Render)
  2. JSON file — ssmb_state.json, for local dev only
                 (Render's filesystem is ephemeral — file won't survive restarts)

Call save_state() after every mutation to either dict.
Call load_persisted_state() + reconcile_open_orders() once at startup.
"""

import json
import logging
import os
from datetime import date

from state import risk_state, _open_orders, strategy_enabled

log = logging.getLogger(__name__)

_STATE_KEY  = "ssmb:state"
_STATE_FILE = "ssmb_state.json"
_redis_client = None


def _get_redis():
    global _redis_client
    if _redis_client is None:
        url = os.getenv("REDIS_URL")
        if url:
            import redis
            _redis_client = redis.from_url(url, decode_responses=True)
    return _redis_client


# ─────────────────────────────────────────────
# SAVE
# ─────────────────────────────────────────────

def save_state():
    """Serialize and persist risk_state and _open_orders."""
    payload = {
        "risk_state": {
            "daily_loss":         risk_state["daily_loss"],
            "consecutive_losses": risk_state["consecutive_losses"],
            "trading_paused":     risk_state["trading_paused"],
            "pause_reason":       risk_state["pause_reason"],
            "last_reset":         risk_state["last_reset"].isoformat() if risk_state["last_reset"] else None,
            "daily_loss_limit":   risk_state.get("daily_loss_limit", 200),
        },
        "open_orders":      _open_orders,
        "strategy_enabled": dict(strategy_enabled),
    }
    data = json.dumps(payload)

    r = _get_redis()
    if r:
        try:
            r.set(_STATE_KEY, data, ex=86400)  # expire after 24h
            log.debug("State saved to Redis")
            return
        except Exception as e:
            log.warning(f"Redis save failed: {e} — falling back to file")

    try:
        with open(_STATE_FILE, "w") as f:
            f.write(data)
        log.debug("State saved to file")
    except Exception as e:
        log.error(f"File save failed: {e}")


# ─────────────────────────────────────────────
# LOAD
# ─────────────────────────────────────────────

def load_persisted_state():
    """
    Load persisted state into risk_state and _open_orders.
    Safe to call at startup — missing or corrupt data is silently ignored.
    """
    raw = _read_raw()
    if not raw:
        log.info("No persisted state found — starting fresh")
        return

    try:
        payload = json.loads(raw)
    except Exception as e:
        log.error(f"Persisted state is corrupt, ignoring: {e}")
        return

    # Restore risk_state
    saved_risk = payload.get("risk_state", {})
    if saved_risk:
        risk_state["daily_loss"]         = float(saved_risk.get("daily_loss", 0.0))
        risk_state["consecutive_losses"] = int(saved_risk.get("consecutive_losses", 0))
        risk_state["trading_paused"]     = bool(saved_risk.get("trading_paused", False))
        risk_state["pause_reason"]       = saved_risk.get("pause_reason", "")
        lr = saved_risk.get("last_reset")
        risk_state["last_reset"]         = date.fromisoformat(lr) if lr else None
        if "daily_loss_limit" in saved_risk:
            risk_state["daily_loss_limit"] = float(saved_risk["daily_loss_limit"])
        log.info(
            f"Restored risk_state: daily_loss=${risk_state['daily_loss']:.2f} "
            f"consecutive={risk_state['consecutive_losses']} "
            f"paused={risk_state['trading_paused']} "
            f"last_reset={risk_state['last_reset']}"
        )

    # Restore _open_orders
    saved_orders = payload.get("open_orders", {})
    if saved_orders:
        _open_orders.update(saved_orders)
        log.info(f"Restored {len(saved_orders)} open order(s): {list(saved_orders.keys())}")

    # Restore strategy_enabled (only known keys, preserving defaults for new ones)
    saved_strategies = payload.get("strategy_enabled", {})
    for name, val in saved_strategies.items():
        if name in strategy_enabled:
            strategy_enabled[name] = bool(val)
    if saved_strategies:
        log.info(f"Restored strategy_enabled: {dict(strategy_enabled)}")


def _read_raw() -> str | None:
    r = _get_redis()
    if r:
        try:
            val = r.get(_STATE_KEY)
            if val:
                return val
        except Exception as e:
            log.warning(f"Redis load failed: {e}")

    try:
        with open(_STATE_FILE) as f:
            return f.read()
    except FileNotFoundError:
        return None
    except Exception as e:
        log.error(f"File load failed: {e}")
        return None


# ─────────────────────────────────────────────
# RECONCILE
# ─────────────────────────────────────────────

def reconcile_open_orders():
    """
    Remove any _open_orders entries that no longer have a live position on Tradovate.
    Called once at startup after load_persisted_state().
    If Tradovate is unreachable, logs a warning and leaves _open_orders unchanged.
    """
    if not _open_orders:
        return

    if os.getenv("SKIP_WS", "false").lower() == "true":
        log.warning("SKIP_WS=true — skipping Tradovate reconciliation (test mode)")
        return

    try:
        from tradovate import get_positions, get_active_contract_name, get_contract_id
        positions = get_positions()
    except Exception as e:
        log.warning(f"Reconciliation skipped — could not fetch Tradovate positions: {e}")
        return

    # Build set of contractIds with an open position (netPos != 0)
    live_contract_ids = {p["contractId"] for p in positions if p.get("netPos", 0) != 0}

    if not live_contract_ids:
        # No live positions — clear everything
        stale = list(_open_orders.keys())
        _open_orders.clear()
        if stale:
            log.warning(f"Reconciliation: no live positions on Tradovate — cleared stale entries: {stale}")
        return

    stale = []
    for ticker in list(_open_orders.keys()):
        try:
            contract_name = get_active_contract_name(ticker)
            contract_id   = get_contract_id(contract_name)
            if contract_id not in live_contract_ids:
                _open_orders.pop(ticker, None)
                stale.append(ticker)
        except Exception as e:
            log.warning(f"Reconciliation: could not verify {ticker}: {e} — keeping entry")

    if stale:
        log.warning(f"Reconciliation: removed stale entries (position closed while down): {stale}")
        save_state()
    else:
        log.info(f"Reconciliation: all restored positions confirmed live: {list(_open_orders.keys())}")

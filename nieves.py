"""
Nieves — Circuit Breaker & Risk Enforcement Agent.

Single shutdown authority for the session. Three triggers:
  1. Daily loss limit hit (realized Tradovate + unrealized Tradier)
  2. 3 consecutive losses
  3. Hard close at 3:30pm ET

Entry points:
  activate()          — called at 9:25am ET from scheduler; starts P&L monitor thread
  trigger_shutdown()  — called by risk.py (loss/CB triggers) and scheduler (3:30pm hard close)

When triggered: lock session → close Tradovate + Tradier in parallel → Discord alert → nieves_events log.
"""

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

import andres_config as cfg
import re

from config import ET, DISCORD_BRIEFING_URL
from state import risk_state, session_config, _adrienne_positions

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# MODULE STATE
# ─────────────────────────────────────────────
_shutdown_fired         = False   # dedup guard — only one shutdown fires per session
_session_locked         = False   # blocks new signals after shutdown
_state_lock             = threading.Lock()
_tradier_unrealized_pnl = 0.0    # updated every 30s by monitor loop
_regime_tightened       = False   # True after an intraday regime flip tighten
_tightened_limit        = None    # effective loss limit after tighten (dollars)

TRADIER_API_TOKEN  = os.getenv("TRADIER_API_TOKEN", "")
TRADIER_BASE_URL   = os.getenv("TRADIER_BASE_URL", "https://api.tradier.com")
TRADIER_ACCOUNT_ID = os.getenv("TRADIER_ACCOUNT_ID", "")
_TRADIER_POLL_INTERVAL = 30  # seconds


def is_locked() -> bool:
    return _session_locked


# ─────────────────────────────────────────────
# ACTIVATION
# ─────────────────────────────────────────────

def activate():
    """Start Nieves for the session. Call at 9:25am ET after Andres has written session config."""
    global _shutdown_fired, _session_locked

    with _state_lock:
        _shutdown_fired = False
        _session_locked = False

    log.info("Nieves activated — P&L monitor starting")

    t = threading.Thread(target=_monitor_loop, daemon=True, name="NievesMonitor")
    t.start()


# ─────────────────────────────────────────────
# REGIME FLIP — INTRADAY TIGHTEN
# ─────────────────────────────────────────────

def notify_regime_flip(intraday_bias: str, score: float | None, daily_bias: str | None):
    """
    Called by app.py when an intraday regime update arrives.
    If intraday bias opposes the session's daily bias with sufficient score,
    tighten the effective loss limit for the remainder of the session.
    Only fires once per session (subsequent flips are no-ops).
    """
    global _regime_tightened, _tightened_limit

    if _shutdown_fired or _session_locked:
        return
    if _regime_tightened:
        return
    if not daily_bias or daily_bias == "Neutral":
        return

    # Check for a flip: intraday opposes daily
    is_flip = (
        (intraday_bias == "Bearish" and daily_bias == "Bullish") or
        (intraday_bias == "Bullish" and daily_bias == "Bearish")
    )
    if not is_flip:
        return

    # Score must be strong enough
    if score is None or abs(score) < cfg.REGIME_FLIP_SCORE_THRESHOLD:
        return

    session_limit = risk_state.get("daily_loss_limit", 200)
    tightened     = round(session_limit * cfg.REGIME_TIGHTEN_FACTOR, 2)

    with _state_lock:
        _regime_tightened = True
        _tightened_limit  = tightened

    log.warning(
        f"Nieves: intraday regime flip detected — {daily_bias} session, {intraday_bias} intraday "
        f"(score={score}) — loss limit tightened from ${session_limit} to ${tightened}"
    )
    _post_tighten_alert(intraday_bias, daily_bias, score, session_limit, tightened)


def _post_tighten_alert(intraday_bias: str, daily_bias: str, score: float, original: float, tightened: float):
    if not DISCORD_BRIEFING_URL:
        return
    embed = {
        "embeds": [{
            "title":       "⚡ NIEVES — Regime Flip Detected",
            "description": f"Intraday bias flipped **{intraday_bias}** against **{daily_bias}** session.",
            "color":       0xFF8800,
            "fields": [
                {"name": "Intraday Score", "value": str(score),          "inline": True},
                {"name": "Original Limit", "value": f"${original:.0f}",  "inline": True},
                {"name": "Tightened To",   "value": f"${tightened:.0f}", "inline": True},
                {"name": "Effect",         "value": "Loss limit reduced for remainder of session.", "inline": False},
            ],
            "footer":    {"text": "SSMB • Nieves"},
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
    except Exception as e:
        log.error(f"Nieves: tighten alert failed: {e}")


# ─────────────────────────────────────────────
# SHUTDOWN — SINGLE ENTRY POINT
# ─────────────────────────────────────────────

def trigger_shutdown(trigger_type: str, exclude_symbols: set | None = None):
    """
    Execute the full Nieves shutdown sequence. Safe to call from any thread.
    Dedup guard ensures only the first caller runs the sequence.

    trigger_type: human-readable label for the Discord embed and audit log.
    exclude_symbols: symbols to skip in Tradovate close (runners held overnight).
    """
    global _shutdown_fired, _session_locked

    with _state_lock:
        if _shutdown_fired:
            log.info(f"Nieves: shutdown already fired — ignoring: {trigger_type}")
            return
        _shutdown_fired = True
        _session_locked = True

    log.warning(f"Nieves: SHUTDOWN — {trigger_type}")
    start = time.monotonic()

    realized_pnl       = -abs(risk_state.get("daily_loss", 0.0))
    tradier_unrealized = _tradier_unrealized_pnl
    combined_pnl       = realized_pnl + tradier_unrealized

    closed_tv: list[str]  = []
    closed_tr: list[dict] = []

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_tv = pool.submit(_close_tradovate, exclude_symbols or set())
        fut_tr = pool.submit(_close_tradier)
        try:
            closed_tv = fut_tv.result(timeout=30)
        except Exception as e:
            log.error(f"Nieves: Tradovate closure error: {e}")
        try:
            closed_tr = fut_tr.result(timeout=30)
        except Exception as e:
            log.error(f"Nieves: Tradier closure error: {e}")

    duration_ms = int((time.monotonic() - start) * 1000)

    _post_shutdown_alert(trigger_type, combined_pnl, realized_pnl, tradier_unrealized, closed_tv, closed_tr)
    _log_nieves_event(trigger_type, combined_pnl, realized_pnl, tradier_unrealized, closed_tv, closed_tr, duration_ms)

    log.warning(f"Nieves: shutdown complete in {duration_ms}ms | TV: {closed_tv} | TR: {[p['symbol'] for p in closed_tr]}")


# ─────────────────────────────────────────────
# POSITION CLOSURE
# ─────────────────────────────────────────────

def _close_tradovate(exclude_symbols: set) -> list[str]:
    """Cancel all Tradovate orders and liquidate tracked positions."""
    try:
        from risk import _cancel_and_close_all
        return _cancel_and_close_all("Nieves", exclude_symbols=exclude_symbols)
    except Exception as e:
        log.error(f"Nieves: _close_tradovate failed: {e}")
        return []


def _close_tradier() -> list[dict]:
    """Submit market close orders for all open Tradier options positions."""
    if not TRADIER_API_TOKEN or not TRADIER_ACCOUNT_ID:
        log.info("Nieves: Tradier closure skipped (TRADIER_ACCOUNT_ID not configured)")
        return []

    headers = {
        "Authorization": f"Bearer {TRADIER_API_TOKEN}",
        "Accept":        "application/json",
    }

    try:
        resp = requests.get(
            f"{TRADIER_BASE_URL}/v1/accounts/{TRADIER_ACCOUNT_ID}/positions",
            headers=headers, timeout=10,
        )
        resp.raise_for_status()
        positions_raw = resp.json().get("positions", {})
    except Exception as e:
        log.error(f"Nieves: failed to fetch Tradier positions: {e}")
        return []

    if not positions_raw or positions_raw == "null":
        return []

    pos_list = positions_raw.get("position", [])
    if isinstance(pos_list, dict):
        pos_list = [pos_list]

    closed = []
    order_headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}

    for pos in pos_list:
        symbol = pos.get("symbol", "")
        qty    = int(pos.get("quantity", 0))
        if qty == 0:
            continue
        side = "sell" if qty > 0 else "buy_to_close"
        try:
            order_resp = requests.post(
                f"{TRADIER_BASE_URL}/v1/accounts/{TRADIER_ACCOUNT_ID}/orders",
                headers=order_headers,
                data={
                    "class":         "option",
                    "option_symbol": symbol,
                    "side":          side,
                    "quantity":      abs(qty),
                    "type":          "market",
                    "duration":      "day",
                },
                timeout=10,
            )
            order_resp.raise_for_status()
            order_id = order_resp.json().get("order", {}).get("id")
            closed.append({"symbol": symbol, "qty": abs(qty), "side": side, "order_id": order_id})
            log.info(f"Nieves: Tradier closed {symbol} qty={abs(qty)} order_id={order_id}")
        except Exception as e:
            log.error(f"Nieves: failed to close Tradier {symbol}: {e}")
            closed.append({"symbol": symbol, "qty": abs(qty), "side": side, "error": str(e)})

    return closed


# ─────────────────────────────────────────────
# P&L MONITOR
# ─────────────────────────────────────────────

def _monitor_loop():
    """
    Background thread. Polls Tradier P&L every 30s and checks combined loss limit.
    Tradovate realized P&L comes from risk_state (updated on fills by orders.py).
    Tradier unrealized P&L is polled here.
    """
    global _tradier_unrealized_pnl
    tradier_fail_count = 0
    tradier_degraded   = False

    while not _shutdown_fired:
        time.sleep(_TRADIER_POLL_INTERVAL)
        if _shutdown_fired:
            break

        if TRADIER_API_TOKEN and TRADIER_ACCOUNT_ID:
            try:
                _tradier_unrealized_pnl = _get_tradier_unrealized_pnl()
                tradier_fail_count = 0
                if tradier_degraded:
                    tradier_degraded = False
                    log.info("Nieves: Tradier polling recovered")
            except Exception as e:
                tradier_fail_count += 1
                log.warning(f"Nieves: Tradier poll failed ({tradier_fail_count}): {e}")
                if tradier_fail_count >= 3 and not tradier_degraded:
                    tradier_degraded = True
                    _post_degraded_alert("Tradier polling failed — options monitoring degraded")

        # Use tightened limit if a regime flip was detected mid-session
        limit         = _tightened_limit if _regime_tightened else risk_state.get("daily_loss_limit", 200)
        realized      = abs(risk_state.get("daily_loss", 0.0))
        tradier_loss  = abs(min(_tradier_unrealized_pnl, 0.0))
        combined_loss = realized + tradier_loss

        if combined_loss >= limit and not risk_state.get("trading_paused"):
            log.warning(
                f"Nieves monitor: combined loss ${combined_loss:.2f} >= limit ${limit:.2f} "
                f"(realized={realized:.2f} tradier={_tradier_unrealized_pnl:.2f})"
            )
            risk_state["trading_paused"] = True
            risk_state["pause_reason"]   = f"Nieves: combined loss ${combined_loss:.2f} >= limit"
            trigger_shutdown("Daily loss limit")


def _get_tradier_unrealized_pnl() -> float:
    """
    Compute unrealized P&L across all open Tradier positions.
    Returns negative float for losses, positive for gains, 0.0 if no positions.
    """
    headers = {
        "Authorization": f"Bearer {TRADIER_API_TOKEN}",
        "Accept":        "application/json",
    }

    resp = requests.get(
        f"{TRADIER_BASE_URL}/v1/accounts/{TRADIER_ACCOUNT_ID}/positions",
        headers=headers, timeout=10,
    )
    resp.raise_for_status()
    positions_raw = resp.json().get("positions", {})

    if not positions_raw or positions_raw == "null":
        return 0.0

    pos_list = positions_raw.get("position", [])
    if isinstance(pos_list, dict):
        pos_list = [pos_list]
    if not pos_list:
        return 0.0

    symbols = [p["symbol"] for p in pos_list if p.get("symbol")]
    if not symbols:
        return 0.0

    quote_resp = requests.get(
        f"{TRADIER_BASE_URL}/v1/markets/quotes",
        headers=headers,
        params={"symbols": ",".join(symbols), "greeks": "false"},
        timeout=10,
    )
    quote_resp.raise_for_status()
    quotes_raw = quote_resp.json().get("quotes", {}).get("quote", [])
    if isinstance(quotes_raw, dict):
        quotes_raw = [quotes_raw]

    quotes = {q["symbol"]: float(q.get("last") or q.get("bid") or 0) for q in quotes_raw}

    total = 0.0
    for pos in pos_list:
        symbol     = pos.get("symbol", "")
        qty        = int(pos.get("quantity", 0))
        cost_basis = float(pos.get("cost_basis") or 0)
        price      = quotes.get(symbol, 0.0)
        if not price or not qty:
            continue

        current_value = price * abs(qty) * 100  # options: 100-share multiplier
        unrealized    = current_value - cost_basis

        # Apply Adrienne risk weighting to losses from high-IV / high-delta positions
        if unrealized < 0:
            ticker_match = re.match(r'^([A-Z]+)', symbol)
            ticker       = ticker_match.group(1) if ticker_match else None
            meta         = _adrienne_positions.get(ticker, {}) if ticker else {}
            iv_rank      = meta.get("iv_rank")
            delta        = abs(meta.get("delta") or 0)

            weight = 1.0
            if iv_rank and iv_rank > 70:
                weight = max(weight, 1.5)   # expensive premium at entry — higher effective risk
            if delta > 0.5:
                weight = max(weight, 1.25)  # high directional leverage

            unrealized *= weight

        total += unrealized

    return total


# ─────────────────────────────────────────────
# DISCORD ALERTS
# ─────────────────────────────────────────────

def _post_shutdown_alert(
    trigger_type:  str,
    combined_pnl:  float,
    tradovate_pnl: float,
    tradier_pnl:   float,
    closed_tv:     list[str],
    closed_tr:     list[dict],
):
    if not DISCORD_BRIEFING_URL:
        return

    def _fmt(v: float) -> str:
        return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"

    tv_str = "\n".join(f"  • {s}" for s in closed_tv) or "  None"
    tr_str = "\n".join(
        f"  • {p['symbol']} {p['qty']}ct" + (f" ⚠️ {p['error']}" if "error" in p else "")
        for p in closed_tr
    ) or "  None"

    embed = {
        "embeds": [{
            "title":       "🛑 NIEVES — SESSION SHUTDOWN",
            "description": f"**Trigger:** {trigger_type}",
            "color":       0xFF4444,
            "fields": [
                {"name": "Tradovate P&L",    "value": _fmt(tradovate_pnl), "inline": True},
                {"name": "Tradier P&L",      "value": _fmt(tradier_pnl),   "inline": True},
                {"name": "Combined P&L",     "value": _fmt(combined_pnl),  "inline": True},
                {"name": "Tradovate Closed", "value": tv_str,              "inline": False},
                {"name": "Tradier Closed",   "value": tr_str,              "inline": False},
                {"name": "Status",           "value": "Session locked. No further trading today.", "inline": False},
            ],
            "footer":    {"text": "SSMB • Nieves"},
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"Nieves: Discord shutdown alert failed: {e}")


def _post_degraded_alert(message: str):
    if not DISCORD_BRIEFING_URL:
        return
    embed = {
        "embeds": [{
            "title":       "⚠️ NIEVES WARNING",
            "description": message,
            "color":       0xFF8800,
            "footer":      {"text": "SSMB • Nieves"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(DISCORD_BRIEFING_URL, json=embed, timeout=5)
    except Exception:
        pass


# ─────────────────────────────────────────────
# AUDIT LOG
# ─────────────────────────────────────────────

def _log_nieves_event(
    trigger_type:   str,
    pnl_at_trigger: float,
    tradovate_pnl:  float,
    tradier_pnl:    float,
    closed_tv:      list[str],
    closed_tr:      list[dict],
    duration_ms:    int,
):
    try:
        from db import insert_nieves_event
        unconfirmed = sum(1 for p in closed_tr if "error" in p)
        insert_nieves_event(
            trigger_type      = trigger_type,
            triggered_at      = datetime.now(tz=ET).isoformat(),
            pnl_at_trigger    = pnl_at_trigger,
            tradovate_pnl     = tradovate_pnl,
            tradier_pnl       = tradier_pnl,
            positions_closed  = json.dumps({"tradovate": closed_tv, "tradier": closed_tr}),
            closure_status    = "partial" if unconfirmed else "success",
            unconfirmed_count = unconfirmed,
            duration_ms       = duration_ms,
        )
    except Exception as e:
        log.error(f"Nieves: failed to write nieves_events: {e}")

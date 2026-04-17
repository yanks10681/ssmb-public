import logging
import requests
from datetime import datetime, timezone

from config import (
    TRADOVATE_INSTRUMENTS, TRADOVATE_QTY_MAP,
    DISCORD_WEBHOOK_URL, DISCORD_INTRADAY_URL,
)
from state import _open_orders, session_config
from risk import record_win, record_loss
from persistence import save_state
from tradovate import (
    authenticate, place_bracket_order, place_t2_order,
    cancel_order, get_open_orders,
)
from tradovate_ws import tradovate_ws, register_fill_callback, track_order
from db import insert_trade, close_trade

import os

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────────

def forward_to_tradovate(data: dict) -> bool:
    """Place a bracket order on Tradovate for supported futures instruments."""
    ticker  = data.get("ticker", "")
    side    = data.get("side", "").upper()
    entry   = data.get("entry")
    stop    = data.get("stop")
    target1 = data.get("target1")
    target2 = data.get("target2")

    if ticker not in TRADOVATE_INSTRUMENTS:
        log.info(f"{ticker} not configured for Tradovate — skipping")
        return False

    if not all([side, entry, stop, target1, target2]):
        log.error(f"Missing required fields for Tradovate order: {data}")
        return False

    if ticker in _open_orders:
        log.info(f"Position already open for {ticker} — skipping signal")
        return False

    # Session config (Andres) takes priority over env var defaults
    instrument_key = ticker.replace("1!", "")
    session_instruments = session_config.get("instruments", {})
    if instrument_key in session_instruments:
        qty = session_instruments[instrument_key]["contracts"]
    else:
        qty = TRADOVATE_QTY_MAP.get(ticker, int(os.getenv("TRADOVATE_QTY", 2)))

    try:
        result = place_bracket_order(
            symbol  = ticker,
            side    = side,
            qty     = qty,
            entry   = float(entry),
            stop    = float(stop),
            target1 = float(target1),
            target2 = float(target2),
        )

        order_id = result.get("orderId") or result.get("id")
        oso1_id  = result.get("oso1Id")  # T1 limit
        oso2_id  = result.get("oso2Id")  # stop

        if order_id:
            _open_orders[ticker] = {
                "order_id":      order_id,
                "entry":         float(entry),
                "stop":          float(stop),
                "target1":       float(target1),
                "target2":       float(target2),
                "side":          side,
                "qty":           qty,
                "stop_order_id": oso2_id,
                "t1_order_id":   oso1_id,
                "interval":      str(data.get("interval", "30")),
            }
            track_order(order_id, ticker, side, float(entry), "entry")
        if oso1_id:
            track_order(oso1_id, ticker, side, float(entry), "target1")
        if oso2_id:
            track_order(oso2_id, ticker, side, float(entry), "stop")

        log.info(f"Tradovate order placed: {ticker} {side} {qty}x | order_id={order_id}")
        save_state()
        return True

    except Exception as e:
        log.error(f"Tradovate order failed for {ticker}: {e}")
        url = DISCORD_INTRADAY_URL if str(data.get("interval", "30")) == "5" else DISCORD_WEBHOOK_URL
        if url:
            embed = {
                "embeds": [{
                    "title":       f"🚨 Order Failed — {ticker}",
                    "description": f"Side: {side}\nError: {str(e)}",
                    "color":       0xFF0000,
                    "footer":      {"text": "SSMB Risk Manager"},
                    "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
                }]
            }
            try:
                requests.post(url, json=embed, timeout=5)
            except Exception:
                pass
        return False


# ─────────────────────────────────────────────
# WEBSOCKET FILL HANDLER
# ─────────────────────────────────────────────

# Instruments routed to the intraday Discord channel
_INTRADAY_INSTRUMENTS = {
    "MNQ", "MNQM6", "MYM", "MYMM6", "MES", "MESM6",
    "MCL", "MCLM6", "MGC", "MGCM6",
}


def handle_tradovate_fill(fill: dict):
    """
    Called by the WebSocket when an order fill is received.
    Routes to the correct Discord channel and triggers risk/breakeven logic.
    """
    symbol     = fill.get("symbol", "?")
    order_type = fill.get("order_type", "")
    fill_price = fill.get("fill_price", 0)
    side       = fill.get("side", "")
    entry      = fill.get("entry", 0)

    log.info(f"Fill handler: {order_type} {symbol} @ {fill_price}")

    if order_type == "entry":
        title = f"✅ Entry Filled — {symbol}"
        color = 0x00C851 if side.upper() == "BUY" else 0xFF4444
        if symbol in _open_orders:
            _open_orders[symbol]["entry"] = float(fill_price)
            log.info(f"Updated entry price for {symbol} to actual fill: {fill_price}")
            order_info  = _open_orders[symbol]
            now_str     = datetime.now(tz=timezone.utc).isoformat()
            today_str   = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
            clean       = symbol.replace("1!", "").replace("!", "")
            strategy    = "Mando" if order_info.get("interval") == "5" else "Fredo"
            direction   = "Long" if side.upper() == "BUY" else "Short"
            trade_id    = insert_trade(
                trade_date  = today_str,
                instrument  = clean,
                strategy    = strategy,
                direction   = direction,
                entry_price = float(fill_price),
                contracts   = order_info.get("qty", 1),
                entry_time  = now_str,
            )
            _open_orders[symbol]["trade_id"] = trade_id

    elif order_type == "target1":
        title = f"🎯 T1 Hit — {symbol}"
        color = 0x00C851
        record_win()
        order_info = _open_orders.get(symbol)
        if order_info:
            try:
                original_stop_id = order_info.get("stop_order_id")
                if original_stop_id:
                    try:
                        cancel_order(original_stop_id)
                        log.info(f"Cancelled original stop {original_stop_id} for {symbol}")
                    except Exception as e:
                        log.warning(f"Could not cancel original stop: {e}")

                t2_qty = order_info["qty"] // 2
                if t2_qty < 1:
                    log.info(f"Single-contract position {symbol} — no T2 order needed after T1")
                    return
                t2_result = place_t2_order(
                    symbol  = symbol,
                    side    = order_info["side"],
                    qty     = t2_qty,
                    target2 = order_info["target2"],
                    stop    = order_info["entry"],  # breakeven price
                )
                t2_order_id = t2_result.get("orderId") or t2_result.get("id")
                t2_stop_id  = t2_result.get("oso1Id")  # breakeven stop
                if t2_order_id:
                    track_order(t2_order_id, symbol, order_info["side"], order_info["entry"], "target2")
                    log.info(f"T2 order placed for {symbol}: {t2_order_id}")
                if t2_stop_id:
                    track_order(t2_stop_id, symbol, order_info["side"], order_info["entry"], "stop")
                    log.info(f"T2 breakeven stop tracked for {symbol}: {t2_stop_id}")
                if symbol in _open_orders:
                    _open_orders[symbol]["t2_stop_id"]  = t2_stop_id
                    _open_orders[symbol]["t2_order_id"] = t2_order_id

            except Exception as e:
                log.error(f"T1 follow-up failed for {symbol}: {e}")

    elif order_type == "target2":
        title = f"🏆 T2 Hit — {symbol}"
        color = 0x00C851
        record_win()
        order_info = _open_orders.get(symbol)
        if order_info:
            t2_stop_id = order_info.get("t2_stop_id")
            if t2_stop_id:
                try:
                    cancel_order(t2_stop_id)
                    log.info(f"Cancelled breakeven stop {t2_stop_id} after T2 hit for {symbol}")
                except Exception as e:
                    log.warning(f"Could not cancel breakeven stop: {e}")
            trade_id = order_info.get("trade_id")
            if trade_id:
                qty        = order_info.get("qty", 1)
                half       = qty // 2
                entry_px   = order_info.get("entry", 0)
                direction  = order_info.get("side", "BUY")
                multiplier = 1 if direction.upper() == "BUY" else -1
                t1_pnl     = multiplier * (order_info.get("target1", 0) - entry_px) * half
                t2_pnl     = multiplier * (float(fill_price) - entry_px) * (qty - half)
                close_trade(
                    trade_id    = trade_id,
                    exit_price  = float(fill_price),
                    pnl         = round(t1_pnl + t2_pnl, 2),
                    exit_reason = "T2",
                    exit_time   = datetime.now(tz=timezone.utc).isoformat(),
                )
        _open_orders.pop(symbol, None)

    elif order_type == "stop":
        title = f"🛑 Stop Hit — {symbol}"
        color = 0xFF4444
        order_info = _open_orders.get(symbol)
        loss       = abs(float(entry) - float(fill_price))
        record_loss(loss)
        if order_info:
            for key, label in [("t1_order_id", "T1"), ("t2_order_id", "T2")]:
                oid = order_info.get(key)
                if oid:
                    try:
                        cancel_order(oid)
                        log.info(f"Cancelled {label} {oid} after stop hit for {symbol}")
                    except Exception as e:
                        log.warning(f"Could not cancel {label} after stop: {e}")
            trade_id = order_info.get("trade_id")
            if trade_id:
                direction  = order_info.get("side", "BUY")
                multiplier = 1 if direction.upper() == "BUY" else -1
                qty        = order_info.get("qty", 1)
                pnl        = multiplier * (float(fill_price) - float(entry)) * qty
                close_trade(
                    trade_id    = trade_id,
                    exit_price  = float(fill_price),
                    pnl         = round(pnl, 2),
                    exit_reason = "Stop",
                    exit_time   = datetime.now(tz=timezone.utc).isoformat(),
                )
        _open_orders.pop(symbol, None)

    else:
        title = f"📋 Order Filled — {symbol}"
        color = 0x888888

    save_state()

    clean = symbol.replace("1!", "").replace("!", "")
    url   = DISCORD_INTRADAY_URL if clean in _INTRADAY_INSTRUMENTS else DISCORD_WEBHOOK_URL
    if not url:
        return

    order_info = _open_orders.get(symbol, {})
    interval   = order_info.get("interval", "30")
    strategy   = "Mando" if interval == "5" else "Fredo"

    embed = {
        "embeds": [{
            "title": title,
            "color": color,
            "fields": [
                {"name": "Symbol",     "value": symbol,          "inline": True},
                {"name": "Fill Price", "value": str(fill_price), "inline": True},
                {"name": "Side",       "value": side,            "inline": True},
                {"name": "Strategy",   "value": strategy,        "inline": True},
            ],
            "footer":    {"text": "SSMB • Tradovate"},
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }]
    }
    try:
        requests.post(url, json=embed, timeout=5)
    except Exception as e:
        log.error(f"Fill Discord notification failed: {e}")


# ─────────────────────────────────────────────
# WEBSOCKET STARTUP
# ─────────────────────────────────────────────

def start_tradovate_ws():
    """Authenticate and start the Tradovate WebSocket for real-time fill monitoring.
    Set SKIP_WS=true to skip for local testing without live Tradovate credentials.
    """
    if os.getenv("SKIP_WS", "false").lower() == "true":
        log.warning("SKIP_WS=true — Tradovate WebSocket not started (test mode)")
        return
    try:
        token = authenticate()
        register_fill_callback(handle_tradovate_fill)
        tradovate_ws.start(token)
        log.info("Tradovate WebSocket started")
    except Exception as e:
        log.error(f"Failed to start Tradovate WS: {e}")

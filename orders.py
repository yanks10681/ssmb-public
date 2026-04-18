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
    place_runner_trailing_stop, cancel_order, get_open_orders,
)
import andres_config as runner_cfg
from tradovate_ws import tradovate_ws, register_fill_callback, track_order
from db import insert_trade, close_trade

import os

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# ORDER PLACEMENT
# ─────────────────────────────────────────────

_KNOWN_FIELDS = {
    "ticker", "side", "entry", "stop", "target1", "target2",
    "interval", "mode", "time", "option_type",
}

_INDICATOR_FIELDS = {"adx", "fast_ema", "slow_ema", "htf_ema", "vwap", "atr", "macd_hist"}

def _extract_signal_indicators(data: dict) -> dict:
    """Extract Pine Script indicator values from payload for trade logging."""
    def _float(key):
        v = data.get(key)
        return float(v) if v is not None else None

    extras = {
        k: v for k, v in data.items()
        if k not in _KNOWN_FIELDS and k not in _INDICATOR_FIELDS and v is not None
    }
    return {
        "adx":      _float("adx"),
        "fast_ema": _float("fast_ema"),
        "slow_ema": _float("slow_ema"),
        "htf_ema":  _float("htf_ema"),
        "vwap":     _float("vwap"),
        "atr":      _float("atr"),
        "macd_hist":_float("macd_hist"),
        "extras":   extras or None,
    }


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

    # EXT-1: add runner contract when session enables it and qty is sufficient
    runner_contracts = session_config.get("runner_contracts", 0) if session_config.get("runner_enabled") else 0
    runner_active    = runner_contracts > 0 and qty >= runner_cfg.RUNNER_MIN_QTY
    entry_qty        = qty + (1 if runner_active else 0)

    try:
        result = place_bracket_order(
            symbol  = ticker,
            side    = side,
            qty     = entry_qty,
            entry   = float(entry),
            stop    = float(stop),
            target1 = float(target1),
            target2 = float(target2),
        )

        order_id = result.get("orderId") or result.get("id")
        oso1_id  = result.get("oso1Id")  # T1 limit
        oso2_id  = result.get("oso2Id")  # stop

        if order_id:
            trail_pts  = runner_cfg.RUNNER_TRAIL_POINTS.get(instrument_key, 0.0) if runner_active else 0.0
            indicators = _extract_signal_indicators(data)
            _open_orders[ticker] = {
                "order_id":           order_id,
                "entry":              float(entry),
                "stop":               float(stop),
                "target1":            float(target1),
                "target2":            float(target2),
                "side":               side,
                "qty":                qty,         # base qty (excludes runner)
                "stop_order_id":      oso2_id,
                "t1_order_id":        oso1_id,
                "interval":           str(data.get("interval", "30")),
                "mode":               data.get("mode", ""),
                "size_mode":          session_config.get("size_mode", ""),
                "is_gap_and_go":      bool(session_config.get("gap_and_go_enabled")),
                "runner_qty":         1 if runner_active else 0,
                "runner_stop_id":     None,
                "runner_trail_pts":   trail_pts,
                "t2_filled":          False,
                "cumulative_pnl":     0.0,
                "adx":           indicators["adx"],
                "fast_ema":      indicators["fast_ema"],
                "slow_ema":      indicators["slow_ema"],
                "htf_ema":       indicators["htf_ema"],
                "vwap":          indicators["vwap"],
                "atr":           indicators["atr"],
                "macd_hist":     indicators["macd_hist"],
                "signal_extras": indicators["extras"],
            }
            track_order(order_id, ticker, side, float(entry), "entry")
        if oso1_id:
            track_order(oso1_id, ticker, side, float(entry), "target1")
        if oso2_id:
            track_order(oso2_id, ticker, side, float(entry), "stop")

        runner_note = " +1 runner" if runner_active else ""
        log.info(f"Tradovate order placed: {ticker} {side} {entry_qty}x{runner_note} | order_id={order_id}")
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
            mode        = order_info.get("mode", "")
            if mode == "second_day":
                strategy = "SecondDay"
            elif order_info.get("interval") == "5":
                strategy = "Mando"
            else:
                strategy = "Fredo"
            direction   = "Long" if side.upper() == "BUY" else "Short"
            trade_id    = insert_trade(
                trade_date    = today_str,
                instrument    = clean,
                strategy      = strategy,
                direction     = direction,
                entry_price   = float(fill_price),
                contracts     = order_info.get("qty", 1),
                entry_time    = now_str,
                size_mode     = order_info.get("size_mode"),
                is_runner     = order_info.get("runner_qty", 0) > 0,
                is_second_day = mode == "second_day",
                is_gap_and_go = bool(order_info.get("is_gap_and_go")),
                adx           = order_info.get("adx"),
                fast_ema      = order_info.get("fast_ema"),
                slow_ema      = order_info.get("slow_ema"),
                htf_ema       = order_info.get("htf_ema"),
                vwap          = order_info.get("vwap"),
                atr           = order_info.get("atr"),
                macd_hist     = order_info.get("macd_hist"),
                signal_extras = order_info.get("signal_extras"),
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

                # EXT-1: activate runner trailing stop at breakeven
                if order_info.get("runner_qty", 0) > 0:
                    try:
                        runner_result = place_runner_trailing_stop(
                            symbol       = symbol,
                            side         = order_info["side"],
                            trail_points = order_info.get("runner_trail_pts", 0.0),
                            breakeven    = order_info["entry"],
                        )
                        runner_stop_id = runner_result.get("orderId") or runner_result.get("id")
                        if runner_stop_id:
                            track_order(runner_stop_id, symbol, order_info["side"], order_info["entry"], "runner_stop")
                            _open_orders[symbol]["runner_stop_id"] = runner_stop_id
                            log.info(f"Runner trailing stop activated for {symbol}: {runner_stop_id}")
                    except Exception as e:
                        log.error(f"Runner trailing stop failed for {symbol}: {e}")

            except Exception as e:
                log.error(f"T1 follow-up failed for {symbol}: {e}")

    elif order_type == "target2":
        color      = 0x00C851
        order_info = _open_orders.get(symbol)
        record_win()

        # Calculate T2 P&L portion
        t2_pnl = 0.0
        if order_info:
            t2_stop_id = order_info.get("t2_stop_id")
            if t2_stop_id:
                try:
                    cancel_order(t2_stop_id)
                    log.info(f"Cancelled breakeven stop {t2_stop_id} after T2 hit for {symbol}")
                except Exception as e:
                    log.warning(f"Could not cancel breakeven stop: {e}")

            qty        = order_info.get("qty", 1)
            half       = qty // 2
            entry_px   = order_info.get("entry", 0)
            direction  = order_info.get("side", "BUY")
            multiplier = 1 if direction.upper() == "BUY" else -1
            t1_pnl     = multiplier * (order_info.get("target1", 0) - entry_px) * half
            t2_pnl     = multiplier * (float(fill_price) - entry_px) * (qty - half)

            if order_info.get("runner_qty", 0) > 0:
                # Runner still open — defer trade close until runner stops out or is flattened
                title = f"🏆 T2 Hit — Runner Active — {symbol}"
                _open_orders[symbol]["t2_filled"]      = True
                _open_orders[symbol]["cumulative_pnl"] = round(t1_pnl + t2_pnl, 2)
                log.info(f"T2 filled for {symbol} — runner still active, deferring trade close")
            else:
                title    = f"🏆 T2 Hit — {symbol}"
                trade_id = order_info.get("trade_id")
                if trade_id:
                    close_trade(
                        trade_id    = trade_id,
                        exit_price  = float(fill_price),
                        pnl         = round(t1_pnl + t2_pnl, 2),
                        exit_reason = "T2",
                        exit_time   = datetime.now(tz=timezone.utc).isoformat(),
                    )
                _open_orders.pop(symbol, None)
        else:
            title = f"🏆 T2 Hit — {symbol}"
            _open_orders.pop(symbol, None)

    elif order_type == "runner_stop":
        title      = f"🏁 Runner Stopped — {symbol}"
        color      = 0x00C851
        order_info = _open_orders.get(symbol)
        if order_info:
            entry_px      = order_info.get("entry", 0)
            direction     = order_info.get("side", "BUY")
            multiplier    = 1 if direction.upper() == "BUY" else -1
            runner_pnl    = multiplier * (float(fill_price) - entry_px) * 1
            total_pnl     = round(order_info.get("cumulative_pnl", 0.0) + runner_pnl, 2)
            trade_id      = order_info.get("trade_id")
            if trade_id:
                close_trade(
                    trade_id    = trade_id,
                    exit_price  = float(fill_price),
                    pnl         = total_pnl,
                    exit_reason = "Runner Stop",
                    exit_time   = datetime.now(tz=timezone.utc).isoformat(),
                )
            if total_pnl >= 0:
                record_win()
            else:
                record_loss(abs(total_pnl))
            log.info(f"Runner closed for {symbol} @ {fill_price} | runner_pnl={runner_pnl:.2f} total={total_pnl:.2f}")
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

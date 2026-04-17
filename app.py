import os
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone

from flask import Flask, request, jsonify

from config import (
    ET, WEBHOOK_SECRET, TRADOVATE_INSTRUMENTS,
    ENABLE_IP_WHITELIST, TRADINGVIEW_IPS,
    RATE_LIMIT, RATE_LIMIT_WINDOW,
    DAILY_LOSS_LIMIT, CONSECUTIVE_LOSS_LIMIT,
)
from state import risk_state, _open_orders, regime_state, strategy_enabled, session_config
from discord import format_discord_embed, send_to_discord, send_discord_notification
from discord import parse_signal_time
from risk import check_risk, record_win, record_loss
from orders import forward_to_tradovate, start_tradovate_ws
from scheduler import scheduler, send_morning_briefing
from persistence import load_persisted_state, reconcile_open_orders
from db import init_db, insert_regime_event
from options_agent import run_options_agent
from andres import load_todays_session
import andres

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# ─────────────────────────────────────────────
# MIDDLEWARE
# ─────────────────────────────────────────────

def check_ip():
    """Block requests from IPs not in the TradingView whitelist."""
    if not ENABLE_IP_WHITELIST:
        return None
    ip = request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()
    if ip not in TRADINGVIEW_IPS:
        app.logger.warning(f"Blocked request from unauthorized IP: {ip}")
        return jsonify({"error": "forbidden"}), 403
    return None


_rate_limit_store = defaultdict(list)

def check_rate_limit():
    """Simple sliding-window rate limiter (in-memory, single-process)."""
    ip  = request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()
    now = time.time()
    _rate_limit_store[ip] = [t for t in _rate_limit_store[ip] if now - t < RATE_LIMIT_WINDOW]
    if len(_rate_limit_store[ip]) >= RATE_LIMIT:
        app.logger.warning(f"Rate limit exceeded for IP: {ip}")
        return jsonify({"error": "rate limit exceeded"}), 429
    _rate_limit_store[ip].append(now)
    return None


def verify_secret() -> bool:
    if not WEBHOOK_SECRET:
        return True
    incoming = request.headers.get("X-Webhook-Secret") or request.args.get("secret")
    return incoming == WEBHOOK_SECRET


REQUIRED_FIELDS = {"ticker", "side", "entry", "stop", "target1", "target2"}
VALID_SIDES     = {"BUY", "SELL"}
VALID_TICKERS   = TRADOVATE_INSTRUMENTS | {"SPY", "QQQ", "DIA"}

def validate_payload(data: dict) -> tuple[bool, str]:
    """Validate an incoming signal payload."""
    missing = REQUIRED_FIELDS - data.keys()
    if missing:
        return False, f"Missing required fields: {missing}"

    side = str(data.get("side", "")).upper()
    if side not in VALID_SIDES:
        return False, f"Invalid side: {side}"

    for field in ("entry", "stop", "target1", "target2"):
        try:
            float(data[field])
        except (TypeError, ValueError):
            return False, f"Field '{field}' must be numeric"

    entry   = float(data["entry"])
    stop    = float(data["stop"])
    target1 = float(data["target1"])

    if side == "BUY" and stop >= entry:
        return False, "Stop must be below entry for BUY signals"
    if side == "SELL" and stop <= entry:
        return False, "Stop must be above entry for SELL signals"
    if side == "BUY" and target1 <= entry:
        return False, "Target1 must be above entry for BUY signals"
    if side == "SELL" and target1 >= entry:
        return False, "Target1 must be below entry for SELL signals"

    return True, ""


# ─────────────────────────────────────────────
# ROUTES
# ─────────────────────────────────────────────

@app.route("/webhook", methods=["POST"])
def webhook():
    if (block := check_ip()):
        return block
    if (block := check_rate_limit()):
        return block
    if not verify_secret():
        app.logger.warning("Rejected — invalid secret")
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception as e:
        app.logger.error(f"Failed to parse JSON: {e}")
        return jsonify({"error": "invalid JSON"}), 400

    valid, validation_error = validate_payload(data)
    if not valid:
        app.logger.warning(f"Invalid payload: {validation_error}")
        return jsonify({"error": validation_error}), 400

    app.logger.info(f"Received alert: {json.dumps(data)}")

    option_type_field = data.get("option_type", "")
    interval_field    = data.get("interval", "30")
    strategy = "Adrienne" if option_type_field else ("Mando" if str(interval_field) == "5" else "Fredo")

    signal_time = parse_signal_time(data.get("time"))
    ok, block_reason = check_risk(signal_time)

    if ok and not strategy_enabled.get(strategy, True):
        ok = False
        block_reason = f"{strategy} strategy is disabled"

    embed = format_discord_embed(data, blocked=not ok, block_reason=block_reason)
    send_to_discord(embed, interval=data.get("interval", "30"), option_type=data.get("option_type", ""))

    if not ok:
        app.logger.warning(f"Signal blocked: {block_reason}")
        return jsonify({"status": "blocked", "reason": block_reason}), 200

    if not data.get("option_type"):
        forward_to_tradovate(data)

    return jsonify({"status": "ok"}), 200


@app.route("/event", methods=["POST"])
def event():
    """Receive stop/target hit events to track outcomes and manage breakeven stops."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception:
        return jsonify({"error": "invalid JSON"}), 400

    event_type = data.get("event", "").upper()
    ticker     = data.get("ticker", "")
    app.logger.info(f"Received event: {event_type} for {ticker}")

    if event_type == "STOP_HIT":
        try:
            loss = abs(float(data.get("entry", 0)) - float(data.get("level", 0)))
            record_loss(loss)
        except Exception:
            record_loss(0)
        _open_orders.pop(ticker, None)

    elif event_type == "TARGET1_FILLED":
        record_win()
        order_info = _open_orders.get(ticker)
        if order_info:
            from tradovate import move_stop_to_breakeven
            try:
                move_stop_to_breakeven(symbol=ticker, entry=order_info["entry"], side=order_info["side"])
                app.logger.info(f"Breakeven stop set for {ticker} at {order_info['entry']}")
                send_discord_notification(
                    f"🔒 Breakeven Set — {ticker}",
                    f"T1 filled — stop moved to breakeven at **{order_info['entry']}**",
                    0x00C851,
                )
            except Exception as e:
                app.logger.error(f"Breakeven stop failed for {ticker}: {e}")

    elif event_type == "TARGET2_FILLED":
        record_win()
        _open_orders.pop(ticker, None)

    return jsonify({"status": "ok"}), 200


INTRADAY_COOLDOWN_MINUTES = 15

@app.route("/regime", methods=["POST"])
def regime():
    """Receive Pine Script market regime and intraday tone webhooks."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception:
        return jsonify({"error": "invalid JSON"}), 400

    if data.get("type") != "market_tone":
        return jsonify({"error": "unknown type"}), 400

    mode = data.get("mode", "")
    if mode not in ("intraday", "daily"):
        return jsonify({"error": f"unknown mode: {mode}"}), 400

    bias  = data.get("bias", "Neutral")
    score = data.get("score")
    now   = datetime.now(tz=timezone.utc)

    if mode == "intraday":
        # Enforce 15-minute cooldown between intraday alerts
        last = regime_state.get("last_intraday_alert")
        if last:
            from datetime import timedelta
            elapsed = (now - datetime.fromisoformat(last)).total_seconds() / 60
            if elapsed < INTRADAY_COOLDOWN_MINUTES:
                app.logger.info(f"Intraday regime cooldown — {elapsed:.1f}min since last alert, skipping")
                return jsonify({"status": "cooldown"}), 200

        regime_state.update({
            "intraday_bias":       bias,
            "intraday_score":      score,
            "internals_status":    data.get("internals_status"),
            "vwap_position":       data.get("vwap_position"),
            "tick":                data.get("tick"),
            "trin":                data.get("trin"),
            "last_updated":        now.isoformat(),
            "last_intraday_alert": now.isoformat(),
        })
    else:
        regime_state.update({
            "daily_bias":    bias,
            "daily_score":   score,
            "last_updated":  now.isoformat(),
        })

    try:
        insert_regime_event(
            received_at      = now.isoformat(),
            mode             = mode,
            bias             = bias,
            score            = score,
            internals_status = data.get("internals_status"),
            payload          = data,
        )
    except Exception as e:
        app.logger.error(f"Failed to persist regime event: {e}")

    app.logger.info(f"Regime updated: {mode} bias={bias} score={score}")
    return jsonify({"status": "accepted"}), 200


@app.route("/options-signal", methods=["POST"])
def options_signal():
    """Receive Pine Script options signal, run Options Intelligence Agent, return recommendation."""
    options_secret = os.environ.get("OPTIONS_WEBHOOK_SECRET")
    if options_secret:
        incoming = request.headers.get("X-Webhook-Secret") or request.args.get("secret")
        if incoming != options_secret:
            app.logger.warning("Options signal rejected — invalid secret")
            return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True)
    if not payload:
        app.logger.warning("Options signal rejected — empty or invalid JSON body")
        return jsonify({"error": "Invalid JSON body"}), 400

    required = [
        "ticker", "side", "option_type", "entry", "stop",
        "target1", "target2", "suggested_strike", "delta_tier",
        "dte_min", "dte_max", "vol_regime", "signal_strength",
    ]
    missing = [f for f in required if f not in payload]
    if missing:
        app.logger.warning(f"Options signal rejected — missing fields: {missing}")
        return jsonify({"error": f"Missing fields: {missing}"}), 400

    ticker = payload.get("ticker", "").upper()
    if ticker not in ["SPY", "QQQ", "DIA"]:
        app.logger.warning(f"Options signal rejected — unsupported ticker: {ticker}")
        return jsonify({"error": f"Unsupported ticker: {ticker}"}), 400

    app.logger.info(
        f"Options signal received — {ticker} {payload.get('option_type')} "
        f"strength={payload.get('signal_strength')}"
    )

    result = run_options_agent(payload)

    if result is None:
        app.logger.error(f"Options agent returned None for {ticker}")
        return jsonify({"error": "Agent failed to produce recommendation"}), 500

    app.logger.info(
        f"Options agent completed — {ticker} "
        f"strike={result.get('recommended_strike')} "
        f"expiry={result.get('recommended_expiry')} "
        f"confidence={result.get('confidence')}"
    )
    return jsonify(result), 200


@app.route("/resume", methods=["POST"])
def resume():
    """Manually resume trading after a pause."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    risk_state["trading_paused"]     = False
    risk_state["pause_reason"]       = ""
    risk_state["consecutive_losses"] = 0

    send_discord_notification("✅ Trading Resumed", "Manual resume triggered.", 0x00C851)
    app.logger.info("Trading manually resumed")
    return jsonify({"status": "resumed"}), 200


@app.route("/strategy", methods=["POST"])
def set_strategy():
    """Enable or disable a strategy by name (Mando, Fredo, Adrienne)."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception:
        return jsonify({"error": "invalid JSON"}), 400

    name    = data.get("strategy", "")
    enabled = data.get("enabled")

    if name not in strategy_enabled:
        return jsonify({"error": f"unknown strategy '{name}' — valid: {list(strategy_enabled)}"}), 400
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be a boolean"}), 400

    strategy_enabled[name] = enabled
    from persistence import save_state
    save_state()

    action = "enabled" if enabled else "disabled"
    send_discord_notification(
        f"{'✅' if enabled else '⏸️'} Strategy {action.capitalize()}",
        f"**{name}** has been {action}.",
        0x00C851 if enabled else 0xFF8800,
    )
    app.logger.info(f"Strategy {name} {action}")
    return jsonify({"status": "ok", "strategy": name, "enabled": enabled}), 200


@app.route("/status", methods=["GET"])
def status():
    """Return current risk state."""
    return jsonify({
        "trading_paused":     risk_state["trading_paused"],
        "pause_reason":       risk_state["pause_reason"],
        "daily_loss":         risk_state["daily_loss"],
        "consecutive_losses": risk_state["consecutive_losses"],
        "daily_loss_limit":   DAILY_LOSS_LIMIT,
        "consecutive_limit":  CONSECUTIVE_LOSS_LIMIT,
        "last_reset":         str(risk_state["last_reset"]),
        "strategy_enabled":   dict(strategy_enabled),
    }), 200


@app.route("/briefing", methods=["GET"])
def briefing():
    """Manually trigger the morning briefing."""
    send_morning_briefing()
    return jsonify({"status": "ok"}), 200


@app.route("/session/config", methods=["GET"])
def get_session_config():
    """Return current Andres session configuration."""
    if not session_config:
        return jsonify({"status": "not_configured", "message": "Andres has not run yet today"}), 200
    return jsonify(session_config), 200


@app.route("/session/config", methods=["POST"])
def trigger_andres():
    """Manually trigger Andres to run and configure the session."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401
    config = andres.run()
    if config is None:
        return jsonify({"error": "Andres run failed or skipped"}), 500
    return jsonify(config), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


# ─────────────────────────────────────────────
# STARTUP
# Called by gunicorn's post_fork hook and by __main__ for dev.
# ─────────────────────────────────────────────

def startup():
    """Restore persisted state, reconcile open orders, and start background services."""
    init_db()
    load_persisted_state()
    reconcile_open_orders()
    load_todays_session()
    start_tradovate_ws()
    if not scheduler.running:
        scheduler.start()


if __name__ == "__main__":
    startup()
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

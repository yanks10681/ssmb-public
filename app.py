import os
import json
import logging
import secrets
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

import base64
from flask import Flask, request, jsonify, send_from_directory, Response, session, redirect

from config import (
    ET, WEBHOOK_SECRET, TRADOVATE_INSTRUMENTS,
    ENABLE_IP_WHITELIST, TRADINGVIEW_IPS,
    RATE_LIMIT, RATE_LIMIT_WINDOW,
    DAILY_LOSS_LIMIT, CONSECUTIVE_LOSS_LIMIT,
    SIGNAL_COMMENTARY,
)
from state import risk_state, _open_orders, regime_state, strategy_enabled, session_config, news_state, _adrienne_positions
from discord import format_discord_embed, send_to_discord, send_discord_notification
from discord import parse_signal_time
from risk import check_risk, record_win, record_loss
from orders import forward_to_tradovate, start_tradovate_ws
from scheduler import scheduler, send_morning_briefing, start_scheduler
from persistence import load_persisted_state, reconcile_open_orders
from db import init_db, insert_regime_event, get_recent_news_events, get_news_event_stats, get_latest_cynthia_briefing, get_latest_session, get_trades_for_date, get_recent_eod_sessions
from options_agent import run_options_agent
from andres import load_todays_session
import andres
import cynthia
import mila
import eod_agent
import nieves
from tradovate_ws import tradovate_ws

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", secrets.token_hex(32))
app.config["PERMANENT_SESSION_LIFETIME"] = 8 * 3600

from auth import auth_bp, bootstrap_owner
app.register_blueprint(auth_bp)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

_bar_agg = None  # BarAggregator instance — set by _init_signal_engines() at startup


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


def _direction_aligned(side: str, bias: str) -> bool:
    """Return True if trade direction matches Morning Agent bias (required for EXT-2/EXT-3)."""
    side = side.upper()
    return (bias == "Bullish" and side == "BUY") or (bias == "Bearish" and side == "SELL")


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

@app.route("/maintenance")
def maintenance():
    return send_from_directory("maintenance", "index.html")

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
    mode_field        = data.get("mode", "")

    if option_type_field:
        strategy = "Adrienne"
    elif mode_field == "second_day":
        strategy = "SecondDay"
    elif str(interval_field) == "5":
        strategy = "Mando"
    else:
        strategy = "Fredo"

    # EXT-3: bypass opening range filter when Gap and Go is enabled for this session
    gap_and_go = bool(session_config.get("gap_and_go_enabled")) and strategy in ("Mando", "Fredo")

    signal_time = parse_signal_time(data.get("time"))
    ok, block_reason = check_risk(signal_time, ticker=data.get("ticker", ""), skip_opening_range=gap_and_go)

    if ok and not strategy_enabled.get(strategy, True):
        ok = False
        block_reason = f"{strategy} strategy is disabled"

    # EXT-2: Second Day requires direction alignment with Morning Agent bias
    if ok and strategy == "SecondDay":
        cynthia_bias = session_config.get("cynthia_bias", "")
        if not _direction_aligned(data.get("side", ""), cynthia_bias):
            ok = False
            block_reason = f"Second Day: direction mismatch (signal={data.get('side')}, bias={cynthia_bias})"

    # EXT-3: Gap and Go requires direction alignment with Morning Agent bias
    if ok and gap_and_go:
        cynthia_bias = session_config.get("cynthia_bias", "")
        if not _direction_aligned(data.get("side", ""), cynthia_bias):
            ok = False
            block_reason = f"Gap and Go: direction mismatch (signal={data.get('side')}, bias={cynthia_bias})"

    embed = format_discord_embed(data, blocked=not ok, block_reason=block_reason)
    send_to_discord(embed, interval=data.get("interval", "30"), option_type=data.get("option_type", ""))

    if not ok:
        app.logger.warning(f"Signal blocked: {block_reason}")
        return jsonify({"status": "blocked", "reason": block_reason}), 200

    if not data.get("option_type"):
        forward_to_tradovate(data)
        if SIGNAL_COMMENTARY:
            from signal_agent import run_signal_commentary
            run_signal_commentary(data, {
                "daily_loss":       risk_state.get("daily_loss", 0),
                "consec_losses":    risk_state.get("consecutive_losses", 0),
                "paused":           risk_state.get("paused", False),
            })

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

        # Notify Nieves — may tighten loss limit if regime opposes daily bias
        daily_bias = regime_state.get("daily_bias") or session_config.get("cynthia_bias")
        nieves.notify_regime_flip(bias, score, daily_bias)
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


@app.route("/risk/reset-daily", methods=["POST"])
def reset_daily():
    """Reset daily loss counter and clear any pause. Use for testing or manual override."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    prev_loss = risk_state.get("daily_loss", 0.0)
    risk_state["daily_loss"]         = 0.0
    risk_state["trading_paused"]     = False
    risk_state["pause_reason"]       = ""
    risk_state["consecutive_losses"] = 0

    send_discord_notification(
        "🔄 Daily Risk Reset",
        f"Daily loss counter reset from ${abs(prev_loss):.2f} to $0. Trading unpaused.",
        0xFF8C00,
    )
    app.logger.info(f"Daily risk reset — prev loss: ${prev_loss:.2f}")
    return jsonify({"status": "reset", "prev_daily_loss": prev_loss}), 200


@app.route("/risk/set-limit", methods=["POST"])
def set_daily_limit():
    """Override the daily loss limit mid-session."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401

    body = request.get_json(silent=True, force=True) or {}
    new_limit = body.get("limit")
    if new_limit is None or not isinstance(new_limit, (int, float)) or new_limit <= 0:
        return jsonify({"error": "provide a positive numeric 'limit'"}), 400

    prev_limit = risk_state.get("daily_loss_limit", DAILY_LOSS_LIMIT)
    risk_state["daily_loss_limit"] = float(new_limit)

    send_discord_notification(
        "⚙️ Daily Loss Limit Updated",
        f"Limit changed from ${prev_limit:.0f} to ${new_limit:.0f}.",
        0xFF8C00,
    )
    app.logger.info(f"Daily loss limit updated: ${prev_limit:.0f} → ${new_limit:.0f}")
    return jsonify({"status": "updated", "prev_limit": prev_limit, "new_limit": float(new_limit)}), 200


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


@app.route("/lucas", methods=["POST"])
def lucas_prompt():
    """Lucas — Administrative Intelligence Agent chat endpoint. Requires auth if FLASK_SECRET_KEY set."""
    if err := _dashboard_auth():
        return err

    try:
        data = request.get_json(force=True)
        if not data:
            raise ValueError("Empty body")
    except Exception:
        return jsonify({"error": "invalid JSON"}), 400

    prompt     = str(data.get("prompt", "")).strip()
    session_id = str(data.get("session_id", "default"))

    if not prompt:
        return jsonify({"error": "prompt required"}), 400
    if len(prompt) > 2000:
        return jsonify({"error": "prompt too long (max 2000 chars)"}), 400

    user_role = session.get("role", "owner")  # default owner for legacy/unauthenticated installs
    from lucas import handle_prompt
    result = handle_prompt(prompt, session_id, role=user_role)
    return jsonify(result), 200


@app.route("/status", methods=["GET"])
def status():
    """Full system state for the Conde Dashboard (polled every 5s). Requires auth if FLASK_SECRET_KEY set."""
    if err := _dashboard_auth():
        return err
    now_et    = datetime.now(tz=ET)
    today_str = now_et.strftime("%Y-%m-%d")

    # ── trade counters ──────────────────────────────────────────────────
    today_trades  = get_trades_for_date(today_str)
    closed_trades = [t for t in today_trades if t.get("exit_reason")]
    fills_today   = len(today_trades)
    wins_today    = sum(1 for t in closed_trades if t.get("pnl", 0) > 0)
    losses_today  = sum(1 for t in closed_trades if t.get("pnl", 0) <= 0)
    session_pnl   = sum(t.get("pnl", 0) for t in closed_trades)

    # ── Cynthia ─────────────────────────────────────────────────────────
    briefing     = get_latest_cynthia_briefing(today_str) or get_latest_cynthia_briefing()
    briefing_pl  = briefing.get("payload", {}) if briefing else {}
    cynthia_status = "active" if briefing and briefing.get("briefing_date") == today_str else "idle"

    # ── Andres ──────────────────────────────────────────────────────────
    session      = get_latest_session(today_str) or get_latest_session()
    instr        = session.get("instruments", {}) if session else {}
    andres_status = "active" if session and session.get("session_date") == today_str else "idle"

    # ── Nieves ──────────────────────────────────────────────────────────
    daily_loss  = risk_state.get("daily_loss", 0.0)
    consec      = risk_state.get("consecutive_losses", 0)
    limit       = risk_state.get("daily_loss_limit", DAILY_LOSS_LIMIT)
    paused      = risk_state.get("trading_paused", False)
    if paused:
        nieves_status = "tripped"
        circuit_status = "TRIPPED"
    elif nieves.is_locked():
        nieves_status = "tripped"
        circuit_status = "TRIPPED"
    elif daily_loss >= limit * 0.75:
        nieves_status = "watching"
        circuit_status = "WARNING"
    else:
        nieves_status = "watching"
        circuit_status = "GREEN"

    # ── Mila ────────────────────────────────────────────────────────────
    suppress_all  = news_state.get("suppress_all", False)
    suppressed    = news_state.get("suppress_instruments", {})
    mila_dormant  = not (os.getenv("FINNHUB_API_KEY") or os.getenv("MARKETAUX_API_KEY"))
    mila_status   = "idle" if mila_dormant else ("suppressing" if suppress_all or suppressed else "active")

    # ── Mando (5m intraday) ─────────────────────────────────────────────
    mando_trades  = [t for t in today_trades if t.get("interval") == "5"]
    mando_pnl     = sum(t.get("pnl", 0) for t in mando_trades if t.get("exit_reason"))
    mando_wins    = sum(1 for t in mando_trades if t.get("pnl", 0) > 0 and t.get("exit_reason"))
    mando_status  = "trading" if not paused and strategy_enabled.get("Mando") else "idle"

    # ── Fredo (30m swing) ───────────────────────────────────────────────
    fredo_trades  = [t for t in today_trades if t.get("interval") != "5" and not t.get("option_type")]
    fredo_pnl     = sum(t.get("pnl", 0) for t in fredo_trades if t.get("exit_reason"))
    fredo_status  = "waiting" if not paused and strategy_enabled.get("Fredo") else "idle"

    # ── Adrienne (options) ──────────────────────────────────────────────
    from state import _adrienne_positions
    adrienne_status = "active" if _adrienne_positions else "idle"
    adrienne_pos    = list(_adrienne_positions.keys())

    # ── Cathy ───────────────────────────────────────────────────────────
    recent_sessions = get_recent_eod_sessions(days=1)
    last_eod        = recent_sessions[0] if recent_sessions else None
    ran_today       = last_eod and last_eod.get("session_date") == today_str
    after_eod       = now_et.hour > 15 or (now_et.hour == 15 and now_et.minute >= 35)
    cathy_status    = "idle" if ran_today else ("running" if after_eod else "idle")

    # ── Amauri (infrastructure) ─────────────────────────────────────────
    ws_connected  = tradovate_ws.connected and tradovate_ws.authenticated
    market_hours  = (now_et.weekday() < 5) and (
        (now_et.hour == 9 and now_et.minute >= 25) or
        (10 <= now_et.hour < 16)
    )
    amauri_status = "degraded" if not ws_connected and market_hours else ("active" if ws_connected else "idle")
    from econ_calendar import fetch_economic_calendar
    econ_today    = [e for e in fetch_economic_calendar() if e["time"].date() == now_et.date()]

    # ── session P&L strings ─────────────────────────────────────────────
    def _fmt_pnl(val: float) -> str:
        return f"+${val:.2f}" if val >= 0 else f"-${abs(val):.2f}"

    return jsonify({
        "session": {
            "session_pnl":     _fmt_pnl(session_pnl),
            "daily_loss":      _fmt_pnl(-abs(daily_loss)) if daily_loss else "$0.00",
            "daily_limit":     f"-${limit:.0f}",
            "circuit_status":  circuit_status,
            "consec_losses":   f"{consec} / {CONSECUTIVE_LOSS_LIMIT}",
            "regime":          regime_state.get("intraday_bias") or regime_state.get("daily_bias") or "—",
            "session_state":   "PAUSED" if paused else "LIVE",
            "timestamp":       now_et.strftime("%H:%M:%S ET"),
        },
        "agents": {
            "cynthia": {
                "status":     cynthia_status,
                "bias":       briefing_pl.get("bias") or session_config.get("cynthia_bias") or "—",
                "confidence": f"{briefing_pl.get('confidence', '—')}%" if briefing_pl.get("confidence") else "—",
                "regime":     briefing_pl.get("regime") or regime_state.get("daily_bias") or "—",
                "tone":       briefing_pl.get("tone") or "—",
            },
            "andres": {
                "status":       andres_status,
                "mnq":          str(instr.get("MNQ1!", {}).get("qty", "—")) + "ct" if instr.get("MNQ1!") else "—",
                "mym":          str(instr.get("MYM1!", {}).get("qty", "—")) + "ct" if instr.get("MYM1!") else "—",
                "stop_mode":    session_config.get("stop_mode") or "—",
                "session_bias": session_config.get("cynthia_bias") or "—",
                "size_mode":    session_config.get("size_mode") or "—",
            },
            "nieves": {
                "status":       nieves_status,
                "daily_loss":   _fmt_pnl(-abs(daily_loss)) if daily_loss else "$0.00",
                "limit":        f"-${limit:.0f}",
                "consec":       f"{consec} / {CONSECUTIVE_LOSS_LIMIT}",
                "status_label": circuit_status,
                "regime_tightened": nieves._regime_tightened,
            },
            "mando": {
                "status":      mando_status,
                "instrument":  "MNQ/MYM",
                "signals":     str(len(mando_trades)),
                "wins":        str(mando_wins),
                "pnl":         _fmt_pnl(mando_pnl),
            },
            "fredo": {
                "status":      fredo_status,
                "instrument":  "MES/MYM",
                "signals":     str(len(fredo_trades)),
                "setup":       "Active" if fredo_trades else "Waiting",
                "pnl":         _fmt_pnl(fredo_pnl),
            },
            "adrienne": {
                "status":      adrienne_status,
                "instrument":  ", ".join(adrienne_pos) if adrienne_pos else "—",
                "regime":      regime_state.get("daily_bias") or "—",
                "last_trade":  last_eod.get("trade_date") if last_eod else "—",
                "positions":   len(adrienne_pos),
            },
            "cathy": {
                "status":      cathy_status,
                "last_run":    last_eod.get("trade_date") if last_eod else "—",
                "grade":       last_eod.get("grade") if last_eod else "—",
                "health":      "OK",
            },
            "lucas": {
                "status":    "active",
                "interface": "dashboard + discord",
            },
            "mila": {
                "status":      mila_status,
                "suppress_all": str(suppress_all),
                "suppressed":  ", ".join(suppressed.keys()) if suppressed else "none",
                "tightened":   ", ".join(news_state.get("tighten_instruments", {}).keys()) or "none",
                "marketaux_quota": f"{__import__('news_sources').marketaux_quota_used()}/day" if os.getenv("MARKETAUX_API_KEY") else "disabled",
            },
            "amauri": {
                "status":      amauri_status,
                "econ":        f"{len(econ_today)} events today",
                "ws":          "Connected" if ws_connected else "Disconnected",
                "rollover":    "—",
                "fills":       str(fills_today),
            },
        },
    }), 200


@app.route("/briefing", methods=["GET"])
def briefing():
    """Manually trigger the morning briefing. Pass ?force=true to run on weekends."""
    force = request.args.get("force", "").lower() == "true"
    threading.Thread(target=cynthia.run, kwargs={"force": force}, daemon=True).start()
    return jsonify({"status": "ok", "force": force}), 200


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
    force = request.get_json(silent=True, force=True) or {}
    config = andres.run(force=force.get("force", False))
    if config is None:
        return jsonify({"error": "Andres run failed or skipped"}), 500
    return jsonify(config), 200


@app.route("/eod/run", methods=["POST"])
def trigger_eod():
    """Manually trigger Cathy's EoD reconciliation. Passes force=True to bypass dedup guard."""
    if not verify_secret():
        return jsonify({"error": "unauthorized"}), 401
    eod_agent.run_eod(force=True)
    return jsonify({"status": "ok"}), 200


@app.route("/eod/session", methods=["GET"])
def get_eod_session_route():
    """Return the most recent EoD session record from SQLite."""
    from db import get_eod_session, get_recent_eod_sessions
    today = datetime.now(tz=ET).strftime("%Y-%m-%d")
    record = get_eod_session(today) or (get_recent_eod_sessions(1) or [None])[0]
    if not record:
        return jsonify({"status": "no_session", "message": "No EoD session on record"}), 200
    return jsonify(record), 200


@app.route("/news-status", methods=["GET"])
def news_status():
    """Return current news suppression state and recent classified events."""
    now      = datetime.now(tz=ET)
    today    = now.strftime("%Y-%m-%d")
    stats    = get_news_event_stats(today)
    instruments = ["MNQ", "MYM", "MES", "MCL", "MGC"]

    suppression = {
        "global": news_state.get("suppress_all", False),
        "global_expiry": news_state.get("suppress_all_expiry"),
        "instruments": {
            inst: news_state["suppress_instruments"].get(inst) or False
            for inst in instruments
        },
    }
    return jsonify({
        "suppression_active": suppression,
        "recent_events":      get_recent_news_events(hours=4),
        "stats":              stats,
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/", methods=["GET"])
def root():
    err = _dashboard_auth()
    if err:
        return err
    return send_from_directory("static/dashboard", "index.html")


# ─────────────────────────────────────────────
# AGENT STREAM
# ─────────────────────────────────────────────

@app.route("/events", methods=["GET"])
def events():
    """Agent stream feed. Requires auth if FLASK_SECRET_KEY set."""
    if err := _dashboard_auth():
        return err
    today_str = datetime.now(tz=ET).strftime("%Y-%m-%d")
    stream    = []

    with __import__("db").get_conn() as conn:

        # Cynthia briefings
        for row in conn.execute(
            "SELECT * FROM cynthia_briefings WHERE briefing_date = ? ORDER BY created_at DESC",
            (today_str,),
        ).fetchall():
            r    = dict(row)
            conf = f" — {r['confidence']:.0f}% confidence" if r.get("confidence") else ""
            try:
                payload = json.loads(r.get("payload_json") or "{}")
            except Exception:
                payload = {}
            detail = {
                "bias":                r.get("bias"),
                "confidence":          r.get("confidence"),
                "size_recommendation": r.get("size_recommendation"),
                "regime":              r.get("regime"),
                "vix":                 r.get("vix_level"),
                "claude_read":         payload.get("claude_read"),
                "risk_alerts":         payload.get("risk_alerts") or None,
                "session1_guidance":   payload.get("session1_guidance"),
                "session2_guidance":   payload.get("session2_guidance"),
            }
            stream.append({
                "time":    r["created_at"],
                "agent":   "cynthia",
                "event":   "briefing_sent",
                "summary": f"Morning briefing: {r['bias'] or '—'}{conf}",
                "detail":  {k: v for k, v in detail.items() if v is not None},
            })

        # Andres session configs
        for row in conn.execute(
            "SELECT * FROM sessions WHERE session_date = ? ORDER BY configured_at DESC",
            (today_str,),
        ).fetchall():
            r        = dict(row)
            fallback = f" (fallback: {r['fallback_reason']})" if r.get("fallback_mode") else ""
            detail   = {
                "cynthia_bias":        r.get("cynthia_bias"),
                "cynthia_confidence":  r.get("cynthia_confidence"),
                "regime":              r.get("regime"),
                "vix":                 r.get("vix_level"),
                "size_mode":           r.get("size_mode"),
                "daily_loss_limit":    r.get("daily_loss_limit"),
                "runner":              bool(r.get("runner_enabled")),
                "second_day_mode":     bool(r.get("second_day_mode")),
                "gap_and_go":          bool(r.get("gap_and_go_enabled")),
                "fallback_reason":     r.get("fallback_reason"),
                "notes":               r.get("andres_notes"),
                "instruments":         r.get("instruments_json"),
                "strategies":          r.get("strategies_json"),
            }
            stream.append({
                "time":    r["configured_at"],
                "agent":   "andres",
                "event":   "session_configured",
                "summary": f"Session configured — {r['size_mode']} size, bias {r.get('cynthia_bias') or '—'}{fallback}",
                "detail":  {k: v for k, v in detail.items() if v is not None},
            })

        # Trade entries and exits
        for row in conn.execute(
            "SELECT * FROM trade_log WHERE trade_date = ? ORDER BY entry_time DESC",
            (today_str,),
        ).fetchall():
            r        = dict(row)
            strategy = r.get("strategy", "")
            agent    = "mando" if strategy == "5m" else ("adrienne" if r.get("signal_extras_json", "").find("option_type") > -1 else "fredo")
            instr    = r.get("instrument", "")
            side     = r.get("direction", "")
            if r.get("entry_time"):
                entry_detail = {
                    "instrument":  instr,
                    "direction":   side,
                    "entry_price": r.get("entry_price"),
                    "contracts":   r.get("contracts"),
                    "size_mode":   r.get("size_mode"),
                    "adx":         r.get("adx"),
                    "atr":         r.get("atr"),
                    "vwap":        r.get("vwap"),
                    "fast_ema":    r.get("fast_ema"),
                    "slow_ema":    r.get("slow_ema"),
                    "runner":      True if r.get("is_runner")      else None,
                    "second_day":  True if r.get("is_second_day")  else None,
                    "gap_and_go":  True if r.get("is_gap_and_go")  else None,
                }
                stream.append({
                    "time":    r["entry_time"],
                    "agent":   agent,
                    "event":   "trade_entry",
                    "summary": f"Entry: {instr} {side} @ {r.get('entry_price', '—')} ({r.get('contracts', '—')}ct)",
                    "detail":  {k: v for k, v in entry_detail.items() if v is not None},
                })
            if r.get("exit_time") and r.get("exit_reason"):
                pnl     = r.get("pnl", 0) or 0
                pnl_str = f"+${pnl:.2f}" if pnl >= 0 else f"-${abs(pnl):.2f}"
                exit_detail = {
                    "exit_reason": r["exit_reason"],
                    "exit_price":  r.get("exit_price"),
                    "entry_price": r.get("entry_price"),
                    "contracts":   r.get("contracts"),
                    "pnl":         pnl,
                }
                stream.append({
                    "time":    r["exit_time"],
                    "agent":   agent,
                    "event":   "win" if pnl > 0 else "loss",
                    "summary": f"Exit: {instr} {r['exit_reason']} — {pnl_str}",
                    "detail":  {k: v for k, v in exit_detail.items() if v is not None},
                })

        # Nieves events
        for row in conn.execute(
            "SELECT * FROM nieves_events WHERE triggered_at >= ? ORDER BY triggered_at DESC",
            (today_str,),
        ).fetchall():
            r      = dict(row)
            detail = {
                "trigger_type":     r["trigger_type"],
                "pnl":              r.get("pnl_at_trigger"),
                "tradovate_pnl":    r.get("tradovate_pnl"),
                "tradier_pnl":      r.get("tradier_pnl"),
                "positions_closed": r.get("positions_closed"),
                "closure_status":   r.get("closure_status"),
                "unconfirmed":      r.get("unconfirmed_count") or None,
                "duration_ms":      r.get("duration_ms"),
            }
            stream.append({
                "time":    r["triggered_at"],
                "agent":   "nieves",
                "event":   "shutdown",
                "summary": f"Shutdown: {r['trigger_type']} — P&L ${r.get('pnl_at_trigger', 0):.2f}",
                "detail":  {k: v for k, v in detail.items() if v is not None},
            })

        # Mila news events — high/critical always shown; medium shown when action was taken
        for row in conn.execute(
            "SELECT * FROM news_events "
            "WHERE ingested_at >= ? AND ("
            "  LOWER(severity) IN ('high','critical') OR "
            "  (LOWER(severity) = 'medium' AND recommended_action IN ('suppress_all','suppress_affected','tighten_stops'))"
            ") ORDER BY ingested_at DESC LIMIT 50",
            (today_str,),
        ).fetchall():
            r      = dict(row)
            action = r.get("recommended_action") or "flagged"
            detail = {
                "severity":           r["severity"],
                "source":             r.get("source"),
                "direction_bias":     r.get("direction_bias"),
                "confidence":         r.get("confidence"),
                "instruments":        r.get("affected_instruments"),
                "recommended_action": r.get("recommended_action"),
                "suppress_minutes":   r.get("suppress_duration_minutes") or None,
                "risk_action":        r.get("risk_action_taken"),
                "summary":            r.get("summary"),
                "reasoning":          r.get("reasoning"),
            }
            stream.append({
                "time":    r["ingested_at"],
                "agent":   "mila",
                "event":   "news_alert",
                "summary": f"[{r['severity']}] {r['headline'][:80]} — {action}",
                "detail":  {k: v for k, v in detail.items() if v is not None},
            })

        # Mila social events — medium+ intensity
        for row in conn.execute(
            "SELECT * FROM social_sentiment "
            "WHERE timestamp >= ? AND intensity IN ('medium','high') "
            "ORDER BY timestamp DESC LIMIT 30",
            (today_str,),
        ).fetchall():
            r      = dict(row)
            detail = {
                "source":           r.get("source"),
                "ticker":           r.get("ticker"),
                "instrument":       r.get("instrument"),
                "sentiment":        r.get("sentiment"),
                "sentiment_ratio":  r.get("sentiment_ratio"),
                "intensity":        r.get("intensity"),
                "raw_metrics":      r.get("raw_metrics"),
            }
            stream.append({
                "time":    r["timestamp"],
                "agent":   "mila",
                "event":   "social_signal",
                "summary": r.get("headline", "Social signal")[:100],
                "detail":  {k: v for k, v in detail.items() if v is not None},
            })

    # Adrienne — in-memory positions (not persisted to trade_log)
    for ticker, meta in _adrienne_positions.items():
        if meta.get("entered_at", "").startswith(today_str):
            strike     = meta.get("strike")
            expiry     = meta.get("expiry") or "—"
            dte        = meta.get("dte")
            iv_rank    = meta.get("iv_rank")
            delta      = meta.get("delta")
            iv         = meta.get("iv")
            confidence = meta.get("confidence")
            spot       = meta.get("spot")
            opt_type   = meta.get("option_type", "—")

            parts = [f"{ticker} {opt_type}"]
            if strike:  parts.append(f"${strike} strike")
            if expiry:  parts.append(f"exp {expiry}")
            if dte:     parts.append(f"{dte}DTE")
            if spot:    parts.append(f"spot ${spot:.2f}" if isinstance(spot, float) else f"spot ${spot}")
            if delta:   parts.append(f"Δ {delta:.2f}" if isinstance(delta, float) else f"Δ {delta}")
            if iv_rank: parts.append(f"IVR {iv_rank:.0f}" if isinstance(iv_rank, float) else f"IVR {iv_rank}")
            if iv:      parts.append(f"IV {iv:.1f}%" if isinstance(iv, float) else f"IV {iv}%")
            if confidence: parts.append(f"conf {confidence}")

            stream.append({
                "time":    meta["entered_at"],
                "agent":   "adrienne",
                "event":   "trade_entry",
                "summary": " | ".join(parts),
                "detail":  meta,
            })

    stream.sort(key=lambda e: e["time"], reverse=True)

    return jsonify(stream[:200]), 200


@app.route("/trades", methods=["GET"])
def trades():
    """Per-agent trade data for the Mando / Fredo / Adrienne tabs."""
    agent     = request.args.get("agent", "").lower()
    today_str = datetime.now(tz=ET).strftime("%Y-%m-%d")

    if agent == "adrienne":
        result = []
        for ticker, meta in _adrienne_positions.items():
            if meta.get("entered_at", "").startswith(today_str):
                result.append({"ticker": ticker, **meta})
        result.sort(key=lambda x: x.get("entered_at", ""), reverse=True)
        return jsonify(result), 200

    strategy_filter = "5m" if agent == "mando" else "30m"
    rows = get_trades_for_date(today_str)
    filtered = [r for r in rows if r.get("strategy") == strategy_filter]
    filtered.sort(key=lambda r: r.get("entry_time") or "", reverse=True)
    return jsonify(filtered), 200


# ─────────────────────────────────────────────
# SIGNAL NOTIFICATIONS (Phase 2b)
# ─────────────────────────────────────────────

@app.route("/signal-notifications", methods=["GET"])
def get_signal_notifications():
    if err := _dashboard_auth():
        return err
    from signal_bus import get_pending
    return jsonify(get_pending()), 200


@app.route("/signal-notifications/<nid>/dismiss", methods=["POST"])
def dismiss_signal_notification(nid):
    if err := _dashboard_auth():
        return err
    from signal_bus import dismiss
    return jsonify({"ok": dismiss(nid)}), 200


@app.route("/signal-notifications/dismiss-all", methods=["POST"])
def dismiss_all_signal_notifications():
    if err := _dashboard_auth():
        return err
    from signal_bus import dismiss_all
    dismiss_all()
    return jsonify({"ok": True}), 200


@app.route("/signal-notifications/test", methods=["POST"])
def test_signal_notification():
    """Fire a synthetic signal notification for UI testing."""
    if err := _dashboard_auth():
        return err
    import random
    from signal_bus import push
    source = request.json.get("source", "mando") if request.is_json else "mando"
    side   = request.json.get("side",   "BUY")   if request.is_json else "BUY"
    ticker = request.json.get("ticker", "MNQ1!") if request.is_json else "MNQ1!"
    entry  = float(request.json.get("entry", 21350.0)) if request.is_json else 21350.0
    atr    = round(entry * 0.0015, 2)
    nid = push({
        "ticker":          ticker,
        "side":            side,
        "interval":        "5" if source == "mando" else "30",
        "entry":           entry,
        "stop":            round(entry - atr, 2) if side == "BUY" else round(entry + atr, 2),
        "target1":         round(entry + atr * 0.75, 2) if side == "BUY" else round(entry - atr * 1.5, 2),
        "target2":         round(entry + atr * 1.50, 2) if side == "BUY" else round(entry - atr * 2.5, 2),
        "signal_strength": random.randint(3, 4),
        "key_level":       random.choice(["Prev Day High", "VWAP", ""]),
        "adx":             round(random.uniform(22, 38), 1),
        "atr":             atr,
    }, source)
    return jsonify({"ok": True, "id": nid}), 200


# ─────────────────────────────────────────────
# DASHBOARD
# ─────────────────────────────────────────────

def _dashboard_auth():
    """Gate dashboard access. Uses session auth when FLASK_SECRET_KEY is set; falls back to Basic Auth."""
    import time as _time
    if os.getenv("FLASK_SECRET_KEY"):
        # Session-based auth (invite + 2FA flow)
        if session.get("auth_step") == "authenticated":
            if _time.time() - session.get("login_time", 0) <= 8 * 3600:
                return None  # authenticated
        # XHR / API → 401 JSON
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
            return jsonify({"error": "Authentication required"}), 401
        return redirect("/auth/login")

    # Legacy Basic Auth fallback (no FLASK_SECRET_KEY set)
    password = os.getenv("DASHBOARD_PASSWORD")
    if not password:
        return None  # auth disabled
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        try:
            user, pwd = base64.b64decode(auth[6:]).decode().split(":", 1)
            if pwd == password and user == os.getenv("DASHBOARD_USER", "conde"):
                return None
        except Exception:
            pass
    return Response(
        "Authentication required.",
        401,
        {"WWW-Authenticate": 'Basic realm="SSMB Dashboard"'},
    )


@app.route("/dashboard", methods=["GET"])
@app.route("/dashboard/", methods=["GET"])
def dashboard_index():
    from flask import redirect
    return redirect("/", code=301)


@app.route("/assets/<path:filename>", methods=["GET"])
def dashboard_assets(filename):
    return send_from_directory("static/dashboard/assets", filename)


# ─────────────────────────────────────────────
# STARTUP
# Called by gunicorn's post_fork hook and by __main__ for dev.
# ─────────────────────────────────────────────

def startup():
    """Restore persisted state, reconcile open orders, and start background services."""
    init_db()
    bootstrap_owner()
    load_persisted_state()
    reconcile_open_orders()
    eod_agent.run_restart_recon()
    load_todays_session()
    start_tradovate_ws()
    mila.start()
    start_scheduler()
    _init_signal_engines()


def _init_signal_engines():
    """Attach Mando and Fredo engines to a shared BarAggregator.
    The aggregator receives no data until a market data feed is connected (Phase 3).
    """
    global _bar_agg
    from bar_aggregator import BarAggregator
    from intraday_5m import MandoEngine
    from swing_30m import FredoEngine
    from signal_bus import push

    _bar_agg = BarAggregator()
    MandoEngine("MNQ1!", on_signal=lambda p: push(p, "mando")).attach(_bar_agg)
    FredoEngine("MES1!", on_signal=lambda p: push(p, "fredo")).attach(_bar_agg)
    log.info("Signal engines attached to BarAggregator (awaiting market data feed)")


if __name__ == "__main__":
    startup()
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

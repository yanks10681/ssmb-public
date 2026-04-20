import json
import logging
import math
import os
import threading
import time

import anthropic
import requests

from datetime import datetime

import options_data
import tradier
from config import (
    ET, ADRIENNE_EXECUTE, ADRIENNE_QTY, ADRIENNE_QTY_MAX,
    ADRIENNE_T1_CLOSE_PCT, ADRIENNE_STOP_PCT,
    ADRIENNE_IV_CRUSH_THR, ADRIENNE_THETA_THR,
)
from state import _adrienne_positions, risk_state

log = logging.getLogger(__name__)

CLAUDE_MODEL            = "claude-sonnet-4-6"
MAX_TOKENS              = 1024
MIN_OPEN_INTEREST       = 500
MIN_DELTA_CALL          = 0.20
MAX_DELTA_CALL          = 0.70
MIN_DELTA_PUT           = -0.70
MAX_DELTA_PUT           = -0.20
MAX_CONTRACTS_IN_PROMPT = 20

DISCORD_OPTIONS_URL = os.environ.get("DISCORD_OPTIONS_URL")

FILL_POLL_INTERVAL  = 60   # seconds between fill status checks
FILL_POLL_MAX_MIN   = 20   # minutes before cancelling unfilled order

_REQUIRED_RESPONSE_KEYS = {
    "recommended_strike", "recommended_expiry", "dte", "delta", "iv",
    "mid", "spread_pct", "open_interest", "rationale", "risk_notes", "confidence",
}


# ─────────────────────────────────────────────
# PUBLIC API
# ─────────────────────────────────────────────

def run_options_agent(payload: dict) -> dict | None:
    """Top-level entry point. Called by the /options-signal Flask endpoint."""
    ticker      = payload.get("ticker", "").upper()
    option_type = payload.get("option_type", "").lower()
    dte_min     = int(payload.get("dte_min", 30))
    dte_max     = int(payload.get("dte_max", 45))

    if ticker not in options_data.SUPPORTED_TICKERS:
        log.error(f"run_options_agent: unsupported ticker {ticker}")
        return None

    log.info(f"Options agent started — {ticker} {option_type.upper()} DTE {dte_min}–{dte_max}")

    snapshot = options_data.get_snapshot(ticker, option_type, dte_min, dte_max)
    if snapshot is None:
        log.warning(f"Options agent: snapshot returned None for {ticker}")
        return None
    if not snapshot.get("chain"):
        log.warning(f"Options agent: empty chain for {ticker} after filtering")
        return None

    filtered_chain = _prepare_chain_for_prompt(snapshot["chain"], option_type)
    if not filtered_chain:
        log.warning(f"Options agent: no contracts survived prompt filter for {ticker}")
        return None

    system_prompt, user_prompt = _build_prompt(payload, snapshot, filtered_chain)

    raw = _call_claude(system_prompt, user_prompt)
    if raw is None:
        return None

    recommendation = _parse_response(raw)
    if recommendation is None:
        return None

    recommendation["ticker"]               = ticker
    recommendation["option_type"]          = option_type.upper()
    recommendation["iv_rank"]              = snapshot.get("iv_rank")
    recommendation["pine_suggested_strike"] = payload.get("suggested_strike")

    # Tag position metadata for Nieves risk weighting and Agent Stream
    _adrienne_positions[ticker] = {
        "iv_rank":          snapshot.get("iv_rank"),
        "delta":            recommendation.get("delta"),
        "option_type":      option_type.upper(),
        "entered_at":       datetime.now(tz=ET).isoformat(),
        "strike":           recommendation.get("recommended_strike"),
        "expiry":           recommendation.get("recommended_expiry"),
        "dte":              recommendation.get("dte"),
        "iv":               recommendation.get("iv"),
        "confidence":       recommendation.get("confidence"),
        "regime":           payload.get("regime"),
        "spot":             snapshot.get("spot"),
        "rationale":        recommendation.get("rationale"),
        "risk_notes":       recommendation.get("risk_notes"),
        "mid":              recommendation.get("mid"),
        "spread_pct":       recommendation.get("spread_pct"),
        "open_interest":    recommendation.get("open_interest"),
    }

    send_options_alert(payload, recommendation, snapshot)

    if ADRIENNE_EXECUTE:
        _execute_option_trade(ticker, option_type, recommendation)

    log.info(
        f"Options agent completed — {ticker} "
        f"strike={recommendation.get('recommended_strike')} "
        f"expiry={recommendation.get('recommended_expiry')} "
        f"confidence={recommendation.get('confidence')}"
    )
    return recommendation


# ─────────────────────────────────────────────
# CHAIN PREP
# ─────────────────────────────────────────────

def _prepare_chain_for_prompt(chain: list, option_type: str) -> list:
    """Filter and truncate chain to the most relevant contracts for the Claude prompt."""
    opt = option_type.lower()

    filtered = [
        c for c in chain
        if c.get("delta") is not None
        and c.get("open_interest", 0) >= MIN_OPEN_INTEREST
        and (
            (opt == "call" and MIN_DELTA_CALL <= c["delta"] <= MAX_DELTA_CALL)
            or
            (opt == "put"  and MIN_DELTA_PUT  <= c["delta"] <= MAX_DELTA_PUT)
        )
    ]

    filtered.sort(key=lambda c: abs(c["delta"] - 0.35))
    return filtered[:MAX_CONTRACTS_IN_PROMPT]


# ─────────────────────────────────────────────
# PROMPT BUILDER
# ─────────────────────────────────────────────

def _build_prompt(payload: dict, snapshot: dict, filtered_chain: list) -> tuple[str, str]:
    system_prompt = """You are an options trading assistant for the SSMB trading system. Your job is to recommend the best strike and expiration for a directional options trade given a momentum signal and live chain data.

You must respond ONLY with a valid JSON object. No preamble, no explanation outside the JSON, no markdown code fences.

The JSON must match this exact schema:
{
  "recommended_strike": <float>,
  "recommended_expiry": "<YYYY-MM-DD>",
  "dte": <int>,
  "delta": <float>,
  "iv": <float>,
  "mid": <float>,
  "spread_pct": <float>,
  "open_interest": <int>,
  "rationale": "<string — 2-3 sentences explaining the selection>",
  "risk_notes": "<string — key risks or cautions for this trade>",
  "confidence": "<high|medium|low>"
}"""

    stars_map  = {4: "★★★★", 3: "★★★", 2: "★★", 1: "★"}
    strength   = int(payload.get("signal_strength", 1))
    stars      = stars_map.get(strength, "★")
    iv_rank    = snapshot.get("iv_rank")
    hv_current = snapshot.get("hv_current")
    hv_mean    = snapshot.get("hv_mean")

    if iv_rank is not None:
        if iv_rank < 30:
            iv_interp = "LOW — premium is cheap, buying is favourable"
        elif iv_rank > 70:
            iv_interp = "HIGH — premium is expensive, consider spreads"
        else:
            iv_interp = "NEUTRAL — premium is fairly priced"
    else:
        iv_interp = "unavailable"

    chain_header = f"{'strike':>8} | {'expiry':>12} | {'dte':>4} | {'delta':>6} | {'iv':>6} | {'mid':>6} | {'spread_pct':>10} | {'OI':>8}"
    chain_rows   = []
    for c in filtered_chain:
        chain_rows.append(
            f"{c['strike']:>8.1f} | {c['expiry']:>12} | {c['dte']:>4} | "
            f"{c['delta']:>6.3f} | {c['iv']:>6.3f} | {c['mid']:>6.2f} | "
            f"{c['spread_pct']:>10.4f} | {c['open_interest']:>8,}"
        )
    chain_table = chain_header + "\n" + "\n".join(chain_rows)

    user_prompt = f"""=== SIGNAL CONTEXT ===
Ticker:          {payload.get('ticker')}
Direction:       {payload.get('option_type', '').upper()} ({payload.get('side')})
Signal Strength: {stars} ({strength}/4)
Entry:           {payload.get('entry')}
Stop:            {payload.get('stop')}
Target 1:        {payload.get('target1')}
Target 2:        {payload.get('target2')}
Vol Regime:      {payload.get('vol_regime')}
Pine Strike:     {payload.get('suggested_strike')} ({payload.get('delta_tier')})
DTE Window:      {payload.get('dte_min')}–{payload.get('dte_max')} days

=== MARKET VOL CONTEXT ===
Spot Price:      {snapshot.get('spot')}
IV Rank:         {f"{iv_rank:.1f}/100 — {iv_interp}" if iv_rank is not None else "unavailable"}
IV Percentile:   {f"{snapshot.get('iv_percentile'):.1f}" if snapshot.get('iv_percentile') is not None else "unavailable"}
HV Current:      {f"{hv_current:.4f}" if hv_current is not None else "unavailable"}
HV Mean:         {f"{hv_mean:.4f}" if hv_mean is not None else "unavailable"}

=== OPTIONS CHAIN ===
{chain_table}

=== INSTRUCTIONS ===
Select the contract that best expresses the directional view given the signal context above.
- Prefer delta 0.35–0.50 for directional trades (reasonable leverage + probability)
- Prefer OI > 1,000 and spread_pct < 5% for liquidity
- If vol regime is Expanding, slightly higher delta (0.45–0.55) is acceptable
- If vol regime is Contracting, prefer closer to 0.35 delta (more defined risk)
- Prefer expirations with highest OI (standard monthly expirations)
- Flag in risk_notes if IV rank > 70 (overpaying for premium)
- Compare your recommendation to Pine's geometric suggestion ({payload.get('suggested_strike')}) and note any meaningful difference in rationale
"""

    return system_prompt, user_prompt


# ─────────────────────────────────────────────
# CLAUDE API
# ─────────────────────────────────────────────

def _call_claude(system_prompt: str, user_prompt: str) -> str | None:
    try:
        client  = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        message = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
        )
        log.debug(f"Claude raw response: {message.content[0].text}")
        return message.content[0].text
    except Exception as e:
        log.error(f"Claude API call failed: {e}")
        return None


# ─────────────────────────────────────────────
# RESPONSE PARSER
# ─────────────────────────────────────────────

def _parse_response(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines   = cleaned.split("\n")
        cleaned = "\n".join(lines[1:-1] if lines[-1] == "```" else lines[1:])

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse Claude response as JSON: {e}\nRaw: {raw}")
        return None

    missing = _REQUIRED_RESPONSE_KEYS - parsed.keys()
    if missing:
        log.warning(f"Claude response missing required keys: {missing}\nRaw: {raw}")
        return None

    return parsed


# ─────────────────────────────────────────────
# DISCORD
# ─────────────────────────────────────────────

def send_options_alert(payload: dict, rec: dict, snapshot: dict) -> bool:
    if not DISCORD_OPTIONS_URL:
        log.warning("DISCORD_WEBHOOK_OPTIONS not set — options alert not sent")
        return False

    confidence      = rec.get("confidence", "medium").lower()
    confidence_emoji = {"high": "✅", "medium": "⚠️", "low": "🔴"}.get(confidence, "⚠️")
    spot            = snapshot.get("spot", 0)
    iv_rank         = rec.get("iv_rank")
    iv_rank_str     = f"{iv_rank:.0f}/100" if iv_rank is not None else "—"
    stars_map       = {4: "★★★★", 3: "★★★", 2: "★★", 1: "★"}
    stars           = stars_map.get(int(payload.get("signal_strength", 1)), "★")
    iv_pct          = rec.get("iv", 0) * 100

    fields = [
        {"name": "Signal Strength", "value": f"{stars} ({payload.get('signal_strength')}/4)",    "inline": True},
        {"name": "Direction",       "value": f"{payload.get('side')} | {payload.get('vol_regime')}", "inline": True},
        {"name": "Underlying",      "value": f"${spot:.2f}",                                     "inline": True},
        {"name": "Strike",          "value": str(rec.get("recommended_strike")),                  "inline": True},
        {"name": "Expiry",          "value": f"{rec.get('recommended_expiry')} ({rec.get('dte')} DTE)", "inline": True},
        {"name": "Delta",           "value": f"{rec.get('delta', 0):.2f}",                        "inline": True},
        {"name": "Mid Price",       "value": f"${rec.get('mid', 0):.2f}",                         "inline": True},
        {"name": "IV",              "value": f"{iv_pct:.1f}%",                                    "inline": True},
        {"name": "IV Rank",         "value": iv_rank_str,                                         "inline": True},
        {"name": "OI",              "value": f"{rec.get('open_interest', 0):,}",                  "inline": True},
        {"name": "Spread",          "value": f"{rec.get('spread_pct', 0) * 100:.1f}%",            "inline": True},
        {"name": "Pine Suggested",  "value": f"{payload.get('suggested_strike')} ({payload.get('delta_tier')})", "inline": True},
        {"name": "Rationale",       "value": rec.get("rationale", "—"),                           "inline": False},
        {"name": "Risk Notes",      "value": rec.get("risk_notes", "—"),                          "inline": False},
        {"name": "Confidence",      "value": f"{confidence_emoji} {confidence.upper()}",          "inline": True},
    ]

    embed = {
        "embeds": [{
            "title":  f"📊 OPTIONS SIGNAL — {rec.get('ticker')} {rec.get('option_type')}",
            "color":  0x00C851 if confidence == "high" else 0xFF8800 if confidence == "medium" else 0xFF4444,
            "fields": fields,
            "footer": {"text": "SSMB • Adrienne"},
        }]
    }

    try:
        resp = requests.post(DISCORD_OPTIONS_URL, json=embed, timeout=5)
        resp.raise_for_status()
        return True
    except requests.RequestException as e:
        log.warning(f"Options Discord alert failed: {e}")
        return False


# ─────────────────────────────────────────────
# EXECUTION
# ─────────────────────────────────────────────

def _compute_qty(delta: float, iv_rank: float) -> int:
    """Scale position size down for speculative (low delta) or expensive (high IV rank) entries."""
    delta_factor = 1.0 if abs(delta) > 0.45 else (0.75 if abs(delta) >= 0.25 else 0.50)
    iv_factor    = 1.0 if iv_rank < 30 else (0.75 if iv_rank <= 60 else 0.50)
    return max(1, min(ADRIENNE_QTY_MAX, round(ADRIENNE_QTY * delta_factor * iv_factor)))


def _delta_thresholds(delta: float) -> tuple[float, float, float]:
    """Return (t1_pct, t2_pct, trail_pct) from entry/current delta."""
    a = abs(delta)
    if a > 0.45:
        return 0.35, 0.80, 0.18   # ATM/ITM — tight targets, tight trail
    elif a >= 0.25:
        return 0.55, 1.20, 0.25   # near-ATM
    else:
        return 0.80, 1.80, 0.35   # OTM — needs more room


def _execute_option_trade(ticker: str, option_type: str, rec: dict) -> None:
    """Place a limit-at-mid buy_to_open order and start a background fill poll."""
    if risk_state.get("paused"):
        log.warning("Adrienne execution: system paused by circuit breaker, skipping order")
        return

    if not os.environ.get("TRADIER_ACCOUNT_ID"):
        log.warning("Adrienne execution: TRADIER_ACCOUNT_ID not set, skipping")
        return

    strike = rec.get("recommended_strike")
    expiry = rec.get("recommended_expiry")
    mid    = rec.get("mid")

    if not all([strike, expiry, mid]):
        log.warning("Adrienne execution: missing strike/expiry/mid in recommendation, skipping")
        return

    option_symbol = tradier.build_occ_symbol(ticker, expiry, option_type, strike)
    limit_price   = round(float(mid), 2)
    qty           = _compute_qty(rec.get("delta", 0.30), rec.get("iv_rank") or 50)

    try:
        order    = tradier.place_option_order(
            option_symbol = option_symbol,
            side          = "buy_to_open",
            qty           = qty,
            order_type    = "limit",
            limit_price   = limit_price,
        )
        order_id = order["id"]

        _adrienne_positions[ticker].update({
            "order_id":      order_id,
            "option_symbol": option_symbol,
            "limit_price":   limit_price,
            "qty":           qty,
            "fill_status":   "pending",
        })

        t = threading.Thread(
            target  = _poll_fill,
            args    = (ticker, order_id, option_symbol, qty),
            daemon  = True,
            name    = f"adrienne-fill-{order_id}",
        )
        t.start()
        log.info(f"Adrienne: order {order_id} placed — {option_symbol} x{qty} @ ${limit_price:.2f}")

    except Exception as e:
        log.error(f"Adrienne execution failed for {ticker}: {e}")
        _adrienne_positions[ticker]["fill_status"] = "order_failed"


def _poll_fill(ticker: str, order_id: int, option_symbol: str, qty: int) -> None:
    """Background thread: poll until filled, terminal status, or timeout then cancel."""
    deadline = time.time() + FILL_POLL_MAX_MIN * 60

    while time.time() < deadline:
        time.sleep(FILL_POLL_INTERVAL)
        try:
            order  = tradier.get_order_status(order_id)
            status = order.get("status", "")

            if status == "filled":
                fill_price = float(order.get("avg_fill_price", 0))
                if ticker in _adrienne_positions:
                    _adrienne_positions[ticker].update({
                        "fill_status":     "filled",
                        "fill_price":      fill_price,
                        "peak_premium":    fill_price,
                        "t1_hit":          False,
                        "remaining_qty":   qty,
                        "trail_active":    False,
                        "trail_pct":       None,
                        "t1_threshold":    None,
                        "t2_threshold":    None,
                        "current_bid":     fill_price,
                        "current_pnl_pct": 0.0,
                        "strategy_stage":  "monitoring",
                        "strategy_note":   None,
                        "strategy_note_at": None,
                    })
                log.info(f"Adrienne: {option_symbol} filled @ ${fill_price:.2f}")
                _send_fill_discord(ticker, option_symbol, qty, fill_price)
                if ADRIENNE_EXECUTE:
                    _start_position_monitor(ticker, option_symbol, qty, fill_price)
                return

            if status in ("canceled", "expired", "rejected"):
                if ticker in _adrienne_positions:
                    _adrienne_positions[ticker]["fill_status"] = status
                log.warning(f"Adrienne: order {order_id} terminal status={status}")
                return

            log.debug(f"Adrienne: order {order_id} status={status}, continuing poll")

        except Exception as e:
            log.error(f"Adrienne: fill poll error for order {order_id}: {e}")

    # Deadline reached — cancel
    log.warning(f"Adrienne: order {order_id} unfilled after {FILL_POLL_MAX_MIN}min, cancelling")
    tradier.cancel_order(order_id)
    if ticker in _adrienne_positions:
        _adrienne_positions[ticker]["fill_status"] = "cancelled_timeout"
    _send_fill_discord(ticker, option_symbol, qty, None, cancelled=True)


def _start_position_monitor(ticker: str, option_symbol: str, qty: int, fill_price: float) -> None:
    pos = _adrienne_positions.get(ticker)
    if not pos:
        return
    entry_delta = pos.get("delta", 0.30)
    t1_pct, t2_pct, trail_pct = _delta_thresholds(entry_delta)
    t1_thresh = round(fill_price * (1 + t1_pct), 2)
    t2_thresh = round(fill_price * (1 + t2_pct), 2)
    pos.update({
        "trail_pct":       trail_pct,
        "t1_threshold":    t1_thresh,
        "t2_threshold":    t2_thresh,
        "strategy_note":   (
            f"T1 ${t1_thresh:.2f} (+{t1_pct*100:.0f}%) | "
            f"T2 ${t2_thresh:.2f} (+{t2_pct*100:.0f}%) | "
            f"Trail {trail_pct*100:.0f}% | Stop -50%"
        ),
        "strategy_note_at": datetime.utcnow().isoformat(),
    })
    t = threading.Thread(
        target=_monitor_position,
        args=(ticker, option_symbol, qty, fill_price),
        daemon=True,
        name=f"adrienne-monitor-{ticker}",
    )
    t.start()
    log.info(f"Adrienne: monitor started for {ticker} — {option_symbol} x{qty} @ ${fill_price:.2f}")


def _monitor_position(ticker: str, option_symbol: str, qty: int, fill_price: float) -> None:
    """Background thread: poll Greeks each cycle and manage exit logic."""
    while True:
        time.sleep(FILL_POLL_INTERVAL)

        pos = _adrienne_positions.get(ticker)
        if not pos or pos.get("fill_status") != "filled":
            return

        quote = tradier.get_option_quote(option_symbol)
        if not quote:
            log.warning(f"Adrienne monitor: quote unavailable for {option_symbol}, skipping cycle")
            continue

        bid           = quote["bid"]
        current_iv    = quote["iv"]
        current_delta = quote["delta"]
        theta         = quote["theta"]

        pos["current_bid"] = bid
        pos["current_pnl_pct"] = ((bid - fill_price) / fill_price * 100) if fill_price else 0.0
        if bid > pos.get("peak_premium", fill_price):
            pos["peak_premium"] = bid

        # ── IV crush exit ──────────────────────────────────────────────────────
        entry_iv = pos.get("iv", 0)
        if entry_iv > 0 and current_iv < entry_iv * ADRIENNE_IV_CRUSH_THR:
            log.info(f"Adrienne: IV crush — {option_symbol} iv={current_iv:.3f} < {entry_iv * ADRIENNE_IV_CRUSH_THR:.3f}")
            _execute_exit(ticker, option_symbol, pos["remaining_qty"], "iv_crush", bid)
            return

        # ── Theta urgency exit ─────────────────────────────────────────────────
        try:
            entered = datetime.fromisoformat(pos["entered_at"])
            days_since_entry = (datetime.now(tz=entered.tzinfo) - entered).days
        except Exception:
            days_since_entry = 0
        dte_remaining  = max(0, pos.get("dte", 0) - days_since_entry)
        theta_exposure = abs(theta) * dte_remaining
        if bid > 0 and theta_exposure > bid * ADRIENNE_THETA_THR:
            log.info(f"Adrienne: theta urgency — {option_symbol} exposure={theta_exposure:.2f} > {bid * ADRIENNE_THETA_THR:.2f}")
            _execute_exit(ticker, option_symbol, pos["remaining_qty"], "theta_decay", bid)
            return

        # ── Hard stop ──────────────────────────────────────────────────────────
        if bid <= fill_price * (1 - ADRIENNE_STOP_PCT):
            log.info(f"Adrienne: stop hit — {option_symbol} bid={bid:.2f} <= {fill_price * (1 - ADRIENNE_STOP_PCT):.2f}")
            _execute_exit(ticker, option_symbol, pos["remaining_qty"], "stop", bid)
            return

        # ── T1 check ───────────────────────────────────────────────────────────
        if not pos["t1_hit"] and bid >= pos["t1_threshold"]:
            t1_qty = max(1, math.floor(pos["qty"] * ADRIENNE_T1_CLOSE_PCT))
            _execute_exit(ticker, option_symbol, t1_qty, "t1", bid)
            pos["t1_hit"]        = True
            pos["remaining_qty"] = pos.get("remaining_qty", qty) - t1_qty
            pos["trail_active"]  = True
            pos["strategy_stage"] = "runner"
            pos["trail_pct"]     = _delta_thresholds(current_delta)[2]
            _update_strategy_note(ticker, pos, current_delta, "T1 hit")
            if pos["remaining_qty"] <= 0:
                return

        # ── T2 + trailing stop (runner) ────────────────────────────────────────
        if pos["t1_hit"]:
            if bid >= pos["t2_threshold"]:
                log.info(f"Adrienne: T2 hit — {option_symbol} bid={bid:.2f}")
                _execute_exit(ticker, option_symbol, pos["remaining_qty"], "t2", bid)
                return

            if pos["trail_active"] and bid <= pos["peak_premium"] * (1 - pos["trail_pct"]):
                log.info(f"Adrienne: trail triggered — {option_symbol} bid={bid:.2f} <= peak={pos['peak_premium']:.2f}*(1-{pos['trail_pct']:.2f})")
                _execute_exit(ticker, option_symbol, pos["remaining_qty"], "trail", bid)
                return

            new_trail = _delta_thresholds(current_delta)[2]
            if new_trail < pos["trail_pct"]:
                old_trail = pos["trail_pct"]
                pos["trail_pct"] = new_trail
                _update_strategy_note(ticker, pos, current_delta, f"Trail tightened {old_trail*100:.0f}%→{new_trail*100:.0f}%")


def _update_strategy_note(ticker: str, pos: dict, current_delta: float, reason: str) -> None:
    trail_pct = pos.get("trail_pct", 0)
    t2        = pos.get("t2_threshold", 0)
    peak      = pos.get("peak_premium", 0)
    pos["strategy_note"] = (
        f"{reason} | T2 ${t2:.2f} | Trail {trail_pct*100:.0f}% from peak ${peak:.2f} | δ={current_delta:.2f}"
    )
    pos["strategy_note_at"] = datetime.utcnow().isoformat()
    try:
        from persistence import save_state
        save_state()
    except Exception as e:
        log.warning(f"Adrienne: save_state failed after strategy update: {e}")


def _execute_exit(ticker: str, option_symbol: str, qty: int, reason: str, bid: float) -> None:
    try:
        tradier.place_option_order(
            option_symbol=option_symbol,
            side="sell_to_close",
            qty=qty,
            order_type="limit",
            limit_price=round(bid, 2),
        )
    except Exception as e:
        log.error(f"Adrienne {reason} exit failed for {option_symbol}: {e}")
        return

    pos        = _adrienne_positions.get(ticker, {})
    fp         = pos.get("fill_price", 0)
    pnl_pct    = ((bid - fp) / fp * 100) if fp else 0
    entry_delta = pos.get("delta", 0)
    _post_exit_embed(ticker, option_symbol, qty, reason, bid, fp, pnl_pct, entry_delta)
    log.info(f"Adrienne: {reason} exit — {option_symbol} x{qty} @ ${bid:.2f} ({pnl_pct:+.0f}%)")

    if reason in ("stop", "t2", "trail", "iv_crush", "theta_decay") or pos.get("remaining_qty", 0) <= 0:
        _adrienne_positions.pop(ticker, None)
        try:
            from persistence import save_state
            save_state()
        except Exception as e:
            log.warning(f"Adrienne: save_state failed after exit: {e}")


def _post_exit_embed(
    ticker: str, option_symbol: str, qty: int, reason: str,
    exit_price: float, entry_price: float, pnl_pct: float, delta: float,
) -> None:
    if not DISCORD_OPTIONS_URL:
        return

    reason_emoji = {
        "t1":          "🎯 T1",
        "t2":          "🎯 T2",
        "trail":       "📉 TRAIL",
        "stop":        "🛑 STOP",
        "iv_crush":    "💨 IV CRUSH",
        "theta_decay": "⏳ THETA DECAY",
    }.get(reason, reason.upper())

    color = 0x00C851 if pnl_pct >= 0 else 0xFF4444
    embed = {
        "embeds": [{
            "title":  f"{reason_emoji} — {ticker}",
            "color":  color,
            "fields": [
                {"name": "Symbol",   "value": option_symbol,               "inline": True},
                {"name": "Qty",      "value": str(qty),                    "inline": True},
                {"name": "Exit",     "value": f"${exit_price:.2f}",        "inline": True},
                {"name": "Entry",    "value": f"${entry_price:.2f}",       "inline": True},
                {"name": "P&L",      "value": f"{pnl_pct:+.1f}%",         "inline": True},
                {"name": "Delta",    "value": f"{delta:.2f}",              "inline": True},
            ],
            "footer": {"text": "SSMB • Adrienne • Exit"},
        }]
    }
    try:
        requests.post(DISCORD_OPTIONS_URL, json=embed, timeout=5)
    except Exception as e:
        log.warning(f"Adrienne exit Discord alert failed: {e}")


def _send_fill_discord(
    ticker: str, option_symbol: str, qty: int,
    fill_price: float | None, cancelled: bool = False,
) -> None:
    if not DISCORD_OPTIONS_URL:
        return

    if cancelled:
        title = f"⏱ ORDER CANCELLED — {ticker}"
        desc  = f"{option_symbol} x{qty} — unfilled after {FILL_POLL_MAX_MIN}min, order cancelled"
        color = 0xFF8800
    else:
        title = f"✅ FILLED — {ticker}"
        desc  = f"{option_symbol} x{qty} @ ${fill_price:.2f}"
        color = 0x00C851

    try:
        requests.post(
            DISCORD_OPTIONS_URL,
            json={"embeds": [{"title": title, "description": desc, "color": color,
                              "footer": {"text": "SSMB • Adrienne • Execution"}}]},
            timeout=5,
        )
    except Exception as e:
        log.warning(f"Adrienne fill Discord alert failed: {e}")

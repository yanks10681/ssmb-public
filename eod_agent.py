"""
Cathy — End-of-Day Reconciliation Agent.

Two entry points:
  run_eod()           — 3:35pm ET APScheduler job (safety net after 3:30pm hard close)
  run_restart_recon() — called at startup before WebSocket starts

Closes risk items:
  M-02 — Hard close confirmation gap
  O-05 — No position reconciliation on restart
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

import anthropic
import requests

from config import ET, DISCORD_BRIEFING_URL
from state import _open_orders, risk_state
from tradovate import get_positions, get_contract_name_by_id, get_active_contract_name
from tradovate import close_position as tv_close
from db import (
    get_trades_for_date, get_news_event_stats,
    insert_eod_session, get_eod_session,
)

log = logging.getLogger(__name__)

_GRADE_COLORS = {
    "STRONG":  0x00C851,
    "IN-LINE": 0x5865F2,
    "WEAK":    0xFF8800,
    "REVIEW":  0xFF4444,
}

_BASELINE = {"win_rate": 0.70, "avg_trades_day": 3.4}

_SYSTEM_PROMPT = """\
You are the end-of-day analyst for SSMB, an automated futures trading system.
You receive a structured session summary and return a JSON object posted to Discord.

The operator has a CS background and 20 years of alternative investments experience.
Be direct and data-driven. Flag underperformance clearly — do not soften it.
Compare actual performance to backtest baseline and call out meaningful divergence.

Backtest baseline: ~70% win rate, ~3.4 trades/day across MNQ + MYM.
Profit factor target: > 2.0. Flag if below 1.5.

Return ONLY valid JSON. No preamble, no markdown, no backticks.

Schema:
{
  "session_headline":        string,
  "performance_vs_baseline": string,
  "notable_events":          string,
  "instrument_breakdown":    string,
  "tomorrow_watch":          string,
  "session_grade":           string
}

session_grade values: STRONG | IN-LINE | WEAK | REVIEW
  STRONG  — win rate >= baseline, profit factor > 2.0, no circuit breaker
  IN-LINE — win rate within 10% of baseline, profit factor 1.5–2.0
  WEAK    — win rate > 10% below baseline, profit factor 1.0–1.5, or CB activated
  REVIEW  — win rate < 50%, profit factor < 1.0, failed auto-close, or data anomaly\
"""


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────

def _is_market_hours() -> bool:
    """True if CME equity index futures are likely tradeable.
    CME session: Sun 6pm ET → Fri 5pm ET, with a daily maintenance break 5–6pm ET.
    """
    now = datetime.now(tz=ET)
    wd  = now.weekday()  # 0=Mon … 4=Fri, 5=Sat, 6=Sun
    h   = now.hour
    if wd == 5:                 # Saturday — fully closed
        return False
    if wd == 4 and h >= 17:    # Friday after 5pm ET — weekend close
        return False
    if wd == 6 and h < 18:     # Sunday before 6pm ET open
        return False
    if 17 <= h < 18:            # Daily maintenance window 5–6pm ET (Mon–Thu)
        return False
    return True


def _get_open_positions() -> list[dict]:
    """Return Tradovate positions with a non-zero net position."""
    positions = get_positions()
    return [p for p in positions if p.get("netPos", 0) != 0]


def _close_position_eod(position: dict) -> dict:
    """
    Close a raw Tradovate position object. Returns a result dict with
    success, symbol, side_str, qty, error.
    """
    contract_id = position.get("contractId")
    net_pos     = position.get("netPos", 0)
    qty         = abs(net_pos)
    side_str    = f"Long {qty}ct" if net_pos > 0 else f"Short {qty}ct"

    try:
        symbol = get_contract_name_by_id(contract_id)
        if not symbol:
            raise ValueError(f"Could not resolve symbol for contractId {contract_id}")
        tv_close(symbol, contract_id=contract_id)
        log.info(f"Cathy: closed {symbol} {side_str}")
        return {"success": True, "symbol": symbol, "side_str": side_str, "qty": qty, "error": None}
    except requests.HTTPError as e:
        body = e.response.text if e.response is not None else ""
        msg  = f"{e} — {body}" if body else str(e)
        log.error(f"Cathy: close failed for contractId {contract_id}: {msg}")
        return {"success": False, "symbol": symbol or str(contract_id), "side_str": side_str, "qty": qty, "error": msg}
    except Exception as e:
        log.error(f"Cathy: close failed for contractId {contract_id}: {e}")
        return {"success": False, "symbol": symbol or str(contract_id), "side_str": side_str, "qty": qty, "error": str(e)}


# ─────────────────────────────────────────────
# SESSION COMPILATION
# ─────────────────────────────────────────────

def compile_session(today_str: str, auto_closed: list, close_failed: list) -> dict:
    """Build the session summary object from SQLite and runtime state."""
    trades = get_trades_for_date(today_str)
    closed = [t for t in trades if t.get("exit_reason")]

    wins         = [t for t in closed if (t.get("pnl") or 0) > 0]
    losses       = [t for t in closed if (t.get("pnl") or 0) <= 0]
    total        = len(closed)
    gross_profit = sum(t.get("pnl", 0) for t in wins)
    gross_loss   = sum(t.get("pnl", 0) for t in losses)
    realized_pnl = gross_profit + gross_loss
    win_rate     = (len(wins) / total) if total > 0 else None
    profit_factor = (gross_profit / abs(gross_loss)) if gross_loss < 0 else None

    by_instrument: dict[str, dict] = {}
    for t in closed:
        inst = t.get("instrument", "?")
        if inst not in by_instrument:
            by_instrument[inst] = {"instrument": inst, "trades": 0, "wins": 0, "pnl": 0.0}
        by_instrument[inst]["trades"] += 1
        if (t.get("pnl") or 0) > 0:
            by_instrument[inst]["wins"] += 1
        by_instrument[inst]["pnl"] = round(by_instrument[inst]["pnl"] + t.get("pnl", 0), 2)

    stats = get_news_event_stats(today_str)

    return {
        "date":              today_str,
        "trade_count":       total,
        "wins":              len(wins),
        "losses":            len(losses),
        "win_rate":          round(win_rate, 3) if win_rate is not None else None,
        "realized_pnl":      round(realized_pnl, 2),
        "gross_profit":      round(gross_profit, 2),
        "gross_loss":        round(gross_loss, 2),
        "profit_factor":     round(profit_factor, 2) if profit_factor is not None else None,
        "by_instrument":     list(by_instrument.values()),
        "cb_activations":    1 if risk_state.get("trading_paused") else 0,
        "news_suppressions": stats.get("suppressions_triggered", 0),
        "auto_closed":       auto_closed,
        "close_failed":      close_failed,
        "backtest_baseline": _BASELINE,
    }


# ─────────────────────────────────────────────
# CLAUDE API
# ─────────────────────────────────────────────

def claude_session_read(session: dict) -> dict | None:
    """Call Claude for session narrative. Returns None on error — callers post without it."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        log.warning("Cathy: ANTHROPIC_API_KEY not set — skipping narrative")
        return None

    client = anthropic.Anthropic(api_key=api_key)
    msg    = None
    for attempt, delay in enumerate((1, 2, 4, None)):
        try:
            msg = client.messages.create(
                model      = "claude-sonnet-4-6",
                max_tokens = 512,
                system     = _SYSTEM_PROMPT,
                messages   = [{"role": "user", "content": json.dumps(session, default=str)}],
            )
            break
        except (anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError) as e:
            if delay is None:
                log.error(f"Cathy: Claude API failed after retries — {e}")
                return None
            log.warning(f"Cathy: transient API error (attempt {attempt + 1}/3) — retrying in {delay}s")
            time.sleep(delay)
        except Exception as e:
            log.error(f"Cathy: Claude API error — {e}")
            return None

    if msg is None:
        return None

    try:
        data  = json.loads(msg.content[0].text.strip())
        grade = data.get("session_grade", "IN-LINE").upper()
        data["session_grade"] = grade if grade in _GRADE_COLORS else "IN-LINE"
        return data
    except (json.JSONDecodeError, KeyError, IndexError) as e:
        log.error(f"Cathy: JSON parse error — {e}")
        return None


# ─────────────────────────────────────────────
# DISCORD
# ─────────────────────────────────────────────

def _post(embed: dict):
    if not DISCORD_BRIEFING_URL:
        return
    try:
        resp = requests.post(DISCORD_BRIEFING_URL, json={"embeds": [embed]}, timeout=5)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"Cathy: Discord post failed — {e}")


def _post_auto_close_alert(result: dict):
    now_str = datetime.now(tz=ET).strftime("%H:%M:%S ET")
    if result["success"]:
        embed = {
            "title":  "✅ EoD Auto-Close — Position Closed",
            "color":  0x00C851,
            "fields": [
                {"name": "Instrument", "value": result["symbol"],   "inline": True},
                {"name": "Side",       "value": result["side_str"], "inline": True},
                {"name": "Action",     "value": f"Closed at market {now_str}", "inline": False},
            ],
            "footer": {"text": "SSMB Cathy (EoD Agent)"},
        }
    else:
        embed = {
            "title":  "🚨 EoD Auto-Close FAILED — Manual Action Required",
            "color":  0xFF4444,
            "fields": [
                {"name": "Instrument", "value": result["symbol"],          "inline": True},
                {"name": "Position",   "value": result["side_str"],        "inline": True},
                {"name": "Error",      "value": result["error"] or "Unknown", "inline": False},
                {"name": "Action",     "value": "Close manually in Tradovate immediately.", "inline": False},
            ],
            "footer": {"text": "SSMB Cathy (EoD Agent)"},
        }
    _post(embed)


def _post_session_summary(session: dict, narrative: dict | None):
    now     = datetime.now(tz=ET)
    today   = now.strftime("%a %b %d")
    grade   = (narrative or {}).get("session_grade", "IN-LINE")
    color   = _GRADE_COLORS.get(grade, 0x5865F2)
    total   = session["trade_count"]
    wins    = session["wins"]
    losses  = session["losses"]
    win_pct = f"{session['win_rate'] * 100:.1f}%" if session["win_rate"] is not None else "N/A"
    pf_str  = f"{session['profit_factor']:.2f}"   if session["profit_factor"] is not None else "N/A"
    pnl_str = (f"+${session['realized_pnl']:.2f}" if session["realized_pnl"] >= 0
               else f"-${abs(session['realized_pnl']):.2f}")

    by_inst = "  |  ".join(
        f"{b['instrument']}: {b['trades']}t {b['wins']}W "
        f"{'+' if b['pnl'] >= 0 else ''}${b['pnl']:.2f}"
        for b in session["by_instrument"]
    ) or "—"

    headline = (
        (narrative or {}).get("session_headline")
        or ("No trades today." if total == 0 else "Session complete.")
    )

    fields = [
        {"name": "P&L",
         "value": f"Realized: {pnl_str}  |  Gross Profit: +${session['gross_profit']:.2f}  |  Gross Loss: ${session['gross_loss']:.2f}",
         "inline": False},
        {"name": "Trades",
         "value": f"{total} trades  |  {wins}W / {losses}L  |  {win_pct} win rate  |  PF: {pf_str}",
         "inline": False},
        {"name": "By Instrument", "value": by_inst, "inline": False},
    ]

    if narrative:
        fields += [
            {"name": "vs Baseline",     "value": narrative.get("performance_vs_baseline", "—"), "inline": False},
            {"name": "Notable Events",  "value": narrative.get("notable_events", "—"),           "inline": False},
            {"name": "Tomorrow Watch",  "value": narrative.get("tomorrow_watch", "—"),            "inline": False},
            {"name": "Session Grade",   "value": grade,                                           "inline": True},
            {"name": "Instrument Read", "value": narrative.get("instrument_breakdown", "—"),      "inline": True},
        ]
    else:
        fields += [
            {"name": "Session Grade", "value": grade, "inline": True},
            {"name": "Note", "value": "Session narrative unavailable — Claude API error.", "inline": False},
        ]

    _post({
        "title":       f"📋 SSMB Session Summary — {today}",
        "color":       color,
        "description": headline,
        "fields":      fields,
        "footer":      {"text": f"SSMB Cathy (EoD Agent) • {now.strftime('%H:%M ET')}"},
        "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
    })


# ─────────────────────────────────────────────
# DB WRITE
# ─────────────────────────────────────────────

def write_session_db(session: dict, narrative: dict | None, today_str: str):
    insert_eod_session(
        session_date      = today_str,
        trade_count       = session["trade_count"],
        wins              = session["wins"],
        losses            = session["losses"],
        win_rate          = session["win_rate"],
        realized_pnl      = session["realized_pnl"],
        gross_profit      = session["gross_profit"],
        gross_loss        = session["gross_loss"],
        profit_factor     = session["profit_factor"],
        cb_activations    = session["cb_activations"],
        news_suppressions = session["news_suppressions"],
        auto_closed_count = len(session["auto_closed"]),
        close_failed      = 1 if session["close_failed"] else 0,
        session_grade     = (narrative or {}).get("session_grade"),
        claude_headline   = (narrative or {}).get("session_headline"),
        claude_perf_note  = (narrative or {}).get("performance_vs_baseline"),
        claude_tomorrow   = (narrative or {}).get("tomorrow_watch"),
        discord_posted    = 1,
    )


# ─────────────────────────────────────────────
# SCHEDULED EOD (3:35pm ET)
# ─────────────────────────────────────────────

def run_eod(force: bool = False):
    """Safety net at 3:35pm ET — closes any positions the hard close missed, then posts session summary.
    force=True bypasses the dedup guard (used by the manual trigger endpoint).
    """
    now       = datetime.now(tz=ET)
    today_str = now.strftime("%Y-%m-%d")

    if not force and get_eod_session(today_str):
        log.info("Cathy: EoD already run for today — skipping")
        return

    log.info("Cathy: starting scheduled EoD reconciliation")

    # Step 1 — close any lingering positions
    auto_closed:  list[str] = []
    close_failed: list[str] = []

    try:
        positions = _get_open_positions()
    except Exception as e:
        log.error(f"Cathy: Tradovate unreachable at EoD — {e}")
        _post({
            "title":       "🚨 EoD Reconciliation Failed",
            "color":       0xFF4444,
            "description": "Tradovate API unreachable at 3:35pm ET. Manual position check required.",
            "footer":      {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        })
        return

    for pos in positions:
        result = _close_position_eod(pos)
        _post_auto_close_alert(result)
        if result["success"]:
            auto_closed.append(result["symbol"])
        else:
            close_failed.append(result["symbol"])

    # Step 2 — compile session from SQLite
    session = compile_session(today_str, auto_closed, close_failed)

    # Step 3 — Claude narrative (graceful fallback if unavailable)
    narrative = claude_session_read(session)

    # Step 4 — Discord session summary
    _post_session_summary(session, narrative)

    # Step 5 — persist to SQLite
    try:
        write_session_db(session, narrative, today_str)
    except Exception as e:
        log.error(f"Cathy: failed to write session DB — {e}")

    log.info(
        f"Cathy: EoD complete — {session['trade_count']} trades "
        f"pnl=${session['realized_pnl']:.2f} "
        f"grade={((narrative or {}).get('session_grade', 'N/A'))}"
    )


# ─────────────────────────────────────────────
# RESTART RECONCILIATION
# ─────────────────────────────────────────────

def run_restart_recon():
    """
    Called at startup after reconcile_open_orders().
    Finds positions in Tradovate that are NOT in _open_orders (orphans) and closes or alerts.
    Must complete before WebSocket starts.
    """
    if os.getenv("SKIP_WS", "false").lower() == "true":
        log.info("Cathy: SKIP_WS=true — skipping restart reconciliation")
        return

    now = datetime.now(tz=ET)
    log.info("Cathy: running restart reconciliation")

    try:
        positions = _get_open_positions()
    except Exception as e:
        log.error(f"Cathy: restart recon skipped — Tradovate unreachable: {e}")
        return

    if not positions:
        log.info("Cathy: clean restart — no open positions")
        _post({
            "title":       "✅ App Restart — No Open Positions",
            "color":       0x00C851,
            "description": "Restart reconciliation complete. System ready.",
            "footer":      {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
            "timestamp":   datetime.now(tz=timezone.utc).isoformat(),
        })
        return

    # Build set of active contract names from tracked _open_orders
    tracked: set[str] = set()
    for ticker in list(_open_orders.keys()):
        try:
            tracked.add(get_active_contract_name(ticker).upper())
        except Exception:
            tracked.add(ticker.replace("1!", "").replace("!", "").upper())

    for pos in positions:
        contract_id = pos.get("contractId")
        net_pos     = pos.get("netPos", 0)
        qty         = abs(net_pos)
        side_str    = f"Long {qty}ct" if net_pos > 0 else f"Short {qty}ct"

        try:
            symbol = get_contract_name_by_id(contract_id) or str(contract_id)
        except Exception:
            symbol = str(contract_id)

        # A position matches if its contract name (or root without expiry) is in tracked
        sym_upper = symbol.upper()
        # Strip expiry suffix to get root (e.g. "MNQM6" → "MNQ")
        sym_root  = sym_upper.rstrip("0123456789FGHMNQUVXZ")
        is_tracked = (
            sym_upper in tracked
            or any(sym_root and t.startswith(sym_root) for t in tracked)
        )

        if is_tracked:
            # CASE A — position matches _open_orders; reconcile_open_orders() already adopted it
            log.info(f"Cathy: restart — {symbol} matched tracked_orders")
            _post({
                "title":  "⚠️ App Restart — Open Position Adopted",
                "color":  0xFF8800,
                "fields": [
                    {"name": "Instrument", "value": symbol,   "inline": True},
                    {"name": "Position",   "value": side_str, "inline": True},
                    {"name": "Status",
                     "value": "Found in tracked_orders. Adopted — monitoring continues.",
                     "inline": False},
                ],
                "footer":    {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            })

        else:
            # CASE B — orphaned position
            if _is_market_hours():
                result = _close_position_eod(pos)
                if result["success"]:
                    _post({
                        "title":  "⚠️ App Restart — Orphaned Position Auto-Closed",
                        "color":  0xFFD700,
                        "fields": [
                            {"name": "Instrument", "value": symbol,   "inline": True},
                            {"name": "Position",   "value": side_str, "inline": True},
                            {"name": "Status",
                             "value": "Not found in tracked_orders. Closed at market.",
                             "inline": False},
                        ],
                        "footer":    {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
                        "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    })
                else:
                    _post({
                        "title":  "🚨 App Restart — Orphaned Position Close FAILED",
                        "color":  0xFF4444,
                        "fields": [
                            {"name": "Instrument", "value": symbol,                        "inline": True},
                            {"name": "Position",   "value": side_str,                      "inline": True},
                            {"name": "Error",      "value": result["error"] or "Unknown",  "inline": False},
                            {"name": "Action",
                             "value": "Close manually in Tradovate immediately.",
                             "inline": False},
                        ],
                        "footer":    {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
                        "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    })
            else:
                _post({
                    "title":       "🚨 App Restart — Open Position Outside Market Hours",
                    "color":       0xFF4444,
                    "description": (
                        f"Orphaned {symbol} {side_str} found. "
                        "Market closed — manual review required before next session."
                    ),
                    "footer":    {"text": f"SSMB Cathy • {now.strftime('%H:%M ET')}"},
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                })

    log.info("Cathy: restart reconciliation complete")

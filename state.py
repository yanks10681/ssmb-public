# Shared mutable runtime state.
# Imported by risk.py, orders.py, scheduler.py, and app.py.
# Using module-level dicts means all importers share the same object.

from config import DAILY_LOSS_LIMIT

risk_state = {
    "daily_loss":         0.0,               # cumulative loss today in dollars
    "consecutive_losses": 0,                 # current consecutive loss streak
    "trading_paused":     False,             # whether new signals are blocked
    "pause_reason":       "",                # reason for pause
    "last_reset":         None,              # date of last daily reset
    "trade_history":      [],               # list of recent trade outcomes
    "daily_loss_limit":   DAILY_LOSS_LIMIT, # session limit — overridden by Andres
}

# Tracks open Tradovate positions for T1/T2 and breakeven management.
# Format: {ticker: {order_id, entry, stop, target1, target2, side, qty,
#                   stop_order_id, t1_order_id, t2_order_id, t2_stop_id}}
_open_orders: dict = {}

# Per-strategy on/off switch. Disabled strategies are blocked at the webhook.
strategy_enabled = {
    "Mando":     True,  # 5m intraday futures
    "Fredo":     True,  # 30m swing futures
    "Adrienne":  True,  # options signals
    "SecondDay": True,  # EXT-2: prior-day trend re-entry (30m, relaxed ADX)
}

# Session configuration written by Andres at 9:15am ET. Empty until first Andres run.
session_config: dict = {}

# Mila news suppression flags — written by news agent, read by risk.py pre-order checks.
# suppress_all and per-instrument flags expire after suppress_duration_minutes.
news_state: dict = {
    "suppress_all":         False,
    "suppress_all_expiry":  None,         # UTC ISO string or None
    "suppress_instruments": {},           # {symbol: expiry_iso_str}
    "tighten_instruments":  {},           # {symbol: expiry_iso_str}
    "session_summary":      None,         # Claude Haiku narrative of today's key news
    "session_summary_ts":   None,         # UTC ISO string of last summary generation
}

# Adrienne options position metadata — written by options_agent when a recommendation is
# acted on. Keyed by ticker (e.g. "SPY"). Used by Nieves to weight unrealized P&L by risk.
# Format: {ticker: {"iv_rank": float, "delta": float, "option_type": str, "entered_at": str}}
_adrienne_positions: dict = {}

# Most recent market regime and intraday tone from Pine Script webhooks.
# Updated in-memory by the /regime endpoint; persisted to regime_history in SQLite.
regime_state = {
    "daily_bias":       None,   # Bullish / Bearish / Neutral
    "daily_score":      None,
    "intraday_bias":    None,
    "intraday_score":   None,
    "internals_status": None,
    "vwap_position":    None,
    "tick":             None,
    "trin":             None,
    "last_updated":     None,   # UTC ISO string
    "last_intraday_alert": None,  # UTC ISO — used for 15min cooldown
}

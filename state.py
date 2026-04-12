# Shared mutable runtime state.
# Imported by risk.py, orders.py, scheduler.py, and app.py.
# Using module-level dicts means all importers share the same object.

risk_state = {
    "daily_loss":         0.0,   # cumulative loss today in dollars
    "consecutive_losses": 0,     # current consecutive loss streak
    "trading_paused":     False, # whether new signals are blocked
    "pause_reason":       "",    # reason for pause
    "last_reset":         None,  # date of last daily reset
    "trade_history":      [],    # list of recent trade outcomes
}

# Tracks open Tradovate positions for T1/T2 and breakeven management.
# Format: {ticker: {order_id, entry, stop, target1, target2, side, qty,
#                   stop_order_id, t1_order_id, t2_order_id, t2_stop_id}}
_open_orders: dict = {}

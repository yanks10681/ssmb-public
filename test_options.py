import os
from dotenv import load_dotenv
load_dotenv()

from options_agent import run_options_agent

from options_data import get_snapshot, get_chain
# peek at raw chain before filtering
raw = get_chain("SPY", "call", 30, 45)
print(f"Raw contracts: {len(raw)}")
# show contracts nearest to spot (~710)
atm = sorted(raw, key=lambda c: abs(c["strike"] - 710))[:3]
for c in atm:
    print("ATM sample:", c)

snap = get_snapshot("SPY", "call", 30, 45)
print(f"Spot: {snap['spot']}")
print(f"IV Rank: {snap['iv_rank']}")
print(f"Contracts after filter: {len(snap['chain'])}")

result = run_options_agent({
    "ticker": "SPY", "side": "BUY", "option_type": "CALL",
    "entry": 709.0, "stop": 707.5, "target1": 712.25, "target2": 714.75,
    "suggested_strike": 512, "delta_tier": "ATM",
    "dte_min": 30, "dte_max": 45, "vol_regime": "Expanding",
    "signal_strength": 4, "volume": 98234521,
    "time": 1748000000, "interval": "240"
})
print(result)
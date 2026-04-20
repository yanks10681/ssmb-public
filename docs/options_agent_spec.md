# Adrienne: Options Intelligence Agent Spec

**Module:** `options_agent.py`  
**Data layer:** `options_data.py`, `tradier.py`  
**State:** `state._adrienne_positions` (keyed by ticker)  
**Discord channel:** `DISCORD_OPTIONS_URL`

---

## Overview

Adrienne is triggered by a TradingView 4H signal via `POST /options-signal`. She fetches the live options chain from Tradier, passes it to Claude Sonnet for strike/expiry selection, posts a recommendation embed to Discord, and (when `ADRIENNE_EXECUTE=true`) places a limit order and monitors the position using Greeks until exit.

---

## Signal Flow

```
POST /options-signal
  │
  ├── options_data.get_snapshot(ticker, option_type, dte_min, dte_max)
  │     → spot price, filtered chain with Greeks, IV rank (252-day rolling HV)
  │
  ├── _prepare_chain_for_prompt()
  │     → keeps contracts with delta 0.20–0.70 (calls) / -0.70–-0.20 (puts)
  │     → OI ≥ 500, sorted by proximity to δ=0.35, top 20
  │
  ├── _call_claude() → Claude Sonnet (claude-sonnet-4-6) → JSON recommendation
  │     fields: recommended_strike, recommended_expiry, dte, delta, iv, mid,
  │             spread_pct, open_interest, rationale, risk_notes, confidence
  │
  ├── send_options_alert() → Discord embed (signal + rationale + chain metrics)
  │
  └── [ADRIENNE_EXECUTE=true] _execute_option_trade()
        → _compute_qty(delta, iv_rank)  ← Greeks-driven position size
        → tradier.place_option_order(buy_to_open, limit @ mid)
        → _poll_fill() thread (every 60s, up to 20min)
              → on fill: _start_position_monitor() thread
```

### Credit Spread Fallback

When Claude returns `confidence: "low"`, a second Claude pass runs to suggest a credit spread (bull put spread / bear call spread) and posts a separate advisory card. Gated by `ADRIENNE_CREDIT_SPREADS=true`.

---

## Position Sizing — `_compute_qty(delta, iv_rank)`

Position size is scaled multiplicatively from `ADRIENNE_QTY` (the base configured quantity) using two factors:

| Entry delta | Delta factor | Rationale |
|---|---|---|
| > 0.45 (ATM/ITM) | 1.00 | High probability — full size |
| 0.25–0.45 (near-ATM) | 0.75 | Moderate probability |
| < 0.25 (OTM) | 0.50 | Speculative — reduce exposure |

| IV rank | IV factor | Rationale |
|---|---|---|
| < 30 (cheap) | 1.00 | Low premium cost — full size |
| 30–60 (moderate) | 0.75 | Moderate cost |
| > 60 (expensive) | 0.50 | High premium — reduce size |

`qty = max(1, min(ADRIENNE_QTY_MAX, round(ADRIENNE_QTY × delta_factor × iv_factor)))`

Examples with `ADRIENNE_QTY=4`:
- δ=0.50, IVR=20 → 4 contracts (1.0 × 1.0)
- δ=0.35, IVR=45 → 2 contracts (0.75 × 0.75 = 0.5625 → round 2.25 → 2)
- δ=0.20, IVR=75 → 1 contract (0.50 × 0.50 = 0.25 → 1 min)

---

## Delta-Driven Exit Thresholds — `_delta_thresholds(delta)`

T1/T2 targets and initial trailing stop distance are derived from the entry delta. OTM options require more premium expansion room; ITM options behave more like the underlying.

| Entry delta | T1 target | T2 target | Initial trail |
|---|---|---|---|
| > 0.45 (ATM/ITM) | +35% of premium | +80% of premium | 18% pullback from peak |
| 0.25–0.45 (near-ATM) | +55% | +120% | 25% pullback |
| < 0.25 (OTM) | +80% | +180% | 35% pullback |

Trail distance re-derives from current delta at T1 hit and on each cycle where delta has expanded further (runner going deeper ITM → trail tightens automatically).

---

## Position Monitor — `_monitor_position()`

Runs as a daemon thread (`adrienne-monitor-{ticker}`). Polls every `FILL_POLL_INTERVAL` (60s) via `tradier.get_option_quote(option_symbol)` which returns bid/ask + Greeks (`greeks=true`) in one call.

### Per-cycle logic (in priority order)

1. **Update live state** — `current_bid`, `current_pnl_pct`, `peak_premium`

2. **IV crush exit** — `current_iv < entry_iv × ADRIENNE_IV_CRUSH_THR`  
   IV collapsing below 70% of entry IV → sell all immediately. Protects against post-earnings vol crush.

3. **Theta urgency exit** — `abs(theta) × dte_remaining > bid × ADRIENNE_THETA_THR`  
   When theta exposure exceeds 80% of remaining premium value → time decay is consuming the position.

4. **Hard stop** — `bid ≤ fill_price × (1 - ADRIENNE_STOP_PCT)`  
   Default: exit if premium drops 50% from fill price.

5. **T1 check** — `bid ≥ t1_threshold`  
   Close `ADRIENNE_T1_CLOSE_PCT` (default 50%) of position. Trail activates, `strategy_stage` → `"runner"`. Trail re-derives from current delta.

6. **T2 / trailing stop (runner phase)**  
   - `bid ≥ t2_threshold` → exit rest, done  
   - `bid ≤ peak_premium × (1 - trail_pct)` → trail triggered, exit rest  
   - Delta expands → `trail_pct` tightens automatically (only ever tightens, never widens)

### State transitions

```
pending → filled
            │
         [monitor starts]
            │
         IV crush / theta decay → sell all → removed from state
         Hard stop              → sell all → removed
            │
         T1 hit → sell half, strategy_stage="runner", trail arms
            │
         T2 hit     → sell rest → removed
         Trail hit  → sell rest → removed
         Delta ↑    → trail_pct tightens, strategy_note updated
```

---

## `_adrienne_positions[ticker]` State Fields

Set at signal time:

| Field | Source | Notes |
|---|---|---|
| `iv_rank` | options_data snapshot | Chain-level IV rank (0–100) |
| `delta` | Claude recommendation | Entry delta |
| `option_type` | payload | `"CALL"` or `"PUT"` |
| `entered_at` | `datetime.now(tz=ET)` | ISO timestamp |
| `strike` | Claude recommendation | Selected strike |
| `expiry` | Claude recommendation | `YYYY-MM-DD` |
| `dte` | Claude recommendation | Days to expiry |
| `iv` | Claude recommendation | Entry implied volatility |
| `confidence` | Claude recommendation | `"high"`, `"medium"`, `"low"` |
| `regime` | payload | Market regime at signal time |
| `spot` | options_data snapshot | Underlying spot price |
| `rationale` | Claude recommendation | 2–3 sentence reasoning |
| `risk_notes` | Claude recommendation | Key risks |
| `mid` | Claude recommendation | Mid price at signal time |
| `spread_pct` | Claude recommendation | Bid-ask spread % |
| `open_interest` | Claude recommendation | OI on selected contract |

Added at order placement:

| Field | Notes |
|---|---|
| `order_id` | Tradier order ID |
| `option_symbol` | OCC format (e.g. `SPY250516C00580000`) |
| `limit_price` | Mid at time of order |
| `qty` | Computed by `_compute_qty()` |
| `fill_status` | `pending` → `filled` / `canceled` / `expired` / `rejected` / `cancelled_timeout` |

Added on fill (by `_poll_fill`) + updated by monitor:

| Field | Notes |
|---|---|
| `fill_price` | Actual fill price |
| `peak_premium` | Highest bid seen since fill |
| `t1_hit` | bool |
| `remaining_qty` | Contracts still open |
| `trail_active` | bool — arms at T1 hit |
| `trail_pct` | Current trailing stop distance (float, re-derived from delta) |
| `t1_threshold` | `fill_price × (1 + t1_pct)` |
| `t2_threshold` | `fill_price × (1 + t2_pct)` |
| `current_bid` | Latest bid from monitor cycle |
| `current_pnl_pct` | `(current_bid - fill_price) / fill_price × 100` |
| `strategy_stage` | `"monitoring"` or `"runner"` |
| `strategy_note` | Human-readable current exit params + last update reason |
| `strategy_note_at` | ISO UTC timestamp of last `strategy_note` update |

---

## Discord Notifications

| Event | Channel | Content |
|---|---|---|
| Signal recommendation | `DISCORD_OPTIONS_URL` | Strike/expiry/delta/IV/rationale/risk notes/confidence |
| Credit spread advisory | `DISCORD_OPTIONS_URL` | Spread legs, max profit/loss, rationale (low confidence only) |
| Fill confirmed | `DISCORD_OPTIONS_URL` | Symbol, qty, fill price |
| Order cancelled (timeout) | `DISCORD_OPTIONS_URL` | Symbol, timeout reason |
| Exit | `DISCORD_OPTIONS_URL` | Reason emoji, symbol, qty, exit price, entry price, P&L% |

Exit reason emojis: `🎯 T1`, `🎯 T2`, `📉 TRAIL`, `🛑 STOP`, `💨 IV CRUSH`, `⏳ THETA DECAY`

---

## Dashboard — Adrienne Tab

Polls `GET /trades?agent=adrienne` every 10s. Each card displays:

- Ticker + option type + `MONITORING` / `RUNNER` stage badge
- Confidence badge (color-coded: green/amber/red)
- Metrics grid: strike, expiry, DTE, spot, delta, IV, IVR, mid, spread, OI
- P&L row (live): `+12.4% · Bid $3.82 · Entry $3.40` — shown once filled
- RATIONALE block (Claude's reasoning)
- RISK NOTES block
- EXIT STRATEGY block: current thresholds + amber `UPDATED X min ago` badge if `strategy_note_at` is within last 10 minutes
- Footer: entry timestamp

---

## Configuration

| Env var | Default | Description |
|---|---|---|
| `ADRIENNE_EXECUTE` | `false` | Enable live order placement |
| `ADRIENNE_QTY` | `1` | Base contracts per trade |
| `ADRIENNE_QTY_MAX` | `5` | Absolute contract ceiling |
| `ADRIENNE_T1_CLOSE_PCT` | `0.50` | Fraction of position closed at T1 |
| `ADRIENNE_STOP_PCT` | `0.50` | Exit if premium drops this fraction from fill price |
| `ADRIENNE_IV_CRUSH_THR` | `0.70` | Exit if current IV < entry_iv × this threshold |
| `ADRIENNE_THETA_THR` | `0.80` | Exit if theta exposure exceeds this fraction of remaining premium |
| `ADRIENNE_CREDIT_SPREADS` | `true` | Enable credit spread advisory on low-confidence signals |
| `TRADIER_API_TOKEN` | — | Required for chain data and order execution |
| `TRADIER_ACCOUNT_ID` | — | Required for order placement and Nieves closure |
| `TRADIER_BASE_URL` | `https://api.tradier.com` | Market data URL (always live) |
| `TRADIER_TRADING_URL` | ← `TRADIER_BASE_URL` | Override for sandbox execution testing |

T1/T2 targets, trail distance, and per-trade qty derive from Greeks automatically — no config needed beyond the thresholds above.

---

## Testing (Postman)

```
POST http://localhost:5000/options-signal
Headers:
  X-Webhook-Secret: <OPTIONS_WEBHOOK_SECRET>
  Content-Type: application/json

Body:
{
  "ticker": "SPY",
  "side": "BUY",
  "option_type": "call",
  "entry": 580,
  "stop": 575,
  "target1": 585,
  "target2": 592,
  "dte_min": 30,
  "dte_max": 45,
  "signal_strength": 3,
  "vol_regime": "Expanding",
  "suggested_strike": 582,
  "delta_tier": "near-atm",
  "regime": "Bullish"
}
```

- `ADRIENNE_EXECUTE=false` (default): recommendation posted to Discord, no order placed, no monitor thread
- `ADRIENNE_EXECUTE=true` + `TRADIER_TRADING_URL=https://sandbox.tradier.com`: order placed to sandbox
- Check `GET /trades?agent=adrienne` to inspect `_adrienne_positions` state including `strategy_note`, `t1_threshold`, `current_bid`
- Check logs for `adrienne-fill-*` and `adrienne-monitor-*` thread activity

# Conde Derivatives
## Nieves — Circuit Breaker & Risk Enforcement Agent
### Technical Specification & Build Guide
*Version 1.0 — April 2026*

---

## 1. Overview

Nieves is the Circuit Breaker and Risk Enforcement Agent for Conde Derivatives. She runs continuously during market hours, monitoring live P&L and session conditions across both Tradovate (futures) and Tradier (options). When a trigger condition is met, she acts immediately — closing all open positions at market and shutting down the session. No warnings. No partial measures. No overrides.

While Andres sets the parameters for the day, Nieves enforces them. Dad decides how much risk the family takes. Mom makes sure nobody exceeds it.

### Role in the Family Hierarchy
- Andres writes the session configuration before 9:30am ET — daily loss limits, circuit breaker thresholds
- Nieves reads that configuration at session open and monitors continuously throughout the day
- When a trigger fires, Nieves closes all positions at market across both brokers and locks the session
- She sends a Discord alert with full context on every trigger
- Nobody — not Mando, not Fredo, not Adrienne — can override Nieves

### Design Principles
- **No partial measures** — when Nieves triggers, it is always a full shutdown; no size reduction, no warnings, no second chances
- **Market orders only** — positions are closed immediately at market; limit orders introduce delay and risk in a shutdown scenario
- **Broker-agnostic enforcement** — Nieves monitors and closes across both Tradovate and Tradier simultaneously
- **No overrides** — there is no manual override mechanism in v1.0; the session is done
- **Full audit trail** — every trigger logged to SQLite with timestamp, trigger type, P&L at trigger, positions closed, and execution confirmation
- **Fail-safe default** — if Nieves loses connectivity or cannot confirm position closure, she alerts via Discord immediately and flags for manual intervention

---

## 2. Trigger Conditions

Nieves monitors for three trigger conditions. Any single condition firing results in immediate full shutdown.

### Trigger 1 — Daily Loss Limit Hit
- Nieves reads the session daily loss limit from Andres's configuration (separate limits for Tradovate and Tradier)
- Monitors combined realized + unrealized P&L continuously
- When combined P&L reaches or exceeds the daily loss limit (negative), shutdown fires immediately
- Uses combined P&L across both brokers — futures losses count against the same session limit as options losses

### Trigger 2 — Consecutive Loss Circuit Breaker
- Tracks completed trades in real time across both brokers
- When 3 consecutive losing trades are recorded (in any combination across Tradovate and Tradier), shutdown fires
- Counter resets at session open each day based on Andres's configuration
- A winning trade resets the consecutive loss counter

### Trigger 3 — Hard Close at 3:30pm ET
- Regardless of P&L, open positions, or any other condition — at exactly 3:30pm ET Nieves closes everything
- This is a time-based trigger, not a P&L trigger
- No exceptions — protects against holding positions into end-of-day illiquidity and overnight gap risk

---

## 3. Shutdown Sequence

When any trigger fires, Nieves executes the following sequence in order:

### Step 1 — Lock Session (immediate)
- Set session status to `LOCKED` in SQLite
- All strategy signal processing halted — Mando, Fredo, and Adrienne stop accepting new signals
- No new orders can be submitted while session is `LOCKED`

### Step 2 — Close Tradovate Positions (immediate)
- Fetch all open futures positions via Tradovate API
- Submit market close orders for each open position simultaneously
- Poll for fill confirmations — retry up to 3 times if no confirmation within 5 seconds
- Log each fill: instrument, contracts, fill price, timestamp

### Step 3 — Close Tradier Positions (immediate, parallel with Step 2)
- Fetch all open options positions via Tradier API
- Submit market close orders for each open position simultaneously
- Poll for fill confirmations — retry up to 3 times if no confirmation within 5 seconds
- Log each fill: instrument, contracts, fill price, timestamp

### Step 4 — Confirm Closure
- Verify both Tradovate and Tradier show zero open positions
- If any position remains unconfirmed after 3 retries, escalate to Discord alert: `"NIEVES WARNING: Position closure unconfirmed — manual intervention required"`
- Log final P&L at closure

### Step 5 — Discord Alert
Nieves posts a shutdown alert to `#market-briefings` immediately after closure confirmation:

```
🛑 NIEVES — SESSION SHUTDOWN
Date: [date]
Time: [timestamp ET]
Trigger: [Daily Loss Limit / Consecutive Losses (3) / Hard Close 3:30pm]

Tradovate P&L at shutdown: $[amount]
Tradier P&L at shutdown: $[amount]
Combined session P&L: $[amount]

Positions closed:
  - [instrument]: [contracts] @ [fill price]
  - [instrument]: [contracts] @ [fill price]

Session locked. No further trading today.
```

### Step 6 — SQLite Audit Log
Full shutdown event logged to `nieves_events` table:
- Trigger type and timestamp
- P&L at trigger (realized + unrealized, per broker and combined)
- All positions closed (instrument, size, fill price)
- Execution confirmation status per position
- Total time from trigger to full closure

---

## 4. Monitoring Architecture

Nieves runs as a continuous background process during market hours (9:30am–3:30pm ET). She does not poll on a fixed interval — she reacts to events.

### P&L Monitoring
- Subscribes to Tradovate WebSocket fill stream — P&L updated on every fill
- Polls Tradier positions endpoint every 30 seconds for unrealized options P&L
- Maintains running combined P&L in memory, updated continuously

### Consecutive Loss Tracking
- Listens to fill events from both brokers
- On each completed trade, evaluates win/loss and updates counter
- Counter stored in memory and persisted to SQLite on each update

### 3:30pm Hard Close
- Scheduled via APScheduler — fixed time trigger, not event-driven
- Fires regardless of any other system state
- Highest priority trigger — executes even if other shutdown is in progress

### Connectivity Watchdog
- If Nieves loses WebSocket connection to Tradovate, she attempts reconnect every 10 seconds
- If reconnect fails after 3 attempts, sends Discord alert: `"NIEVES WARNING: Lost Tradovate connection — monitoring degraded"`
- If Tradier polling fails 3 consecutive times, sends Discord alert: `"NIEVES WARNING: Tradier polling failed — options monitoring degraded"`
- In degraded state, Nieves still enforces the 3:30pm hard close

---

## 5. Session Lifecycle

| Time (ET) | Event | Nieves Action |
|-----------|-------|---------------|
| 9:15am | Andres writes session config | Nieves reads config — loads loss limits and thresholds |
| 9:30am | Market open | Nieves activates — begins P&L monitoring and consecutive loss tracking |
| Any time | Daily loss limit hit | Immediate full shutdown |
| Any time | 3 consecutive losses | Immediate full shutdown |
| 3:30pm | Hard close trigger | Immediate full shutdown regardless of P&L |
| After shutdown | Session locked | No further trading until next session open |

---

## 6. Configuration (from Andres Session Config)

Nieves reads the following fields from Andres's session configuration at 9:25am ET:

| Field | Source | Description |
|-------|--------|-------------|
| `tradovate.daily_loss_limit` | Andres config | Max futures loss for the session ($) |
| `tradier.daily_loss_limit` | Andres config | Max options loss for the session ($) |
| `consecutive_loss_limit` | andres_config.py | Fixed at 3 — not variable per session |
| `hard_close_time` | andres_config.py | Fixed at 3:30pm ET |

---

## 7. Build Plan

### Prerequisites
- Tradovate API integration complete — WebSocket fill stream operational
- Tradier API integration (`tradier.py`) complete — positions endpoint accessible
- Andres operational and writing valid session configurations to `/session/config`
- SQLite `nieves_events` table defined in `db.py`
- Discord webhook for `#market-briefings` configured

### Build Order
1. Extend `db.py` — add `nieves_events` table
2. Build `nieves.py` — core monitoring and enforcement module
3. Implement session config reader — loads Andres parameters at 9:25am
4. Implement P&L monitor — subscribes to Tradovate WebSocket, polls Tradier
5. Implement combined P&L tracker — running total across both brokers in memory
6. Implement daily loss limit trigger — fires when combined P&L hits limit
7. Implement consecutive loss tracker — listens to fills from both brokers
8. Implement consecutive loss trigger — fires on 3rd consecutive loss
9. Implement 3:30pm hard close — APScheduler fixed-time trigger
10. Build shutdown sequence — session lock → close Tradovate → close Tradier (parallel) → confirm → alert
11. Build position closure for Tradovate — market orders, fill confirmation, retry logic
12. Build position closure for Tradier — market orders, fill confirmation, retry logic
13. Build Discord shutdown alert formatter
14. Build SQLite audit log writer
15. Implement connectivity watchdog — WebSocket reconnect, Tradier polling fallback
16. Add Nieves to app startup — activates at session open each day
17. Integration testing — simulate each trigger condition in paper/demo environment
18. Verify full shutdown sequence executes correctly across both brokers

### New Files
- `nieves.py` — core circuit breaker and enforcement module

### Modified Files
- `app.py` — add Nieves to session startup sequence
- `db.py` — add `nieves_events` table
- `tradovate_ws.py` — expose fill events to Nieves listener
- `tradier.py` — expose position closure method to Nieves

---

## 8. Future Enhancements (Post v1.0)

### Manual Resume (v1.1)
A controlled mechanism allowing the operator to manually review and resume a session after a Nieves shutdown — with explicit confirmation required and a cool-down period enforced.

### Weekly Cumulative Guard (v2.0)
Nieves tracks rolling weekly P&L and applies a weekly loss limit — preventing a string of bad days from compounding into a catastrophic week.

### Intraday VIX Spike Guard (v2.0)
If VIX spikes more than 25% intraday from session open, Nieves triggers a full shutdown — protects against sudden regime change mid-session that Andres could not have anticipated pre-market.

---

*Conde Derivatives — Nieves Agent Specification — v1.0 — April 2026*

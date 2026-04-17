# SSMB Changelog

## [Unreleased] — feature/trade-journal

### Added
- **Andres** — Pre-Session Position Manager (`andres.py`, `andres_config.py`)
  - Runs at 9:15am ET, reads Cynthia's briefing, applies decision matrix
  - Configures contract sizes, strategy toggles, and daily loss limit per session
  - Stand down / minimal / reduced / full modes based on confidence × regime × VIX × prior performance × econ events
  - Fallback mode when Cynthia briefing is missing or stale
  - `GET /session/config` — view current session params; `POST /session/config` — manually trigger
  - Full SQLite audit log (`sessions` table)

- **Adrienne** — Options Intelligence Agent (`options_data.py`, `options_agent.py`)
  - `POST /options-signal` endpoint receives Pine Script 4H options signals
  - `options_data.py` fetches live chain from Tradier API with real Greeks and IV rank via rolling 30-day HV
  - `options_agent.py` filters chain, calls Claude (claude-sonnet-4-6), returns strike/DTE/delta recommendation
  - Posts structured embed to Discord `#options-alerts`
  - Advisory only — no trade execution

- **Per-strategy enable/disable** (`POST /strategy`)
  - Toggle Mando, Fredo, or Adrienne on/off at runtime
  - Persists across restarts; blocked signals still appear in Discord as `[BLOCKED]`
  - Andres automatically sets strategy toggles based on session config

- **Cynthia** — Morning Intelligence Agent
  - Added `regime` field to briefing schema (`trending` / `ranging` / `transitional`)
  - Briefing now persisted to SQLite `cynthia_briefings` table for Andres to consume
  - `GET /briefing` endpoint for manual trigger

- **SQLite trade journal** (`db.py`)
  - `trade_log` — full entry/exit lifecycle per trade with P&L, strategy, direction
  - `daily_state` — EOD summary per date (trades, win rate, gross P&L, regime)
  - `regime_history` — append-only log of all `/regime` webhook events
  - `cynthia_briefings` — one row per morning briefing
  - `sessions` — Andres session configuration audit log

- **Market regime tracking** (`POST /regime`)
  - Daily bias and intraday tone from Pine Script webhooks
  - 15-minute intraday cooldown

- **EOD summary** — auto-posted to Discord at 3:30pm ET after hard close

- **Pre-event warnings** — Discord alert 30 minutes before each high-impact econ event

- Dynamic `daily_loss_limit` — Andres sets it per session; persists across restarts

### Fixed
- Economic calendar fallback bug — hardcoded 8:30/10:00/14:00/14:30 suppression times
  were firing every day even when RapidAPI returned successfully with no events.
  Hardcoded fallback now only triggers when API key is absent or the call fails.

- Options agent `spread_pct` displayed as 50% in Discord — Claude was misreading
  the `%`-formatted column in the chain table. Column now shows raw decimal.

- Options chain liquidity filter was dropping all contracts after hours due to
  `volume = 0`. Volume check removed; OI and bid are sufficient liquidity signals.

- Tradier options chain `iv` field returning 0.0 — fixed by falling back to
  `greeks.mid_iv` when `implied_volatility` is zero.

---

## [0.1.0] — Initial production build

### Core platform
- Flask webhook server receiving TradingView alerts
- Bracket order execution on Tradovate (MNQ, MYM, MES, MCL, MGC)
- T1 → breakeven stop → T2 full fill lifecycle via WebSocket
- Risk management: daily loss limit, consecutive loss circuit breaker, opening range filter, news suppression window
- Redis-first / JSON-file-fallback persistence for runtime state
- Startup reconciliation against live Tradovate positions
- Hard close at 3:30pm ET
- 4-channel Discord routing: swing, intraday, options, briefing
- IP whitelist, rate limiting, shared secret auth
- `GET /status`, `POST /resume`, `GET /health`
- `SKIP_WS=true` flag for local development

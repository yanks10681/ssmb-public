# SSMB Changelog

## [Unreleased] — feature/trade-journal

### Added
- **EXT-3: Gap and Go** (`andres.py`, `andres_config.py`, `risk.py`, `app.py`)
  - Andres enables `gap_and_go_enabled` when: `has_catalyst` (Cynthia `risk_alerts` present) OR Tier 1/2 econ event today
  - `check_risk()` accepts `skip_opening_range=True` — bypasses 9:30–9:45am filter when Gap and Go is active
  - Direction alignment enforced in `app.py`: signal `side` must match `session_config["cynthia_bias"]` (Bullish→BUY, Bearish→SELL); mismatches are blocked with reason logged to Discord
  - All other risk checks (daily loss limit, circuit breaker, news suppression) still apply
  - `gap_and_go_enabled` persisted in `sessions` SQLite table via Andres audit log

- **EXT-2: Second Day Play** (`andres.py`, `andres_config.py`, `state.py`, `app.py`)
  - Andres enables `second_day_mode` when: `size_mode` in (full, reduced) AND regime=trending AND `cynthia_bias` in (Bullish, Bearish) AND confidence ≥ 0.75 AND prior day gross P&L ≥ 0 AND no prior-day circuit breaker hit
  - `strategy_enabled["SecondDay"]` toggled by Andres in `_apply_session_config()` and `load_todays_session()`
  - Pine Script sends `mode: "second_day"` in webhook payload; `app.py` routes these to `SecondDay` strategy
  - Direction alignment enforced: `cynthia_bias` must match signal `side`; mismatches blocked at webhook
  - `SECOND_DAY_MIN_PRIOR_PNL = 0.0` in `andres_config.py` (breakeven or better required)

- **EXT-1: Runner Contract** (`orders.py`, `andres.py`, `scheduler.py`, `tradovate.py`)
  - Andres enables runner when: size_mode=full AND confidence ≥ 0.75 AND VIX ≤ 30
  - `forward_to_tradovate` adds 1 runner contract to entry qty when enabled AND base qty ≥ 2
  - T1 fill activates runner trailing stop at breakeven via Tradovate `TrailingStop` order type
  - T2 fill defers trade close when runner still active; stores cumulative P&L in `_open_orders`
  - `runner_stop` fill type: records runner P&L, closes trade log entry with full P&L
  - 3:30pm VIX decision: VIX ≤ 30 AND no Tier 1 overnight events → hold runner (skip hard close); VIX > 30 OR key event → flatten
  - Hard close Discord embed reports held runners separately
  - Trail distances per instrument in `andres_config.py` — placeholder values, TBD via backtest
  - Runner only activates for instruments with base qty ≥ 2 (MNQ full=2, MYM full=4); single-contract instruments (MES, MCL, MGC) unaffected

- **Mila** — News Intelligence Agent (`mila.py`, `news_sources.py`, `news_filter.py`, `news_classifier.py`)
  - Background polling thread — Finnhub (30s) and Marketaux (30s); dormant until API keys are set
  - Instrument relevance keyword filter across MNQ/MYM/MES/MCL/MGC + macro keywords
  - MD5-based deduplication with configurable 10-minute window
  - Claude classification (claude-haiku-4-5) — severity: critical/high/medium/low/noise
  - Conservative keyword-only fallback when Claude API unavailable
  - Risk integration: `apply_news_suppression()` / `check_news_suppression()` in `risk.py`
    - `suppress_all` — blocks all new entries for N minutes
    - `suppress_affected` — blocks only affected instruments
    - `tighten_stops` — logged, no order-level action (handled by agent in future)
  - `GET /news-status` — current suppression state, recent events, daily stats
  - Discord alerts to `#breaking-news` channel (critical/high always; medium during RTH only)
  - `news_events` SQLite table with full classification record
  - Cynthia briefing now includes last 24h high/critical news for pre-market context
  - Activates automatically on startup via `mila.start()` — no scheduler dependency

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

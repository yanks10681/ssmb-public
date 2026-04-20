# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run locally (skips Tradovate WS and reconciliation)
SKIP_WS=true python app.py

# Run via gunicorn (mirrors Render — uses gunicorn.conf.py)
SKIP_WS=true gunicorn app:app

# Production is deployed to Render manually from main branch:
# gunicorn app:app --workers 1 --worker-class gthread --threads 4 --timeout 120
```

## Environments & Deployment

SSMB uses a three-tier environment architecture. All non-production environments use Tradovate **demo** credentials.

| Tier | Render Service | Git Branch | Deploy Trigger | Tradovate | Purpose |
|---|---|---|---|---|---|
| Local | (none) | `feature/*` or `develop` | Manual | Demo | Feature development |
| Staging | `ssmb-staging` | `develop` | Auto on push | Demo | Integration testing |
| UAT | `ssmb-uat` | `main` | Manual promote | Demo | Final sign-off before prod |
| Production | `ssmb-o8kl` | `main` | Manual | Live | Live trading |

### Branch Model

- `main` — production-ready code only. Protected. No direct pushes.
- `develop` — integration branch. Staging auto-deploys from here.
- `feature/*` — short-lived feature branches. Merge to `develop` via MR.
- `hotfix/*` — emergency prod fixes. Branch from `main`, merge to both `main` and `develop`.

### Promotion Flow

```
feature/* → develop → [staging auto-deploy] → MR to main → [UAT manual deploy] → prod manual deploy
```

MRs to `main` require: staging confirmed stable + UAT sign-off checklist complete + CLAUDE.md updated.

### Database Paths

`db.py` resolves DB path in priority order:
1. `DB_PATH` env var (explicit override)
2. `/data/ssmb.db` (Render persistent disk — auto-detected)
3. `./ssmb.db` (local dev fallback)

Set `DB_PATH=./data/staging.db` / `./data/uat.db` in each environment's Render env vars to keep databases isolated.

### Environment Doc vs. Current Code — Known Gaps

The `docs/SSMB_Environment_Strategy.docx` was written ahead of implementation. These items are **planned but not yet in code**:
- `APP_ENV` env var — not yet read by `config.py`
- `FEATURE_*` flag convention (`FEATURE_MORNING_AGENT`, `FEATURE_EOD_AGENT`, etc.) — agents are currently always-on; feature flags not yet implemented
- Discord webhook var names in the doc (`DISCORD_WEBHOOK_INTRADAY` etc.) differ from what `config.py` actually reads: `DISCORD_WEBHOOK_URL`, `DISCORD_INTRADAY_URL`, `DISCORD_OPTIONS_URL`, `DISCORD_BRIEFING_URL`, `DISCORD_BREAKING_NEWS_URL`

## Testing Workflow

The developer tests locally first using Postman before deploying to Render.

**Local server:** `SKIP_WS=true python app.py` → `http://localhost:5000`

**Postman setup:**
- Add header `X-Webhook-Secret: <value from .env>` to all POST requests
- `SKIP_WS=true` suppresses Tradovate WS startup and restart reconciliation — safe for local testing
- Tradovate-dependent paths (order placement, position close) will error locally unless `.env` has valid Tradovate credentials; all other paths (Discord, Claude, SQLite) work normally

When suggesting how to test a new feature, always provide the Postman request (method, URL, headers, body) for `http://localhost:5000`.

## Architecture

SSMB is a Flask webhook server that receives TradingView alerts and executes futures trades on Tradovate with risk management and Discord notifications.

### Signal Flow

```
TradingView → POST /webhook → validate payload
                            → strategy detection (Mando/Fredo/SecondDay/Adrienne)
                            → check_risk() [filters: paused, opening range*, news window]
                            → direction alignment check (EXT-2/EXT-3)
                            → format_discord_embed() → send_to_discord()
                            → forward_to_tradovate() → place_bracket_order()
                            │                         → track_order() via WS
                            └─ [async, daemon thread, SIGNAL_COMMENTARY=true]
                               signal_agent.run_signal_commentary()
                               → assemble context (payload + Andres session + Cynthia brief + risk_state)
                               → Claude Haiku (claude-haiku-4-5) → structured JSON commentary
                               → post commentary embed to Discord (same channel as signal)
```

*Opening range filter bypassed for EXT-3 Gap and Go when `session_config["gap_and_go_enabled"]` is True.

When a fill arrives on the WebSocket, `handle_tradovate_fill()` in `orders.py` handles the lifecycle:
- **entry fill** — updates actual fill price in `_open_orders`, inserts `trade_log` row
- **T1 fill** — records win, cancels original stop, places new T2 bracket order at breakeven; activates runner trailing stop if EXT-1 enabled
- **T2 fill** — records win, cancels breakeven stop; if runner active defers close until `runner_stop`
- **runner_stop fill** — records runner P&L, closes trade with cumulative P&L
- **stop fill** — records loss (triggers circuit breaker if limits hit), cancels remaining orders

### Module Responsibilities

| Module | Role |
|---|---|
| `app.py` | Flask routes, middleware (IP whitelist, rate limiter, secret verification, payload validation) |
| `config.py` | All env var loading — single source of truth for configuration |
| `state.py` | Module-level shared mutable dicts: `risk_state` and `_open_orders`. Shared across threads via Python's import system |
| `risk.py` | Pre-signal risk checks, daily reset logic, circuit breaker, `_cancel_and_close_all()`, win/loss recording |
| `orders.py` | Tradovate order placement, WebSocket fill handler, WS startup |
| `scheduler.py` | APScheduler jobs: morning briefing (7:30am ET), pre-event warnings (every minute 7am–4pm), hard close (3:30pm ET) |
| `persistence.py` | Redis-first, JSON-file fallback persistence for `risk_state` and `_open_orders`. Includes startup reconciliation against live Tradovate positions |
| `discord.py` | Embed formatting and channel routing (swing/intraday/options/briefing) |
| `econ_calendar.py` | RapidAPI economic calendar with hardcoded-times fallback; cached per day |
| `tradovate.py` | Tradovate REST API client (auth, bracket orders, position management, overnight quotes) |
| `tradovate_ws.py` | Tradovate WebSocket client for real-time fill events |
| `cynthia.py` | Morning Intelligence Agent — assembles 6 data inputs, calls Claude API (claude-opus-4-6), posts structured briefing embed to Discord |
| `signal_agent.py` | Signal Commentary Agent — async post-execution Claude Haiku analysis for Mando/Fredo signals; spawns daemon thread after `forward_to_tradovate()`; posts alignment/confidence/indicator/session notes embed to Discord; gated by `SIGNAL_COMMENTARY=true` |
| `utils.py` | Shared helpers — `get_vix()` fetches CBOE VIX data |
| `auth.py` | Auth Blueprint — invite-based signup, bcrypt passwords, TOTP 2FA, session management (8hr TTL), role-based access (owner/pro/viewer), admin user management UI at `/auth/admin`; `bootstrap_owner()` creates first owner invite on empty DB |
| `db.py` | SQLite layer — trade_log, daily_state, regime_history, cynthia_briefings, sessions, news_events, social_sentiment, lucas_interactions, lucas_param_changes, users, invite_tokens, security_audit, signal_events, nieves_events tables |
| `options_data.py` | Tradier API data layer — spot, options chain with Greeks, IV rank via rolling HV |
| `options_agent.py` | Options Intelligence Agent (Adrienne) — fetches chain, calls Claude Sonnet for strike/expiry selection, posts Discord embed; when `ADRIENNE_EXECUTE=true`: sizes position via `_compute_qty()` (delta × IV rank factors), places limit order, polls fill, then starts `_monitor_position()` thread that checks Greeks-aware exits (IV crush, theta urgency, delta drift, hard stop, T1/T2, dynamic trailing stop) each 60s using live Greeks from `tradier.get_option_quote()`; when confidence is `low`, runs second Claude pass for credit spread advisory; gated by `ADRIENNE_CREDIT_SPREADS=true` |
| `tradier.py` | Tradier REST client — `place_option_order`, `get_order_status`, `cancel_order`, `get_positions`, `get_option_quote` (bid/ask + Greeks with `greeks=true`), `build_occ_symbol` |
| `bar_aggregator.py` | Streaming OHLCV bar builder — feeds tick/quote data, fires per-resolution callbacks on bar close; supports 3m, 5m, 30m, 1H, 4H, D |
| `indicators.py` | Stateful streaming technical indicators (Pine Script-compatible) — EMA, ATR (Wilder RMA), RSI, ADX, MACD; each accepts one bar at a time, returns None until warmed up |
| `intraday_5m.py` | Mando — intraday 5m signal engine; subscribes to 5m/3m bars from BarAggregator; emits webhook-compatible payloads via `on_signal` callback |
| `swing_30m.py` | Fredo — swing 30m signal engine; subscribes to 30m/1H bars from BarAggregator; emits webhook-compatible payloads via `on_signal` callback |
| `signal_bus.py` | In-memory signal toast queue — `push()` from signal engines, `get_pending()` polled by dashboard; also writes permanent records to signal_events DB table |
| `andres.py` | Pre-Session Position Manager — reads Cynthia briefing, applies decision matrix, configures session |
| `andres_config.py` | Andres parameter bounds — instrument sizes, loss limit multipliers, VIX/confidence thresholds |
| `mila.py` | News Intelligence Agent — background polling thread, orchestrates ingestion → filter → classify → alert |
| `news_sources.py` | Mila data layer — polls Finnhub and Marketaux; returns [] when API keys absent (graceful degradation) |
| `news_filter.py` | Instrument relevance keyword filter + MD5-based deduplication engine |
| `news_classifier.py` | Claude API wrapper (claude-haiku-4-5) for severity classification with keyword fallback |
| `eod_agent.py` | Cathy — EoD Reconciliation Agent; `run_eod()` at 3:35pm ET (auto-close + session summary), `run_restart_recon()` at startup (orphan detection) |
| `nieves.py` | Nieves — Circuit Breaker & Risk Enforcement Agent; `activate()` at 9:25am ET; `trigger_shutdown()` is the single shutdown authority (called by risk.py and scheduler); closes Tradovate + Tradier in parallel, posts Discord embed, writes nieves_events audit log |

### State Management

`state.py` holds two module-level dicts that act as the single source of truth:
- `risk_state` — daily loss, consecutive losses, paused flag, trade history
- `_open_orders` — keyed by ticker symbol, tracks all order IDs and levels for an open position

All mutations must be followed by `save_state()`. Load sequence at startup: `load_persisted_state()` → `reconcile_open_orders()` → `eod_agent.run_restart_recon()` → `load_todays_session()` → `start_tradovate_ws()` → `mila.start()` → `start_scheduler()`.

Scheduled daily sequence: 7:30am Cynthia → 9:15am Andres → 9:25am Nieves activate → 9:30am market open → 3:30pm hard close (Nieves) → 3:35pm Cathy EoD.

### Concurrency Model

Deployed as a single gunicorn worker with 4 gthreads. The `post_fork` hook in `gunicorn.conf.py` calls `startup()` to initialize the WebSocket and scheduler after the worker forks. State dicts are shared across threads via the module import system (no copies made). The `_state_lock` threading lock in `tradovate_ws.py` protects fill processing.

### Discord Channel Routing

| Channel env var | Used for |
|---|---|
| `DISCORD_WEBHOOK_URL` | 30m swing signals (default) |
| `DISCORD_INTRADAY_URL` | 5m intraday signals (`interval=5`) |
| `DISCORD_OPTIONS_URL` | Options signals (`option_type` present) |
| `DISCORD_BRIEFING_URL` | Morning briefing, EOD summary, pre-event warnings, system notifications |

### Key Environment Variables

```
WEBHOOK_SECRET           — shared secret validated on all POST endpoints
REDIS_URL                — Redis for persistence (falls back to ssmb_state.json)
RAPIDAPI_KEY             — economic calendar API (falls back to hardcoded times)
ENABLE_IP_WHITELIST      — set "true" to enforce TradingView IP allowlist
SKIP_WS                  — set "true" to skip WS startup and Tradovate reconciliation (local dev)
DAILY_LOSS_LIMIT         — default 200 (dollars)
CONSECUTIVE_LOSS_LIMIT   — default 3
NEWS_WINDOW_MINUTES      — default 30 (suppression window around high-impact events)
TRADOVATE_QTY_MNQ/MYM/MES/MCL/MGC  — per-instrument contract quantities
ANTHROPIC_API_KEY                   — required for Cynthia morning briefing (claude-opus-4-6)
TRADIER_API_TOKEN                   — required for options chain data (options_data.py)
TRADIER_BASE_URL                    — default https://api.tradier.com (use sandbox URL for testing)
OPTIONS_WEBHOOK_SECRET              — shared secret for /options-signal endpoint
DISCORD_OPTIONS_URL                 — Discord channel for Adrienne options recommendations
DISCORD_BREAKING_NEWS_URL           — Discord channel for Mila breaking news alerts
TRADIER_ACCOUNT_ID                  — required for Nieves Tradier position closure and Adrienne execution
TRADIER_TRADING_URL                 — override execution URL for sandbox testing (e.g. https://sandbox.tradier.com); TRADIER_BASE_URL (live data) is unaffected
ADRIENNE_EXECUTE                    — set "true" to enable Adrienne live order placement (default false)
ADRIENNE_QTY                        — base contracts per options order; actual qty scales down by delta and IV rank (default 1)
ADRIENNE_QTY_MAX                    — absolute contract ceiling for dynamic sizing (default 5)
ADRIENNE_T1_CLOSE_PCT               — fraction of position closed at T1 (default 0.50)
ADRIENNE_STOP_PCT                   — premium loss % to stop out (default 0.50 = -50%)
ADRIENNE_IV_CRUSH_THR               — exit if IV drops below this fraction of entry IV (default 0.70)
ADRIENNE_THETA_THR                  — exit if theta exposure exceeds this fraction of remaining premium (default 0.80)
ADRIENNE_CREDIT_SPREADS             — set "false" to disable credit spread fallback on low-confidence signals (default true)
SIGNAL_COMMENTARY                   — set "true" to enable async Claude Haiku commentary for Mando/Fredo signals (default false)
FINNHUB_API_KEY                     — Finnhub market news (free tier: 60 calls/min). Mila dormant if absent.
MARKETAUX_API_KEY                   — Marketaux entity-tagged news (free tier). Mila dormant if absent.
NEWS_POLL_INTERVAL_FINNHUB          — default 30 (seconds)
NEWS_POLL_INTERVAL_MARKETAUX        — default 30 (seconds)
```

### Supported Futures Instruments

`MES1!`, `MNQ1!`, `MYM1!`, `MCL1!`, `MGC1!` — configured in `config.py`. Signals for `SPY`, `QQQ`, `DIA` are notified to Discord but not executed on Tradovate.

### Pine Scripts (`pine/`)

TradingView indicators that generate the webhook alerts. All scripts target `alert.freq_once_per_bar_close`.

| File | Strategy | Timeframe | Key indicators |
|---|---|---|---|
| `SSMB_30m.pine` | Fredo (30m swing) | 30m | 9/21 EMA cross, 1H-20 EMA filter, ADX, MACD, VWAP |
| `SSMB_Intraday_5m.pine` | Mando (5m intraday) | 5m | 5/13 EMA cross, 3m-8 EMA confirmation, ADX, MACD, VWAP |
| `SSMB_Options.pine` | Adrienne (options) | 4H | Posts to `/options-signal` endpoint |
| `SSMB_Market_Tone_Regime.pine` | Regime tracking | Daily/Intraday | Posts to `/regime` endpoint |
| `SSMB_30m_Strategy.pine` | Fredo backtest | 30m | Strategy version of 30m for TradingView backtesting |
| `SSMB_Intraday_5m_Strategy.pine` | Mando backtest | 5m | Strategy version of 5m for TradingView backtesting |

**Webhook payload fields** (required + optional indicators):
```
ticker, side, entry, stop, target1, target2   — required
interval                                       — "5" for Mando, timeframe.period for Fredo
mode                                           — "second_day" for EXT-2 signals
signal_strength                                — 1-5 pillar score
adx, fast_ema, slow_ema, htf_ema              — indicator values at signal bar
vwap, atr, macd_hist                           — indicator values at signal bar
key_level, volume, time                        — context fields (go to signal_extras_json)
```

When editing Pine Scripts, the alert JSON must keep all fields on a single concatenated string line — Pine Script does not support multi-line string concatenation. `signal_extras_json` in `trade_log` captures any payload field not in `_INDICATOR_FIELDS` or `_KNOWN_FIELDS` (defined in `orders.py`).

## Agent Data Flow (`docs/agent_data_flow.md`)

Documents all **live** agent-to-agent data passing — what each agent reads, from where, and when. Includes state dict ownership table, SQLite table reference, and a "not yet wired" section for planned flows. Update this doc whenever a new cross-agent data flow is added.

## Feature Specs (`docs/`)

Planned features are documented in the `docs/` directory:

| File | Description |
|---|---|
| `agent_data_flow.md` | Live agent data flow reference — state dicts, SQLite tables, what's wired vs. planned |
| `marketaux_quota_spec.md` | Marketaux free tier quota management — adaptive poll intervals by market session (RTH 7min/pre 14min/off 48min), daily request counter with midnight UTC reset, quota gate before each poll, expose usage in /status and Lucas context; `limit` param fixed to 3 (free tier max per request) |
| `SSMB_Morning_Agent_Spec.txt` | Spec for an AI-powered morning briefing agent |
| `SSMB_EoD_Agent_Spec.txt` | Spec for an AI-powered end-of-day summary agent |
| `SSMB_Incident_Agent_Spec.txt` | Incident Detection Agent — **separate Render service** (intentional, so it survives main app failures); polls Render Logs API every 60s, regex rule engine (10 rules covering WS disconnect, auth failure, CB trigger, etc.), calls Claude for contextual narrative + runbook reference, posts to Discord, logs to its own `incidents.db` |
| `SSMB_Strategy_Extension_Spec.txt` | Strategy extension and signal enrichment spec |
| `SSMB_Runner_Backtest_Plan.docx` | Backtesting framework plan |
| `SSMB_Risk_Controls_Register.docx` | Full register of risk controls and thresholds |
| `SSMB_Operational_Runbook.docx` | Operational runbook for live trading management |
| `Andres_Agent_Spec.txt` | Spec for a Pre-Session Position Manager AI Agent |
| `Conde_Derivatives_Strategy.txt` | Product strategy, business plan, and evolution roadmap |
| `options_data_spec.md` | Options AI Agent Datalayer specification |
| `options_agent_spec.md` | Options AI Agent (Adrienne) — full spec: signal flow, Greeks-driven position sizing, delta-adaptive T1/T2/trail thresholds, IV crush + theta urgency exits, `_adrienne_positions` state fields, Discord notifications, dashboard card layout, Postman test template |
| `options_signal_endpoint_spec.md` | Options AI Agent signal endpoint specification |
| `NEWS_AGENT_SPEC.md` | News Intelligence Agent specification |
| `Nieves_Agent_Spec.md` | Circuit Breaker & Risk Enforcement Agent — continuous P&L monitor, full session shutdown on daily loss limit / 3 consecutive losses / 3:30pm hard close; covers Tradovate + Tradier |
| `mila_social_sentiment_spec.md` | Mila Social Sentiment Extension — adds StockTwits (30s, sentiment ratio + velocity) and Reddit (60s, r/wsb + r/stocks + r/options mention surge) as Mila ingestion sources; rule-based severity classifier (no Claude — data already structured); social signals feed Discord alerts and optionally contribute to suppression via two-factor gate (social `high` + news `medium` required); Google Trends as Cynthia-only overnight supplement; new `social_sources.py` module + `social_sentiment` DB table; graceful degradation when API keys absent |
| `enhanced_signals_api_spec.md` | Enhanced Signals API — tiered external REST + WebSocket API exposing AI-enriched signals; 3 tiers (Basic: direction/confidence, Context: + regime/tone/news/session bias, Intelligence: + Claude analysis/size rec/options context); `api_signals.py` enrichment pipeline + `api_subscribers.py` key management; broker partnership / IB model for commission rebates; new DB tables: `api_signals`, `api_subscribers`, `api_usage`, `broker_fills`, `commission_ledger` |
| `ssmb_security_spec.md` | Security Layer — HMAC/token webhook auth, session auth for Admin UI (8hr TTY), API key auth for Lucas/Discord, per-endpoint rate limit presets, payload validation schemas, structured audit logging to `security_audit` SQLite table; `middleware/` package with `auth.py`, `session_auth.py`, `rate_limit.py`, `validation.py`, `audit.py`; env vars: `WEBHOOK_SECRET_TRADINGVIEW`, `ADMIN_API_KEY`, `ADMIN_PASSWORD_HASH`, `FLASK_SECRET_KEY` |
| `tradingview_migration_spec.md` | TradingView → Self-Hosted Signal Migration — eliminates TradingView ToS exposure by replacing Pine Script alert webhooks with a Python signal engine fed by Tradovate Market Data WebSocket; **Phase 1 complete**: `bar_aggregator.py`, `indicators.py`, `intraday_5m.py`, `swing_30m.py`, `signal_bus.py` are live; **Phase 2 complete**: signal toast notifications in dashboard; remaining: parallel run → cutover → equity data for options; TradingView retained for charting/prototyping only |
| `SSMB_Environment_Strategy.docx` | Environment & Deployment Strategy — 3-tier architecture (Staging/UAT/Prod on Render), branch model (main/develop/feature/*), promotion checklist, Discord channel setup per environment, feature flag convention (`FEATURE_*`), UAT sign-off gate before every prod deploy |
| `lucas_agent_spec.md` | Lucas — Administrative Intelligence Agent; natural-language query + command interface for the full agent ecosystem via Discord slash commands (`/lucas`) and Admin UI; read queries across all agents/DB/broker state; write actions (position close, config overrides, agent triggers) gated by single/double confirmation protocol; agent operational parameter tuning at runtime (session-scoped by default, auto-revert at EoD) logged to `lucas_param_changes`; all interactions logged to `lucas_interactions`; never exposes strategy parameters |
| `conde_dashboard_spec.txt` | Conde Derivatives Mission Control Dashboard; React SPA polling Flask `GET /status` every 5s; 5-tier agent hierarchy (Intelligence → Command → Risk → Execution → Support); animated connection lines + particles; dual light/dark theme (localStorage); 7 tabs: HOME (agent ring), AGENT STREAM (event feed + detail panel), MANDO, FREDO, ADRIENNE (trade/signal tabs), LUCAS (chat UI → POST /lucas, not yet implemented), ABOUT |

Consult the relevant spec before implementing any of these features.

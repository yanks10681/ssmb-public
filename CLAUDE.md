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

# Production is deployed to Render automatically via Procfile:
# gunicorn app:app --workers 1 --worker-class gthread --threads 4 --timeout 120
```

## Architecture

SSMB is a Flask webhook server that receives TradingView alerts and executes futures trades on Tradovate with risk management and Discord notifications.

### Signal Flow

```
TradingView → POST /webhook → validate payload
                            → check_risk() [filters: paused, opening range, news window]
                            → format_discord_embed() → send_to_discord()
                            → forward_to_tradovate() → place_bracket_order()
                                                      → track_order() via WS
```

When a fill arrives on the WebSocket, `handle_tradovate_fill()` in `orders.py` handles the lifecycle:
- **entry fill** — updates actual fill price in `_open_orders`
- **T1 fill** — records win, cancels original stop, places new T2 bracket order at breakeven
- **T2 fill** — records win, cancels breakeven stop, removes from `_open_orders`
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
| `utils.py` | Shared helpers — `get_vix()` fetches CBOE VIX data |
| `db.py` | SQLite layer — trade_log, daily_state, regime_history tables |
| `options_data.py` | Tradier API data layer — spot, options chain with Greeks, IV rank via rolling HV |
| `options_agent.py` | Options Intelligence Agent — filters chain, calls Claude, posts recommendation to Discord |
| `andres.py` | Pre-Session Position Manager — reads Cynthia briefing, applies decision matrix, configures session |
| `andres_config.py` | Andres parameter bounds — instrument sizes, loss limit multipliers, VIX/confidence thresholds |

### State Management

`state.py` holds two module-level dicts that act as the single source of truth:
- `risk_state` — daily loss, consecutive losses, paused flag, trade history
- `_open_orders` — keyed by ticker symbol, tracks all order IDs and levels for an open position

All mutations must be followed by `save_state()`. Load sequence at startup: `load_persisted_state()` → `reconcile_open_orders()` → `start_tradovate_ws()` → `scheduler.start()`.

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
```

### Supported Futures Instruments

`MES1!`, `MNQ1!`, `MYM1!`, `MCL1!`, `MGC1!` — configured in `config.py`. Signals for `SPY`, `QQQ`, `DIA` are notified to Discord but not executed on Tradovate.

## Feature Specs (`docs/`)

Planned features are documented in the `docs/` directory:

| File | Description |
|---|---|
| `SSMB_Morning_Agent_Spec.txt` | Spec for an AI-powered morning briefing agent |
| `SSMB_EoD_Agent_Spec.docx` | Spec for an AI-powered end-of-day summary agent |
| `SSMB_Incident_Agent_Spec.docx` | Spec for an automated incident response agent |
| `SSMB_Strategy_Extension_Spec.docx` | Strategy extension and signal enrichment spec |
| `SSMB_Runner_Backtest_Plan.docx` | Backtesting framework plan |
| `SSMB_Risk_Controls_Register.docx` | Full register of risk controls and thresholds |
| `SSMB_Operational_Runbook.docx` | Operational runbook for live trading management |
| `Andres_Agent_Spec.txt` | Spec for a Pre-Session Position Manager AI Agent |
| `Conde_Derivatives_Strategy.txt` | Product strategy, business plan, and evolution roadmap |
| `options_data_spec.md` | Options AI Agent Datalayer specification |
| `options_agent_spec.md` | Options AI Agent specification |
| `options_signal_endpoint_spec.md` | Options AI Agent signal endpoint specification |
| `NEWS_AGENT_SPEC.md` | News Intelligence Agent specification |

Consult the relevant spec before implementing any of these features.

# SSMB Database Schema

SQLite. Path resolved by `db.py` in priority order:
1. `DB_PATH` env var
2. `/data/ssmb.db` (Render persistent disk)
3. `./ssmb.db` (local dev fallback)

**Keep this doc in sync with `db.py`.** A Claude Code hook fires when `db.py` is saved as a reminder.

---

## Tables

| Table | Owner | Purpose |
|---|---|---|
| `trade_log` | `orders.py` | One row per trade lifecycle (entry → exit) |
| `daily_state` | `risk.py` | Daily P&L / loss counter snapshot (upserted at EoD) |
| `regime_history` | `app.py` `/regime` route | Append-only log of every regime webhook event |
| `cynthia_briefings` | `cynthia.py` | Morning briefing output; read by Andres at 9:15am |
| `sessions` | `andres.py` | Andres session config audit log |
| `news_events` | `mila.py` | Classified news events from Finnhub / Marketaux |
| `eod_sessions` | `eod_agent.py` | Cathy's end-of-day session summary per trading day |
| `nieves_events` | `nieves.py` | Circuit breaker / shutdown audit log |
| `lucas_interactions` | `lucas.py` | All Lucas agent queries and responses |
| `social_sentiment` | `social_sources.py` | StockTwits / Reddit / Google Trends signals |
| `signal_events` | `signal_bus.py` | Every signal fired by the Python signal engines (Mando / Fredo) |
| `users` | `auth.py` / `db.py` | Authenticated users (invite-only, bcrypt + TOTP) |
| `invite_tokens` | `auth.py` | Single-use registration invite links |
| `security_audit` | `auth.py` | Structured auth event log |

---

## trade_log

One row inserted at entry; updated at exit. Tracks full trade lifecycle.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `trade_date` | TEXT | YYYY-MM-DD |
| `instrument` | TEXT | e.g. `MNQ1!` |
| `strategy` | TEXT | `30m` (Fredo) or `5m` (Mando). Default `30m` |
| `direction` | TEXT | `BUY` or `SELL` |
| `entry_price` | REAL | Actual fill price |
| `exit_price` | REAL | Null until closed |
| `contracts` | INTEGER | Contract quantity |
| `pnl` | REAL | Realized P&L in USD; null until closed |
| `exit_reason` | TEXT | `T1`, `T2`, `runner_stop`, `stop`, `eod_close`, `manual` |
| `entry_time` | TEXT | ISO timestamp |
| `exit_time` | TEXT | ISO timestamp; null until closed |
| `size_mode` | TEXT | `Full`, `Half`, or `Skip` — from Andres session config |
| `is_runner` | INTEGER | 1 if runner leg (post-T1 EXT-1 continuation) |
| `is_second_day` | INTEGER | 1 if EXT-2 second-day signal |
| `is_gap_and_go` | INTEGER | 1 if EXT-3 gap-and-go signal |
| `adx` | REAL | ADX value at signal bar |
| `fast_ema` | REAL | Fast EMA at signal bar |
| `slow_ema` | REAL | Slow EMA at signal bar |
| `htf_ema` | REAL | Higher-timeframe EMA filter at signal bar |
| `vwap` | REAL | VWAP at signal bar |
| `atr` | REAL | ATR at signal bar |
| `macd_hist` | REAL | MACD histogram at signal bar |
| `signal_extras_json` | TEXT | JSON — any payload fields not in `_INDICATOR_FIELDS` or `_KNOWN_FIELDS` |
| `auto_closed` | INTEGER | 1 if closed by EoD auto-close |
| `restart_reconciled` | INTEGER | 1 if position was adopted at restart reconciliation |

**Indexes:** none (queried by `trade_date`).

---

## daily_state

One row per trading day. Upserted by `risk.py` after each trade and at EoD reset.

| Column | Type | Notes |
|---|---|---|
| `date` | TEXT PK | YYYY-MM-DD |
| `total_trades` | INTEGER | All closed trades for the day |
| `winning_trades` | INTEGER | Trades with P&L > 0 |
| `gross_pnl` | REAL | Sum of all closed P&L |
| `consecutive_losses` | INTEGER | Current losing streak (reset on win) |
| `circuit_breaker_hit` | INTEGER | 1 if daily loss or consecutive loss limit was hit |
| `regime_bias` | TEXT | `Bullish`, `Bearish`, or `Neutral` at time of last update |
| `size_mode` | TEXT | Andres size recommendation for the day |
| `vix_level` | REAL | VIX at session open |
| `notes` | TEXT | Free-text notes |

---

## regime_history

Append-only. Each row is one `/regime` webhook event from TradingView.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `received_at` | TEXT | ISO timestamp |
| `mode` | TEXT | `daily` or `intraday` |
| `bias` | TEXT | `Bullish`, `Bearish`, `Neutral` |
| `score` | REAL | Regime score (from Pine script) |
| `internals_status` | TEXT | e.g. `strong`, `mixed`, `weak` |
| `payload_json` | TEXT | Full raw webhook payload |

---

## cynthia_briefings

One row per morning briefing run. Andres reads the most recent row at 9:15am.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `briefing_date` | TEXT | YYYY-MM-DD |
| `created_at` | TEXT | ISO timestamp |
| `bias` | TEXT | `Bullish`, `Bearish`, `Neutral` |
| `confidence` | REAL | 0.0–1.0 |
| `size_recommendation` | TEXT | `Full`, `Half`, or `Skip` |
| `regime` | TEXT | `trending`, `ranging`, `transitional` |
| `vix_level` | REAL | VIX at time of briefing |
| `payload_json` | TEXT | Full Claude response JSON (all briefing fields) |

**`payload_json` fields:** `bias`, `regime`, `size_recommendation`, `session1_guidance`, `session2_guidance`, `risk_alerts[]`, `claude_read`, `confidence`

---

## sessions

Andres audit log. One row each time Andres configures a session (9:15am or at startup fallback).

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `session_date` | TEXT | YYYY-MM-DD |
| `configured_at` | TEXT | ISO timestamp |
| `cynthia_confidence` | REAL | Confidence from the Cynthia briefing used |
| `cynthia_bias` | TEXT | Bias from the Cynthia briefing used |
| `regime` | TEXT | Regime classification used |
| `vix_level` | REAL | VIX at configuration time |
| `size_mode` | TEXT | `Full`, `Half`, `Skip` |
| `daily_loss_limit` | REAL | Effective daily loss limit for this session (USD) |
| `runner_enabled` | INTEGER | 1 if runner trailing stop active |
| `second_day_mode` | INTEGER | 1 if EXT-2 second-day mode active |
| `gap_and_go_enabled` | INTEGER | 1 if EXT-3 gap-and-go active |
| `instruments_json` | TEXT | JSON map of instrument → contract qty |
| `strategies_json` | TEXT | JSON map of strategy → enabled bool |
| `andres_notes` | TEXT | Andres rationale narrative |
| `fallback_mode` | INTEGER | 1 if Cynthia briefing was unavailable/stale |
| `fallback_reason` | TEXT | Reason for fallback (if applicable) |
| `inputs_json` | TEXT | Full Andres decision matrix inputs |

---

## news_events

One row per classified news article. Inserted by Mila; `event_id` is MD5-based for deduplication.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `event_id` | TEXT UNIQUE | MD5 dedup key (from `news_filter.py`) |
| `source` | TEXT | `finnhub` or `marketaux` |
| `headline` | TEXT | Original article headline |
| `summary` | TEXT | Article body excerpt |
| `url` | TEXT | Article URL |
| `published_at` | TEXT | Publisher timestamp |
| `ingested_at` | TEXT | When Mila processed it |
| `severity` | TEXT | `noise`, `low`, `medium`, `high`, `critical` |
| `affected_instruments` | TEXT | JSON array of instrument symbols |
| `direction_bias` | TEXT | `bullish`, `bearish`, `neutral` |
| `confidence` | REAL | 0.0–1.0 classifier confidence |
| `recommended_action` | TEXT | `monitor`, `suppress_affected`, `suppress_all`, `alert_only` |
| `suppress_duration_minutes` | INTEGER | Suppression window in minutes |
| `reasoning` | TEXT | Claude classifier reasoning |
| `alert_headline` | TEXT | Mila-formatted alert headline (shorter) |
| `alert_sent` | INTEGER | 1 if Discord alert was posted |
| `risk_action_taken` | TEXT | Risk action actually executed (if any) |
| `regime_at_time` | TEXT | Market regime when event was ingested |
| `positions_at_time` | TEXT | JSON snapshot of open positions at ingestion |

**Indexes:** `severity`, `published_at`, `ingested_at`

---

## eod_sessions

One row per trading day. Written by Cathy (eod_agent.py) at 3:35pm ET.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `session_date` | TEXT UNIQUE | YYYY-MM-DD |
| `trade_count` | INTEGER | Closed trades for the day |
| `wins` | INTEGER | Winning trades |
| `losses` | INTEGER | Losing trades |
| `win_rate` | REAL | Null if no trades |
| `realized_pnl` | REAL | Total realized P&L (USD) |
| `gross_profit` | REAL | Sum of winning trade P&L |
| `gross_loss` | REAL | Sum of losing trade P&L (negative) |
| `profit_factor` | REAL | `gross_profit / abs(gross_loss)`; null if no losses |
| `cb_activations` | INTEGER | Circuit breaker hits during the session |
| `news_suppressions` | INTEGER | Signals suppressed by Mila news window |
| `auto_closed_count` | INTEGER | Positions closed by EoD auto-close |
| `close_failed` | INTEGER | 1 if any auto-close failed |
| `session_grade` | TEXT | `STRONG`, `IN-LINE`, `WEAK`, `REVIEW` |
| `claude_headline` | TEXT | Cathy's one-line session summary |
| `claude_perf_note` | TEXT | Performance vs backtest baseline note |
| `claude_tomorrow` | TEXT | Watch items for next session |
| `discord_posted` | INTEGER | 1 if summary was posted to Discord |
| `created_at` | TEXT | Row creation timestamp |

**Indexes:** `session_date`

---

## nieves_events

Audit log for every Nieves circuit breaker activation / hard close.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `trigger_type` | TEXT | `daily_loss_limit`, `consecutive_losses`, `hard_close_3_30pm`, `manual` |
| `triggered_at` | TEXT | ISO timestamp |
| `pnl_at_trigger` | REAL | Combined P&L (Tradovate + Tradier) at shutdown |
| `tradovate_pnl` | REAL | Tradovate unrealized P&L at shutdown |
| `tradier_pnl` | REAL | Tradier unrealized P&L at shutdown |
| `positions_closed` | TEXT | Comma-separated list of symbols closed |
| `closure_status` | TEXT | `success`, `partial`, `failed` |
| `unconfirmed_count` | INTEGER | Orders placed but not yet confirmed closed |
| `duration_ms` | INTEGER | Milliseconds from trigger to closure complete |

**Indexes:** `triggered_at`

---

## lucas_interactions

All Lucas agent queries, responses, and actions. Never deleted.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `timestamp` | TEXT | `datetime('now')` default |
| `session_id` | TEXT | Discord session or browser session identifier |
| `prompt` | TEXT | Raw user input |
| `response` | TEXT | Lucas response text |
| `action_taken` | TEXT | Machine-readable action code if a write action was executed |

**Indexes:** `session_id`, `timestamp`

---

## social_sentiment

StockTwits, Reddit, and Google Trends signals ingested by Mila.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `timestamp` | TEXT | `datetime('now')` default |
| `source` | TEXT | `stocktwits`, `reddit`, `google_trends` |
| `instrument` | TEXT | Mapped futures symbol (e.g. `MNQ1!`) |
| `ticker` | TEXT | Source ticker (e.g. `QQQ`) |
| `event_type` | TEXT | `sentiment_shift`, `mention_surge`, `trending` |
| `sentiment` | TEXT | `bullish`, `bearish`, `neutral` |
| `sentiment_ratio` | REAL | Bull / (bull + bear) ratio; null for Reddit/Trends |
| `intensity` | TEXT | `low`, `medium`, `high` |
| `headline` | TEXT | Human-readable summary of the signal |
| `raw_metrics_json` | TEXT | JSON of raw source metrics |
| `alerted` | INTEGER | 1 if Discord alert was sent |
| `suppression_contributed` | INTEGER | 1 if this signal contributed to a trade suppression |

**Indexes:** `timestamp`, `instrument`

---

## users

Invite-only user accounts. Password: bcrypt. 2FA: TOTP.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `email` | TEXT UNIQUE | Login identifier |
| `first_name` | TEXT | Optional display name |
| `last_name` | TEXT | Optional display name |
| `role` | TEXT | `owner` or `viewer`. Default `viewer` |
| `password_hash` | TEXT | bcrypt hash |
| `totp_secret` | TEXT | TOTP seed (base32) |
| `totp_verified` | INTEGER | 1 once user has completed first TOTP challenge |
| `invited_by` | INTEGER FK → users.id | Who sent the invite |
| `created_at` | TEXT | Registration timestamp |
| `last_login` | TEXT | Last successful session |
| `active` | INTEGER | 0 = deactivated. Default 1 |
| `theme_preference` | TEXT | `dark` or `light`. Default `dark` _(migration)_ |

**Migrations (additive, applied via ALTER TABLE):**
- `first_name TEXT`
- `last_name TEXT`
- `theme_preference TEXT DEFAULT 'dark'`

---

## invite_tokens

Single-use registration tokens. One per invited email.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `token` | TEXT UNIQUE | Random URL-safe token |
| `email` | TEXT | Pre-assigned email (optional — open invite if null) |
| `role` | TEXT | Role granted on signup. Default `viewer` |
| `created_by` | INTEGER FK → users.id | Owner who created the invite |
| `created_at` | TEXT | Creation timestamp |
| `expires_at` | TEXT | Expiry timestamp |
| `used_at` | TEXT | Redemption timestamp; null if unused |
| `used_by` | INTEGER FK → users.id | User who redeemed; null if unused |

---

## security_audit

Structured auth event log. Append-only. Never deleted.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `timestamp` | TEXT | `datetime('now')` default |
| `event_type` | TEXT | e.g. `login_success`, `login_failed`, `profile_updated`, `user_deactivated` |
| `ip_address` | TEXT | Client IP |
| `user_id` | INTEGER | User at time of event (null for unauthenticated events) |
| `path` | TEXT | Request path |
| `success` | INTEGER | 1 = success, 0 = failure |
| `details` | TEXT | Free-text context |

**Indexes:** `(event_type, timestamp)`, `(ip_address, timestamp)`

---

## signal_events

Permanent record of every signal fired by the Python signal engines. Written by `signal_bus.push()` on each signal; the in-memory toast notification links back via `notification_id`.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Auto-increment |
| `notification_id` | TEXT | 8-char hex UUID — correlates to the dashboard toast |
| `fired_at` | TEXT | ISO UTC timestamp when signal fired |
| `source` | TEXT | `mando` or `fredo` |
| `ticker` | TEXT | e.g. `MNQ1!` |
| `side` | TEXT | `BUY` or `SELL` |
| `interval` | TEXT | `5` (Mando) or `30` (Fredo) |
| `entry` | REAL | Signal bar close price |
| `stop` | REAL | ATR-based stop level |
| `target1` | REAL | T1 target (0.75R Mando / 1.5R Fredo) |
| `target2` | REAL | T2 target (1.5R Mando / 2.5R Fredo) |
| `signal_strength` | INTEGER | Pillar score (0–4 Mando / 0–5 Fredo) |
| `key_level` | TEXT | Nearest key level hit (e.g. `Prev Day High`, `VWAP`) — empty string if none |
| `adx` | REAL | ADX at signal bar |
| `atr` | REAL | ATR at signal bar |

**Indexes:** `fired_at`, `(source, fired_at)`

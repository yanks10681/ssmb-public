"""
SQLite database layer for SSMB.

DB location priority:
  1. DB_PATH env var (explicit override)
  2. /data/ssmb.db  (Render persistent disk)
  3. ./ssmb.db      (local dev fallback)

Tables:
  trade_log         — one row per completed trade lifecycle
  daily_state       — one row per trading day (upserted at EOD)
  regime_history    — append-only log of all /regime webhook events
  cynthia_briefings — one row per morning briefing (Andres reads this)
  sessions          — Andres session configuration audit log
  news_events       — classified news events (Mila)
  social_sentiment  — StockTwits/Google Trends events (Mila)
"""

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# DB PATH
# ─────────────────────────────────────────────

def _resolve_db_path() -> str:
    if path := os.getenv("DB_PATH"):
        return path
    if os.path.isdir("/data"):
        return "/data/ssmb.db"
    return "./ssmb.db"

DB_PATH = _resolve_db_path()


# ─────────────────────────────────────────────
# CONNECTION
# ─────────────────────────────────────────────

@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ─────────────────────────────────────────────
# SCHEMA INIT
# ─────────────────────────────────────────────

def init_db():
    """Create tables if they don't exist. Safe to call on every startup."""
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS trade_log (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date         TEXT    NOT NULL,
                instrument         TEXT    NOT NULL,
                strategy           TEXT    NOT NULL DEFAULT '30m',
                direction          TEXT    NOT NULL,
                entry_price        REAL    NOT NULL,
                exit_price         REAL,
                contracts          INTEGER NOT NULL,
                pnl                REAL,
                exit_reason        TEXT,
                entry_time         TEXT,
                exit_time          TEXT,
                size_mode          TEXT,
                is_runner          INTEGER DEFAULT 0,
                is_second_day      INTEGER DEFAULT 0,
                is_gap_and_go      INTEGER DEFAULT 0,
                adx                REAL,
                fast_ema           REAL,
                slow_ema           REAL,
                htf_ema            REAL,
                vwap               REAL,
                atr                REAL,
                macd_hist          REAL,
                signal_extras_json TEXT
            );

            CREATE TABLE IF NOT EXISTS daily_state (
                date                TEXT PRIMARY KEY,
                total_trades        INTEGER DEFAULT 0,
                winning_trades      INTEGER DEFAULT 0,
                gross_pnl           REAL    DEFAULT 0.0,
                consecutive_losses  INTEGER DEFAULT 0,
                circuit_breaker_hit INTEGER DEFAULT 0,
                regime_bias         TEXT,
                size_mode           TEXT,
                vix_level           REAL,
                notes               TEXT
            );

            CREATE TABLE IF NOT EXISTS regime_history (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at  TEXT NOT NULL,
                mode         TEXT NOT NULL,
                bias         TEXT NOT NULL,
                score        REAL,
                internals_status TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cynthia_briefings (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                briefing_date       TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                bias                TEXT,
                confidence          REAL,
                size_recommendation TEXT,
                regime              TEXT,
                vix_level           REAL,
                payload_json        TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                session_date       TEXT NOT NULL,
                configured_at      TEXT NOT NULL,
                cynthia_confidence REAL,
                cynthia_bias       TEXT,
                regime             TEXT,
                vix_level          REAL,
                size_mode          TEXT NOT NULL,
                daily_loss_limit   REAL NOT NULL,
                runner_enabled     INTEGER DEFAULT 0,
                second_day_mode    INTEGER DEFAULT 0,
                gap_and_go_enabled INTEGER DEFAULT 0,
                instruments_json   TEXT NOT NULL,
                strategies_json    TEXT NOT NULL,
                andres_notes       TEXT,
                fallback_mode      INTEGER DEFAULT 0,
                fallback_reason    TEXT,
                inputs_json        TEXT
            );

            CREATE TABLE IF NOT EXISTS news_events (
                id                        INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id                  TEXT UNIQUE NOT NULL,
                source                    TEXT NOT NULL,
                headline                  TEXT NOT NULL,
                summary                   TEXT,
                url                       TEXT,
                published_at              TEXT NOT NULL,
                ingested_at               TEXT DEFAULT CURRENT_TIMESTAMP,
                severity                  TEXT NOT NULL,
                affected_instruments      TEXT,
                direction_bias            TEXT,
                confidence                REAL,
                recommended_action        TEXT,
                suppress_duration_minutes INTEGER DEFAULT 0,
                reasoning                 TEXT,
                alert_headline            TEXT,
                alert_sent                INTEGER DEFAULT 0,
                risk_action_taken         TEXT,
                regime_at_time            TEXT,
                positions_at_time         TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_news_severity   ON news_events(severity);
            CREATE INDEX IF NOT EXISTS idx_news_published  ON news_events(published_at);
            CREATE INDEX IF NOT EXISTS idx_news_ingested   ON news_events(ingested_at);

            CREATE TABLE IF NOT EXISTS eod_sessions (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                session_date      TEXT    NOT NULL UNIQUE,
                trade_count       INTEGER NOT NULL DEFAULT 0,
                wins              INTEGER NOT NULL DEFAULT 0,
                losses            INTEGER NOT NULL DEFAULT 0,
                win_rate          REAL,
                realized_pnl      REAL    NOT NULL DEFAULT 0.0,
                gross_profit      REAL    NOT NULL DEFAULT 0.0,
                gross_loss        REAL    NOT NULL DEFAULT 0.0,
                profit_factor     REAL,
                cb_activations    INTEGER NOT NULL DEFAULT 0,
                news_suppressions INTEGER NOT NULL DEFAULT 0,
                auto_closed_count INTEGER NOT NULL DEFAULT 0,
                close_failed      INTEGER NOT NULL DEFAULT 0,
                session_grade     TEXT,
                claude_headline   TEXT,
                claude_perf_note  TEXT,
                claude_tomorrow   TEXT,
                discord_posted    INTEGER NOT NULL DEFAULT 0,
                created_at        TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_eod_sessions_date ON eod_sessions(session_date);

            CREATE TABLE IF NOT EXISTS nieves_events (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_type      TEXT    NOT NULL,
                triggered_at      TEXT    NOT NULL,
                pnl_at_trigger    REAL    NOT NULL,
                tradovate_pnl     REAL,
                tradier_pnl       REAL,
                positions_closed  TEXT,
                closure_status    TEXT    NOT NULL DEFAULT 'success',
                unconfirmed_count INTEGER NOT NULL DEFAULT 0,
                duration_ms       INTEGER
            );

            CREATE INDEX IF NOT EXISTS idx_nieves_triggered ON nieves_events(triggered_at);

            CREATE TABLE IF NOT EXISTS lucas_interactions (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp    TEXT    NOT NULL DEFAULT (datetime('now')),
                session_id   TEXT    NOT NULL,
                prompt       TEXT    NOT NULL,
                response     TEXT    NOT NULL,
                action_taken TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_lucas_session ON lucas_interactions(session_id);
            CREATE INDEX IF NOT EXISTS idx_lucas_ts      ON lucas_interactions(timestamp);

            CREATE TABLE IF NOT EXISTS social_sentiment (
                id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp                TEXT    NOT NULL DEFAULT (datetime('now')),
                source                   TEXT    NOT NULL,
                instrument               TEXT,
                ticker                   TEXT,
                event_type               TEXT,
                sentiment                TEXT,
                sentiment_ratio          REAL,
                intensity                TEXT,
                headline                 TEXT,
                raw_metrics_json         TEXT,
                alerted                  INTEGER DEFAULT 0,
                suppression_contributed  INTEGER DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_social_ts         ON social_sentiment(timestamp);
            CREATE INDEX IF NOT EXISTS idx_social_instrument ON social_sentiment(instrument);

            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT    NOT NULL UNIQUE,
                first_name    TEXT,
                last_name     TEXT,
                role          TEXT    NOT NULL DEFAULT 'viewer',
                password_hash TEXT    NOT NULL,
                totp_secret   TEXT    NOT NULL,
                totp_verified INTEGER DEFAULT 0,
                invited_by    INTEGER REFERENCES users(id),
                created_at    TEXT    DEFAULT (datetime('now')),
                last_login    TEXT,
                active        INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS invite_tokens (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                token      TEXT    NOT NULL UNIQUE,
                email      TEXT,
                role       TEXT    NOT NULL DEFAULT 'viewer',
                created_by INTEGER REFERENCES users(id),
                created_at TEXT    DEFAULT (datetime('now')),
                expires_at TEXT    NOT NULL,
                used_at    TEXT,
                used_by    INTEGER REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS security_audit (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp  TEXT    NOT NULL DEFAULT (datetime('now')),
                event_type TEXT    NOT NULL,
                ip_address TEXT,
                user_id    INTEGER,
                path       TEXT,
                success    INTEGER NOT NULL,
                details    TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_audit_event ON security_audit(event_type, timestamp);
            CREATE INDEX IF NOT EXISTS idx_audit_ip    ON security_audit(ip_address, timestamp);

            CREATE TABLE IF NOT EXISTS signal_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                notification_id TEXT    NOT NULL,
                fired_at        TEXT    NOT NULL,
                source          TEXT    NOT NULL,
                ticker          TEXT    NOT NULL,
                side            TEXT    NOT NULL,
                interval        TEXT    NOT NULL,
                entry           REAL,
                stop            REAL,
                target1         REAL,
                target2         REAL,
                signal_strength INTEGER,
                key_level       TEXT,
                adx             REAL,
                atr             REAL
            );

            CREATE INDEX IF NOT EXISTS idx_signal_fired  ON signal_events(fired_at);
            CREATE INDEX IF NOT EXISTS idx_signal_source ON signal_events(source, fired_at);
        """)

        # Additive migrations — safe to run on existing databases (SQLite ignores duplicate columns)
        for migration in [
            "ALTER TABLE sessions   ADD COLUMN cynthia_bias       TEXT",
            "ALTER TABLE sessions   ADD COLUMN vix_level          REAL",
            "ALTER TABLE sessions   ADD COLUMN runner_enabled     INTEGER DEFAULT 0",
            "ALTER TABLE sessions   ADD COLUMN second_day_mode    INTEGER DEFAULT 0",
            "ALTER TABLE sessions   ADD COLUMN gap_and_go_enabled INTEGER DEFAULT 0",
            "ALTER TABLE trade_log  ADD COLUMN size_mode          TEXT",
            "ALTER TABLE trade_log  ADD COLUMN is_runner          INTEGER DEFAULT 0",
            "ALTER TABLE trade_log  ADD COLUMN is_second_day      INTEGER DEFAULT 0",
            "ALTER TABLE trade_log  ADD COLUMN is_gap_and_go      INTEGER DEFAULT 0",
            "ALTER TABLE trade_log  ADD COLUMN adx                REAL",
            "ALTER TABLE trade_log  ADD COLUMN fast_ema           REAL",
            "ALTER TABLE trade_log  ADD COLUMN slow_ema           REAL",
            "ALTER TABLE trade_log  ADD COLUMN htf_ema            REAL",
            "ALTER TABLE trade_log  ADD COLUMN vwap               REAL",
            "ALTER TABLE trade_log  ADD COLUMN atr                REAL",
            "ALTER TABLE trade_log  ADD COLUMN macd_hist          REAL",
            "ALTER TABLE trade_log  ADD COLUMN signal_extras_json TEXT",
            "ALTER TABLE trade_log  ADD COLUMN auto_closed        INTEGER DEFAULT 0",
            "ALTER TABLE trade_log  ADD COLUMN restart_reconciled INTEGER DEFAULT 0",
            "ALTER TABLE daily_state ADD COLUMN size_mode         TEXT",
            "ALTER TABLE daily_state ADD COLUMN vix_level         REAL",
            "ALTER TABLE users       ADD COLUMN first_name        TEXT",
            "ALTER TABLE users       ADD COLUMN last_name         TEXT",
            "ALTER TABLE users       ADD COLUMN theme_preference  TEXT DEFAULT 'dark'",
        ]:
            try:
                conn.execute(migration)
            except Exception:
                pass  # column already exists

    log.info(f"Database initialised at {DB_PATH}")


# ─────────────────────────────────────────────
# TRADE LOG
# ─────────────────────────────────────────────

def insert_trade(
    trade_date:    str,
    instrument:    str,
    strategy:      str,
    direction:     str,
    entry_price:   float,
    contracts:     int,
    entry_time:    str,
    size_mode:     str | None = None,
    is_runner:     bool = False,
    is_second_day: bool = False,
    is_gap_and_go: bool = False,
    adx:           float | None = None,
    fast_ema:      float | None = None,
    slow_ema:      float | None = None,
    htf_ema:       float | None = None,
    vwap:          float | None = None,
    atr:           float | None = None,
    macd_hist:     float | None = None,
    signal_extras: dict | None = None,
) -> int:
    """Insert a new trade row at entry. Returns the row id."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO trade_log
                (trade_date, instrument, strategy, direction, entry_price, contracts,
                 entry_time, size_mode, is_runner, is_second_day, is_gap_and_go,
                 adx, fast_ema, slow_ema, htf_ema, vwap, atr, macd_hist, signal_extras_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (trade_date, instrument, strategy, direction, entry_price, contracts,
             entry_time, size_mode, int(is_runner), int(is_second_day), int(is_gap_and_go),
             adx, fast_ema, slow_ema, htf_ema, vwap, atr, macd_hist,
             json.dumps(signal_extras) if signal_extras else None),
        )
        log.info(f"Trade inserted: {direction} {instrument} {contracts}ct @ {entry_price} (id={cur.lastrowid})")
        return cur.lastrowid


def close_trade(
    trade_id:    int,
    exit_price:  float,
    pnl:         float,
    exit_reason: str,
    exit_time:   str,
):
    """Update a trade row with exit details."""
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE trade_log
               SET exit_price = ?, pnl = ?, exit_reason = ?, exit_time = ?
             WHERE id = ?
            """,
            (exit_price, pnl, exit_reason, exit_time, trade_id),
        )
    log.info(f"Trade closed: id={trade_id} exit={exit_price} pnl={pnl:.2f} reason={exit_reason}")


def get_trades_for_date(trade_date: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM trade_log WHERE trade_date = ? ORDER BY entry_time",
            (trade_date,),
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# DAILY STATE
# ─────────────────────────────────────────────

def upsert_daily_state(
    trade_date:         str,
    total_trades:       int,
    winning_trades:     int,
    gross_pnl:          float,
    consecutive_losses: int,
    circuit_breaker_hit: int,
    regime_bias:        str | None = None,
    size_mode:          str | None = None,
    vix_level:          float | None = None,
    notes:              str | None = None,
):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_state
                (date, total_trades, winning_trades, gross_pnl,
                 consecutive_losses, circuit_breaker_hit, regime_bias, size_mode, vix_level, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                total_trades        = excluded.total_trades,
                winning_trades      = excluded.winning_trades,
                gross_pnl           = excluded.gross_pnl,
                consecutive_losses  = excluded.consecutive_losses,
                circuit_breaker_hit = excluded.circuit_breaker_hit,
                regime_bias         = COALESCE(excluded.regime_bias, regime_bias),
                size_mode           = COALESCE(excluded.size_mode, size_mode),
                vix_level           = COALESCE(excluded.vix_level, vix_level),
                notes               = COALESCE(excluded.notes, notes)
            """,
            (trade_date, total_trades, winning_trades, gross_pnl,
             consecutive_losses, circuit_breaker_hit, regime_bias, size_mode, vix_level, notes),
        )
    log.info(f"Daily state upserted for {trade_date}")


def get_daily_state(trade_date: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM daily_state WHERE date = ?", (trade_date,)
        ).fetchone()
    return dict(row) if row else None


def get_recent_daily_states(days: int = 5) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_state ORDER BY date DESC LIMIT ?", (days,)
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# REGIME HISTORY
# ─────────────────────────────────────────────

def insert_regime_event(
    received_at:      str,
    mode:             str,
    bias:             str,
    score:            float | None,
    internals_status: str | None,
    payload:          dict,
):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO regime_history
                (received_at, mode, bias, score, internals_status, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (received_at, mode, bias, score, internals_status, json.dumps(payload)),
        )
    log.info(f"Regime event logged: {mode} {bias} score={score}")


def get_latest_regime(mode: str = "daily") -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM regime_history WHERE mode = ? ORDER BY received_at DESC LIMIT 1",
            (mode,),
        ).fetchone()
    return dict(row) if row else None


# ─────────────────────────────────────────────
# CYNTHIA BRIEFINGS
# ─────────────────────────────────────────────

def insert_cynthia_briefing(
    briefing_date:       str,
    created_at:          str,
    bias:                str | None,
    confidence:          float | None,
    size_recommendation: str | None,
    regime:              str | None,
    vix_level:           float | None,
    payload:             dict,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cynthia_briefings
                (briefing_date, created_at, bias, confidence, size_recommendation,
                 regime, vix_level, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (briefing_date, created_at, bias, confidence, size_recommendation,
             regime, vix_level, json.dumps(payload)),
        )
    log.info(f"Cynthia briefing persisted for {briefing_date} (id={cur.lastrowid})")
    return cur.lastrowid


def get_latest_cynthia_briefing(briefing_date: str | None = None) -> dict | None:
    """Return the most recent briefing, optionally filtered to a specific date."""
    with get_conn() as conn:
        if briefing_date:
            row = conn.execute(
                "SELECT * FROM cynthia_briefings WHERE briefing_date = ? ORDER BY created_at DESC LIMIT 1",
                (briefing_date,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM cynthia_briefings ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
    if not row:
        return None
    result = dict(row)
    try:
        result["payload"] = json.loads(result.pop("payload_json", "{}"))
    except Exception:
        result["payload"] = {}
    return result


# ─────────────────────────────────────────────
# SESSIONS (Andres audit log)
# ─────────────────────────────────────────────

def insert_session(
    session_date:       str,
    configured_at:      str,
    cynthia_confidence: float | None,
    regime:             str | None,
    size_mode:          str,
    daily_loss_limit:   float,
    instruments:        dict,
    strategies:         dict,
    andres_notes:       str | None,
    fallback_mode:      bool = False,
    fallback_reason:    str | None = None,
    inputs:             dict | None = None,
    cynthia_bias:       str | None = None,
    vix_level:          float | None = None,
    runner_enabled:     bool = False,
    second_day_mode:    bool = False,
    gap_and_go_enabled: bool = False,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO sessions
                (session_date, configured_at, cynthia_confidence, cynthia_bias, regime,
                 vix_level, size_mode, daily_loss_limit, runner_enabled, second_day_mode,
                 gap_and_go_enabled, instruments_json, strategies_json, andres_notes,
                 fallback_mode, fallback_reason, inputs_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_date, configured_at, cynthia_confidence, cynthia_bias, regime,
                vix_level, size_mode, daily_loss_limit, int(runner_enabled), int(second_day_mode),
                int(gap_and_go_enabled), json.dumps(instruments), json.dumps(strategies),
                andres_notes, int(fallback_mode), fallback_reason,
                json.dumps(inputs) if inputs else None,
            ),
        )
    log.info(f"Session logged: {session_date} mode={size_mode} (id={cur.lastrowid})")
    return cur.lastrowid


def get_latest_session(session_date: str | None = None) -> dict | None:
    """Return most recent session config, optionally filtered to a specific date."""
    with get_conn() as conn:
        if session_date:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_date = ? ORDER BY configured_at DESC LIMIT 1",
                (session_date,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM sessions ORDER BY configured_at DESC LIMIT 1"
            ).fetchone()
    if not row:
        return None
    result = dict(row)
    for key in ("instruments_json", "strategies_json", "inputs_json"):
        raw = result.pop(key, None)
        field = key.replace("_json", "")
        try:
            result[field] = json.loads(raw) if raw else {}
        except Exception:
            result[field] = {}
    return result


# ─────────────────────────────────────────────
# NEWS EVENTS (Mila)
# ─────────────────────────────────────────────

def insert_news_event(
    event_id:                  str,
    source:                    str,
    headline:                  str,
    summary:                   str | None,
    url:                       str | None,
    published_at:              str,
    severity:                  str,
    affected_instruments:      list,
    direction_bias:            str | None,
    confidence:                float | None,
    recommended_action:        str | None,
    suppress_duration_minutes: int,
    reasoning:                 str | None,
    alert_headline:            str | None,
    alert_sent:                bool,
    regime_at_time:            str | None,
    positions_at_time:         dict | None,
):
    """Insert a classified news event. Silently ignores duplicate event_id."""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO news_events
                (event_id, source, headline, summary, url, published_at,
                 severity, affected_instruments, direction_bias, confidence,
                 recommended_action, suppress_duration_minutes, reasoning,
                 alert_headline, alert_sent, regime_at_time, positions_at_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id, source, headline, summary, url, published_at,
                severity, json.dumps(affected_instruments), direction_bias, confidence,
                recommended_action, suppress_duration_minutes, reasoning,
                alert_headline, int(alert_sent), regime_at_time,
                json.dumps(positions_at_time) if positions_at_time else None,
            ),
        )
    log.info(f"News event persisted: [{severity}] {headline[:60]}")


def get_recent_news_events(hours: int = 4, min_severity: str = "medium") -> list[dict]:
    """Return recent classified events at or above min_severity, ordered newest first."""
    _ORDER = {"critical": 4, "high": 3, "medium": 2, "low": 1, "noise": 0}
    threshold = _ORDER.get(min_severity, 2)

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM news_events
             WHERE ingested_at >= datetime('now', ? || ' hours')
             ORDER BY ingested_at DESC
            """,
            (f"-{hours}",),
        ).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        if _ORDER.get(d.get("severity", "noise"), 0) >= threshold:
            try:
                d["affected_instruments"] = json.loads(d.get("affected_instruments") or "[]")
            except Exception:
                d["affected_instruments"] = []
            result.append(d)
    return result


def get_eod_session(session_date: str) -> dict | None:
    """Return today's EoD session record if it exists (used for dedup guard)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM eod_sessions WHERE session_date = ?", (session_date,)
        ).fetchone()
    return dict(row) if row else None


def insert_eod_session(
    session_date:      str,
    trade_count:       int,
    wins:              int,
    losses:            int,
    win_rate:          float | None,
    realized_pnl:      float,
    gross_profit:      float,
    gross_loss:        float,
    profit_factor:     float | None,
    cb_activations:    int,
    news_suppressions: int,
    auto_closed_count: int,
    close_failed:      int,
    session_grade:     str | None,
    claude_headline:   str | None,
    claude_perf_note:  str | None,
    claude_tomorrow:   str | None,
    discord_posted:    int = 1,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR REPLACE INTO eod_sessions
                (session_date, trade_count, wins, losses, win_rate, realized_pnl,
                 gross_profit, gross_loss, profit_factor, cb_activations, news_suppressions,
                 auto_closed_count, close_failed, session_grade, claude_headline,
                 claude_perf_note, claude_tomorrow, discord_posted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (session_date, trade_count, wins, losses, win_rate, realized_pnl,
             gross_profit, gross_loss, profit_factor, cb_activations, news_suppressions,
             auto_closed_count, close_failed, session_grade, claude_headline,
             claude_perf_note, claude_tomorrow, discord_posted),
        )
    log.info(f"EoD session persisted for {session_date} (grade={session_grade})")
    return cur.lastrowid


def get_recent_eod_sessions(days: int = 5) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM eod_sessions ORDER BY session_date DESC LIMIT ?", (days,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_nieves_events(days: int = 1) -> list[dict]:
    """Return Nieves shutdown events from the last N days, newest first."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM nieves_events
             WHERE triggered_at >= datetime('now', ? || ' days')
             ORDER BY triggered_at DESC
            """,
            (f"-{days}",),
        ).fetchall()
    return [dict(r) for r in rows]


def insert_nieves_event(
    trigger_type:      str,
    triggered_at:      str,
    pnl_at_trigger:    float,
    tradovate_pnl:     float,
    tradier_pnl:       float,
    positions_closed:  str,
    closure_status:    str,
    unconfirmed_count: int,
    duration_ms:       int,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO nieves_events
                (trigger_type, triggered_at, pnl_at_trigger, tradovate_pnl, tradier_pnl,
                 positions_closed, closure_status, unconfirmed_count, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (trigger_type, triggered_at, pnl_at_trigger, tradovate_pnl, tradier_pnl,
             positions_closed, closure_status, unconfirmed_count, duration_ms),
        )
    log.info(f"Nieves event logged: {trigger_type} pnl={pnl_at_trigger:.2f} status={closure_status}")
    return cur.lastrowid


def get_news_event_stats(date_str: str) -> dict:
    """Return event counts for a given date (YYYY-MM-DD)."""
    with get_conn() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM news_events WHERE date(ingested_at) = ?", (date_str,)
        ).fetchone()[0]
        alerts = conn.execute(
            "SELECT COUNT(*) FROM news_events WHERE date(ingested_at) = ? AND alert_sent = 1", (date_str,)
        ).fetchone()[0]
        suppressions = conn.execute(
            """
            SELECT COUNT(*) FROM news_events
             WHERE date(ingested_at) = ?
               AND recommended_action IN ('suppress_all', 'suppress_affected')
            """,
            (date_str,),
        ).fetchone()[0]
    return {"events_today": total, "alerts_sent": alerts, "suppressions_triggered": suppressions}


# ─────────────────────────────────────────────
# LUCAS INTERACTIONS
# ─────────────────────────────────────────────

def insert_lucas_interaction(
    session_id:   str,
    prompt:       str,
    response:     str,
    action_taken: str | None = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO lucas_interactions (session_id, prompt, response, action_taken)
            VALUES (?, ?, ?, ?)
            """,
            (session_id, prompt, response, action_taken),
        )
    return cur.lastrowid


def get_lucas_interactions(session_id: str, limit: int = 50) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM lucas_interactions WHERE session_id = ? ORDER BY timestamp DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# SOCIAL SENTIMENT
# ─────────────────────────────────────────────

def insert_social_event(
    source:       str,
    instrument:   str | None,
    ticker:       str | None,
    event_type:   str,
    sentiment:    str,
    sentiment_ratio: float | None,
    intensity:    str,
    headline:     str,
    raw_metrics:  dict,
    alerted:      bool = False,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO social_sentiment
                (source, instrument, ticker, event_type, sentiment, sentiment_ratio,
                 intensity, headline, raw_metrics_json, alerted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (source, instrument, ticker, event_type, sentiment, sentiment_ratio,
             intensity, headline, json.dumps(raw_metrics), int(alerted)),
        )
    return cur.lastrowid


def get_recent_social_events(hours: int = 4, min_intensity: str = "medium") -> list[dict]:
    _ORDER = {"high": 3, "medium": 2, "low": 1}
    threshold = _ORDER.get(min_intensity, 2)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM social_sentiment
             WHERE timestamp >= datetime('now', ? || ' hours')
             ORDER BY timestamp DESC LIMIT 50
            """,
            (f"-{hours}",),
        ).fetchall()
    return [dict(r) for r in rows if _ORDER.get(dict(r).get("intensity", "low"), 0) >= threshold]


# ─────────────────────────────────────────────
# USERS + AUTH
# ─────────────────────────────────────────────

def create_user(
    email:         str,
    password_hash: str,
    totp_secret:   str,
    role:          str = "viewer",
    first_name:    str | None = None,
    last_name:     str | None = None,
    invited_by:    int | None = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO users (email, first_name, last_name, role, password_hash, totp_secret, invited_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (email, first_name, last_name, role, password_hash, totp_secret, invited_by),
        )
    return cur.lastrowid


def update_user_profile(user_id: int, first_name: str | None, last_name: str | None, email: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET first_name = ?, last_name = ?, email = ? WHERE id = ?",
            (first_name, last_name, email, user_id),
        )


def update_user_theme(user_id: int, theme: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET theme_preference = ? WHERE id = ?",
            (theme, user_id),
        )


def get_user_by_email(email: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ? AND active = 1", (email,)
        ).fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    return dict(row) if row else None


def update_user_last_login(user_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET last_login = datetime('now') WHERE id = ?", (user_id,)
        )


def mark_totp_verified(user_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET totp_verified = 1 WHERE id = ?", (user_id,)
        )


def deactivate_user(user_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))


def list_users() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, email, first_name, last_name, role, totp_verified, invited_by, created_at, last_login, active "
            "FROM users ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def update_user_role(user_id: int, role: str):
    with get_conn() as conn:
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))


def owner_count() -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'owner' AND active = 1"
        ).fetchone()[0]


def create_invite_token(
    token:      str,
    expires_at: str,
    role:       str = "viewer",
    email:      str | None = None,
    created_by: int | None = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO invite_tokens (token, email, role, created_by, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token, email, role, created_by, expires_at),
        )
    return cur.lastrowid


def get_invite_token(token: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM invite_tokens WHERE token = ?", (token,)
        ).fetchone()
    return dict(row) if row else None


def consume_invite_token(token: str, used_by: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE invite_tokens SET used_at = datetime('now'), used_by = ? WHERE token = ?",
            (used_by, token),
        )


def audit_log(event_type: str, ip: str | None, user_id: int | None, path: str | None, success: bool, details: str | None = None):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO security_audit (event_type, ip_address, user_id, path, success, details)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_type, ip, user_id, path, int(success), details),
        )


def get_todays_notable_news(date_str: str) -> list[dict]:
    """Return today's medium+ news events for session summary generation."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT headline, severity, recommended_action, summary, affected_instruments
              FROM news_events
             WHERE date(ingested_at) = ?
               AND LOWER(severity) IN ('high','critical','medium')
             ORDER BY ingested_at DESC LIMIT 20
            """,
            (date_str,),
        ).fetchall()
    return [dict(r) for r in rows]


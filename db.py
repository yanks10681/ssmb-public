"""
SQLite database layer for SSMB.

DB location priority:
  1. DB_PATH env var (explicit override)
  2. /data/ssmb.db  (Render persistent disk)
  3. ./ssmb.db      (local dev fallback)

Tables:
  trade_log       — one row per completed trade lifecycle
  daily_state     — one row per trading day (upserted at EOD)
  regime_history  — append-only log of all /regime webhook events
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
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date    TEXT    NOT NULL,
                instrument    TEXT    NOT NULL,
                strategy      TEXT    NOT NULL DEFAULT '30m',
                direction     TEXT    NOT NULL,
                entry_price   REAL    NOT NULL,
                exit_price    REAL,
                contracts     INTEGER NOT NULL,
                pnl           REAL,
                exit_reason   TEXT,
                entry_time    TEXT,
                exit_time     TEXT
            );

            CREATE TABLE IF NOT EXISTS daily_state (
                date                TEXT PRIMARY KEY,
                total_trades        INTEGER DEFAULT 0,
                winning_trades      INTEGER DEFAULT 0,
                gross_pnl           REAL    DEFAULT 0.0,
                consecutive_losses  INTEGER DEFAULT 0,
                circuit_breaker_hit INTEGER DEFAULT 0,
                regime_bias         TEXT,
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
        """)
    log.info(f"Database initialised at {DB_PATH}")


# ─────────────────────────────────────────────
# TRADE LOG
# ─────────────────────────────────────────────

def insert_trade(
    trade_date:  str,
    instrument:  str,
    strategy:    str,
    direction:   str,
    entry_price: float,
    contracts:   int,
    entry_time:  str,
) -> int:
    """Insert a new trade row at entry. Returns the row id."""
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO trade_log
                (trade_date, instrument, strategy, direction, entry_price, contracts, entry_time)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (trade_date, instrument, strategy, direction, entry_price, contracts, entry_time),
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
    notes:              str | None = None,
):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_state
                (date, total_trades, winning_trades, gross_pnl,
                 consecutive_losses, circuit_breaker_hit, regime_bias, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                total_trades        = excluded.total_trades,
                winning_trades      = excluded.winning_trades,
                gross_pnl           = excluded.gross_pnl,
                consecutive_losses  = excluded.consecutive_losses,
                circuit_breaker_hit = excluded.circuit_breaker_hit,
                regime_bias         = COALESCE(excluded.regime_bias, regime_bias),
                notes               = COALESCE(excluded.notes, notes)
            """,
            (trade_date, total_trades, winning_trades, gross_pnl,
             consecutive_losses, circuit_breaker_hit, regime_bias, notes),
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

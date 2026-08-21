from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,          -- 'binance_ann', 'coinbase_blog', 'cryptopanic', 'telegram_xyz', ...
    source_id TEXT NOT NULL,       -- dedup key within source (URL, tweet id, message id, ...)
    fetched_at REAL NOT NULL,      -- unix ts
    title TEXT,
    body TEXT,
    url TEXT,
    raw_json TEXT,                 -- full source payload for re-classification later
    classified_at REAL,
    classification_json TEXT,      -- llm output: {event_type, tokens, exchanges, confidence, ...}
    action_taken TEXT,             -- 'skip', 'shadow_open_X', 'live_open_X', or null
    UNIQUE(source, source_id)
);

CREATE INDEX IF NOT EXISTS idx_events_fetched ON events(fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_classified ON events(classified_at DESC);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT NOT NULL,          -- 'A', 'B', 'C', 'conviction'
    mode TEXT NOT NULL,            -- 'shadow' | 'live'
    symbol TEXT NOT NULL,
    exchange TEXT NOT NULL,
    side TEXT NOT NULL,            -- 'long' | 'short'
    quantity REAL NOT NULL,        -- base units (e.g. tokens, not USD)
    entry_price REAL NOT NULL,
    entry_at REAL NOT NULL,
    exit_price REAL,
    exit_at REAL,
    pnl_usd REAL,                  -- realized PnL on close
    status TEXT NOT NULL,          -- 'open' | 'closed' | 'cancelled'
    event_id INTEGER,              -- FK to events.id if triggered by event
    metadata_json TEXT,            -- module-specific extras
    FOREIGN KEY (event_id) REFERENCES events(id)
);

CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_module ON trades(module, entry_at DESC);

CREATE TABLE IF NOT EXISTS pnl_daily (
    date TEXT NOT NULL,            -- 'YYYY-MM-DD' UTC
    module TEXT NOT NULL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0,
    trades_count INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, module)
);

CREATE TABLE IF NOT EXISTS module_state (
    module TEXT PRIMARY KEY,       -- 'A', 'B', 'C', 'conviction'
    status TEXT NOT NULL,          -- 'active' | 'halted' | 'paused'
    halt_reason TEXT,
    halted_at REAL,
    last_update REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    -- runtime key/value: llm_spend_today, last_health_check, etc.
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    -- audit trail of every LLM classification, for cost & quality review
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    event_id INTEGER,
    classification TEXT,
    FOREIGN KEY (event_id) REFERENCES events(id)
);

CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls(ts DESC);
"""


class DB:
    """Thread-safe SQLite wrapper with WAL mode for concurrent readers."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        # Initialize schema on a one-off connection
        with sqlite3.connect(self.path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            conn.commit()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        conn.execute("BEGIN")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ---------- events ----------
    def insert_event(self, source: str, source_id: str, title: str, body: str,
                     url: str, raw: dict[str, Any]) -> int | None:
        """Insert an event. Returns new id, or None if duplicate."""
        try:
            cur = self._conn().execute(
                "INSERT INTO events (source, source_id, fetched_at, title, body, url, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (source, source_id, time.time(), title, body, url, json.dumps(raw, default=str)),
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # duplicate

    def mark_event_classified(self, event_id: int, classification: dict[str, Any],
                              action: str = "skip") -> None:
        self._conn().execute(
            "UPDATE events SET classified_at = ?, classification_json = ?, action_taken = ? WHERE id = ?",
            (time.time(), json.dumps(classification, default=str), action, event_id),
        )

    def get_unclassified_events(self, limit: int = 50) -> list[sqlite3.Row]:
        # ORDER BY fetched_at DESC: newest first. Backlog gets processed in idle
        # gaps between fresh signals — but a hot listing that arrives during
        # backlog scan never waits behind 400 stale events.
        cur = self._conn().execute(
            "SELECT * FROM events WHERE classified_at IS NULL ORDER BY fetched_at DESC LIMIT ?",
            (limit,),
        )
        return cur.fetchall()

    # ---------- trades ----------
    def insert_trade(self, module: str, mode: str, symbol: str, exchange: str,
                     side: str, quantity: float, entry_price: float,
                     event_id: int | None = None, metadata: dict | None = None) -> int:
        cur = self._conn().execute(
            """INSERT INTO trades
               (module, mode, symbol, exchange, side, quantity, entry_price, entry_at,
                status, event_id, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
            (module, mode, symbol, exchange, side, quantity, entry_price, time.time(),
             event_id, json.dumps(metadata or {}, default=str)),
        )
        return cur.lastrowid

    def close_trade(self, trade_id: int, exit_price: float, pnl_usd: float) -> None:
        self._conn().execute(
            """UPDATE trades SET exit_price = ?, exit_at = ?, pnl_usd = ?, status = 'closed'
               WHERE id = ?""",
            (exit_price, time.time(), pnl_usd, trade_id),
        )

    def open_trades(self, module: str | None = None) -> list[sqlite3.Row]:
        if module:
            cur = self._conn().execute(
                "SELECT * FROM trades WHERE status = 'open' AND module = ?", (module,)
            )
        else:
            cur = self._conn().execute("SELECT * FROM trades WHERE status = 'open'")
        return cur.fetchall()

    # ---------- pnl ----------
    def update_daily_pnl(self, date: str, module: str, pnl_delta: float, won: bool) -> None:
        """Atomically add `pnl_delta` to today's PnL for a module."""
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO pnl_daily (date, module, realized_pnl_usd, trades_count, wins, losses)
                   VALUES (?, ?, ?, 1, ?, ?)
                   ON CONFLICT(date, module) DO UPDATE SET
                     realized_pnl_usd = realized_pnl_usd + excluded.realized_pnl_usd,
                     trades_count = trades_count + 1,
                     wins = wins + excluded.wins,
                     losses = losses + excluded.losses""",
                (date, module, pnl_delta, 1 if won else 0, 0 if won else 1),
            )

    def day_pnl(self, date: str) -> float:
        cur = self._conn().execute(
            "SELECT COALESCE(SUM(realized_pnl_usd), 0) FROM pnl_daily WHERE date = ?", (date,)
        )
        return float(cur.fetchone()[0])

    def cum_pnl(self) -> float:
        cur = self._conn().execute("SELECT COALESCE(SUM(realized_pnl_usd), 0) FROM pnl_daily")
        return float(cur.fetchone()[0])

    def week_pnl(self, start_date: str) -> float:
        cur = self._conn().execute(
            "SELECT COALESCE(SUM(realized_pnl_usd), 0) FROM pnl_daily WHERE date >= ?",
            (start_date,),
        )
        return float(cur.fetchone()[0])

    # ---------- live-only pnl (safety-critical) ----------
    # day_pnl/week_pnl/cum_pnl above read pnl_daily, which is written from
    # EVERY module close regardless of mode — shadow and live PnL land in the
    # same bucket. Found 2026-07-08: after arming live, the health log showed
    # "day=+$2.89" from a purely shadow close while zero real dollars moved.
    # That's a display bug when it's cosmetic — but the exact same contaminated
    # numbers feed RiskManager's drawdown halt. A big shadow gain could MASK a
    # real loss and delay the halt past the point real money should have
    # stopped; a big shadow loss could falsely halt live trading over paper
    # money. The halt MUST be computed from live trades only. These query the
    # `trades` table directly (mode is per-row ground truth) instead of the
    # mode-blind aggregate table.
    def day_pnl_live(self, date_utc: str) -> float:
        cur = self._conn().execute(
            """SELECT COALESCE(SUM(pnl_usd), 0) FROM trades
               WHERE status = 'closed' AND mode = 'live'
                 AND strftime('%Y-%m-%d', datetime(exit_at, 'unixepoch')) = ?""",
            (date_utc,),
        )
        return float(cur.fetchone()[0])

    def week_pnl_live(self, start_date_utc: str) -> float:
        cur = self._conn().execute(
            """SELECT COALESCE(SUM(pnl_usd), 0) FROM trades
               WHERE status = 'closed' AND mode = 'live'
                 AND strftime('%Y-%m-%d', datetime(exit_at, 'unixepoch')) >= ?""",
            (start_date_utc,),
        )
        return float(cur.fetchone()[0])

    def cum_pnl_live(self) -> float:
        cur = self._conn().execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) FROM trades WHERE status = 'closed' AND mode = 'live'"
        )
        return float(cur.fetchone()[0])

    # ---------- module state ----------
    def set_module_state(self, module: str, status: str, reason: str | None = None) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO module_state (module, status, halt_reason, halted_at, last_update)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(module) DO UPDATE SET
                     status = excluded.status,
                     halt_reason = excluded.halt_reason,
                     halted_at = excluded.halted_at,
                     last_update = excluded.last_update""",
                (module, status, reason,
                 time.time() if status == "halted" else None, time.time()),
            )

    def get_module_state(self, module: str) -> sqlite3.Row | None:
        cur = self._conn().execute("SELECT * FROM module_state WHERE module = ?", (module,))
        return cur.fetchone()

    # ---------- kv ----------
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        cur = self._conn().execute("SELECT value FROM kv WHERE key = ?", (key,))
        row = cur.fetchone()
        return row[0] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self._conn().execute(
            """INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
            (key, value, time.time()),
        )

    # ---------- llm audit ----------
    def log_llm_call(self, model: str, input_tokens: int, output_tokens: int,
                     cost_usd: float, event_id: int | None, classification: str) -> None:
        self._conn().execute(
            """INSERT INTO llm_calls (ts, model, input_tokens, output_tokens, cost_usd,
                                     event_id, classification)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), model, input_tokens, output_tokens, cost_usd, event_id, classification),
        )

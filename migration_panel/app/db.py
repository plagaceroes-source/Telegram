"""SQLite: участники, журнал операций, ключ-значение состояния."""
import sqlite3
import threading
import time

from .config import DB_PATH, secure_file

_lock = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
secure_file(DB_PATH)

_conn.executescript(
    """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS members (
    tg_id       INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    last_name   TEXT,
    is_bot      INTEGER NOT NULL DEFAULT 0,
    is_deleted  INTEGER NOT NULL DEFAULT 0,
    access_hash INTEGER,
    in_target   INTEGER NOT NULL DEFAULT 0,
    -- pending | in_target | excluded_bot | excluded_deleted | added | unavailable | error
    status      TEXT NOT NULL DEFAULT 'pending',
    reason      TEXT,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_members_status ON members(status);
CREATE TABLE IF NOT EXISTS operations (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id     INTEGER,
    username  TEXT,
    status    TEXT NOT NULL,
    reason    TEXT,
    ts        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_status ON operations(status);
"""
)
_conn.commit()


def execute(sql, params=()):
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur


def executemany(sql, rows):
    with _lock:
        _conn.executemany(sql, rows)
        _conn.commit()


def query(sql, params=()):
    with _lock:
        return [dict(r) for r in _conn.execute(sql, params).fetchall()]


def get_kv(key, default=None):
    rows = query("SELECT value FROM kv WHERE key=?", (key,))
    return rows[0]["value"] if rows else default


def set_kv(key, value):
    execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, None if value is None else str(value)))


def log_op(tg_id, username, status, reason=None):
    execute("INSERT INTO operations(tg_id,username,status,reason,ts) VALUES(?,?,?,?,?)",
            (tg_id, username, status, reason, time.time()))


def stats():
    def one(sql, p=()):
        return query(sql, p)[0]["c"]

    return {
        "total": one("SELECT COUNT(*) c FROM members") + 0,
        "profiles": one("SELECT COUNT(*) c FROM members"),
        "in_target": one("SELECT COUNT(*) c FROM members WHERE status='in_target'"),
        "added": one("SELECT COUNT(*) c FROM members WHERE status='added'"),
        "unavailable": one("SELECT COUNT(*) c FROM members WHERE status='unavailable'"),
        "errors": one("SELECT COUNT(*) c FROM members WHERE status='error'"),
        "excluded": one("SELECT COUNT(*) c FROM members WHERE status LIKE 'excluded_%'"),
        "pending": one("SELECT COUNT(*) c FROM members WHERE status='pending'"),
    }

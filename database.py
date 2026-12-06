import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DATABASE_PATH", "app.db")
_db_dir = os.path.dirname(DB_PATH)
if _db_dir and not os.path.exists(_db_dir):
    os.makedirs(_db_dir, exist_ok=True)


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            session_id TEXT PRIMARY KEY,
            unlimited_until TEXT,
            files_today INTEGER DEFAULT 0,
            day TEXT,
            free_trials_used INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            status TEXT NOT NULL,
            amount TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS translation_cache (
            text_hash TEXT PRIMARY KEY,
            source_lang TEXT,
            target_lang TEXT,
            engine TEXT,
            translated TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_payments_session ON payments(session_id);
        CREATE INDEX IF NOT EXISTS idx_cache_lang ON translation_cache(source_lang, target_lang);
        CREATE INDEX IF NOT EXISTS idx_cache_created ON translation_cache(created_at);
        """)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "free_trials_used" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN free_trials_used INTEGER DEFAULT 0")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(translation_cache)").fetchall()]
        if "engine" not in cols:
            conn.execute("ALTER TABLE translation_cache ADD COLUMN engine TEXT")
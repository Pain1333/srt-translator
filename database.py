"""SQLite access layer for the FastAPI application.

Provides:
    * ``_connect()``      - configured sqlite3 connection (WAL, busy_timeout, ...)
    * ``get_db()``        - context manager with commit/rollback/close
    * ``init_db()``       - idempotent schema creation + migrations
    * ``dedupe_emails()`` - email de-duplication helper (returns cleared count)
    * ``db_info()``       - diagnostics dictionary
"""
from __future__ import annotations

import logging
import os
import sqlite3
import random
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("db")

DB_PATH = os.getenv("DATABASE_PATH", "app.db")
ACCESS_CODE_TTL_DAYS = int(os.getenv("ACCESS_CODE_TTL_DAYS", "365") or 365)
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
_db_dir = os.path.dirname(DB_PATH)
if _db_dir and not os.path.exists(_db_dir):
    os.makedirs(_db_dir, exist_ok=True)


def _warn(message: str) -> None:
    """Log a warning and mirror it to stderr (used by best-effort migrations)."""
    logger.warning(message)
    print(f"WARNING: {message}", file=sys.stderr)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA temp_store=MEMORY")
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


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    """Return the column names of ``table`` (empty list if it does not exist)."""
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return []
    return [row[1] for row in rows]


def _migrate_add_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> bool:
    """Add ``column`` to ``table`` when it is missing. Returns True if added."""
    columns = _table_columns(conn, table)
    if not columns or column in columns:
        return False
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        logger.info("migration: added %s.%s", table, column)
        return True
    except sqlite3.Error as exc:
        _warn(f"migration failed for {table}.{column}: {exc}")
        return False


def _dedupe_emails_on(conn: sqlite3.Connection) -> int:
    """Null out duplicated e-mails on an open connection; return cleared count.

    Winner priority per e-mail:
        1. row with a non-empty ``unlimited_until``
        2. latest ``created_at``
        3. any remaining row (deterministic tie-break)

    Rows are never deleted - only ``email`` is set to NULL - so that sessions
    and payments attached to the losing rows stay intact.
    """
    try:
        if "email" not in _table_columns(conn, "users"):
            return 0

        duplicates = conn.execute(
            """
            SELECT email
            FROM users
            WHERE email IS NOT NULL AND email != ''
            GROUP BY email
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        if not duplicates:
            return 0

        cleared = 0
        for row in duplicates:
            email = row[0]
            try:
                candidates: Iterable[sqlite3.Row] = conn.execute(
                    """
                    SELECT session_id,
                           unlimited_until,
                           created_at
                    FROM users
                    WHERE email = ?
                    ORDER BY rowid
                    """,
                    (email,),
                ).fetchall()
            except sqlite3.Error as exc:
                _warn(f"dedupe: cannot read rows for a duplicated email: {exc}")
                continue

            def _sort_key(item: Tuple[int, sqlite3.Row]):
                idx, r = item
                unlimited = (r["unlimited_until"] or "").strip() != ""
                created = r["created_at"] or ""
                # Higher tuple wins: unlimited flag, newest created_at,
                # then lowest row order (stable, deterministic).
                return (1 if unlimited else 0, str(created), -idx)

            ranked = sorted(enumerate(candidates), key=_sort_key, reverse=True)
            losers = [r["session_id"] for _, r in ranked[1:]]
            if not losers:
                continue
            placeholders = ",".join("?" for _ in losers)
            try:
                cur = conn.execute(
                    f"UPDATE users SET email = NULL WHERE session_id IN ({placeholders}) ORDER BY rowid",
                    losers,
                )
                cleared += cur.rowcount if cur.rowcount and cur.rowcount > 0 else len(losers)
            except sqlite3.Error as exc:
                _warn(f"dedupe: cannot clear duplicated emails: {exc}")
        return cleared
    except Exception as exc:  # pragma: no cover - defensive
        _warn(f"dedupe_emails failed: {exc}")
        return 0


def dedupe_emails() -> int:
    """De-duplicate ``users.email`` values and return the number of cleared rows."""
    try:
        with get_db() as conn:
            return _dedupe_emails_on(conn)
    except Exception as exc:
        _warn(f"dedupe_emails failed: {exc}")
        return 0


def init_db() -> None:
    """Create the schema if needed and run all idempotent migrations."""
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                session_id TEXT PRIMARY KEY,
                unlimited_until TEXT,
                files_today INTEGER DEFAULT 0,
                day TEXT,
                free_trials_used INTEGER DEFAULT 0,
                email TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS payments (
                payment_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                amount TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                activated_at TEXT,
                activated_session_id TEXT,
                confirmation_url TEXT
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
            CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
            CREATE INDEX IF NOT EXISTS idx_payments_created ON payments(created_at);
            CREATE INDEX IF NOT EXISTS idx_users_unlimited ON users(unlimited_until);
            CREATE TABLE IF NOT EXISTS access_codes (
                code TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                email TEXT,
                days INTEGER DEFAULT 30,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                used_at TEXT,
                used_by TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_codes_session ON access_codes(session_id);
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT UNIQUE,
                sid TEXT,
                rating INTEGER NOT NULL,
                text TEXT,
                engine TEXT,
                target_lang TEXT,
                rows INTEGER DEFAULT 0,
                published INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_reviews_created ON reviews(created_at);
            CREATE INDEX IF NOT EXISTS idx_reviews_published ON reviews(published, created_at);
            """
        )

        # --- column migrations (idempotent, driven by PRAGMA table_info) -------
        _migrate_add_column(conn, "users", "unlimited_until", "TEXT")
        _migrate_add_column(conn, "users", "files_today", "INTEGER DEFAULT 0")
        _migrate_add_column(conn, "users", "day", "TEXT")
        _migrate_add_column(conn, "users", "free_trials_used", "INTEGER DEFAULT 0")
        _migrate_add_column(conn, "users", "email", "TEXT")
        _migrate_add_column(conn, "users", "created_at", "TEXT DEFAULT CURRENT_TIMESTAMP")

        _migrate_add_column(conn, "payments", "status", "TEXT")
        _migrate_add_column(conn, "payments", "amount", "TEXT")
        _migrate_add_column(conn, "payments", "created_at", "TEXT DEFAULT CURRENT_TIMESTAMP")
        _migrate_add_column(conn, "payments", "updated_at", "TEXT DEFAULT CURRENT_TIMESTAMP")
        _migrate_add_column(conn, "payments", "activated_at", "TEXT")
        _migrate_add_column(conn, "payments", "activated_session_id", "TEXT")
        _migrate_add_column(conn, "payments", "confirmation_url", "TEXT")

        _migrate_add_column(conn, "translation_cache", "source_lang", "TEXT")
        _migrate_add_column(conn, "translation_cache", "target_lang", "TEXT")
        _migrate_add_column(conn, "translation_cache", "engine", "TEXT")
        _migrate_add_column(conn, "translation_cache", "translated", "TEXT")
        _migrate_add_column(conn, "translation_cache", "created_at", "TEXT DEFAULT CURRENT_TIMESTAMP")

        # email — метаданные сессии, не ключ: уникальность снята (ломала оплату при смене cookie)
        try:
            conn.execute("DROP INDEX IF EXISTS idx_users_email_unique")
        except Exception:
            pass

        # non-unique e-mail index kept for lookups
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        except Exception as exc:
            _warn(f"email index migration failed: {exc}")


def _norm_code(code) -> str:
    if code is None:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(code).upper())


def _gen_code(conn) -> str:
    for _ in range(1000):
        code = "".join(random.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        try:
            row = conn.execute("SELECT 1 FROM access_codes WHERE code = ?", (code,)).fetchone()
        except Exception:
            return code
        if row is None:
            return code
    return "".join(random.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def create_access_code(session_id: str, email: str = "", days: int = 30) -> str:
    session_id = str(session_id or "")
    email = str(email or "")
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 30
    with get_db() as conn:
        row = conn.execute(
            "SELECT code FROM access_codes WHERE session_id = ? AND used_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
        if row is not None and row["code"]:
            return str(row["code"])
        code = _gen_code(conn)
        conn.execute("INSERT INTO access_codes (code, session_id, email, days) VALUES (?, ?, ?, ?)",
                     (code, session_id, email, days))
        return code


def get_code_for_session(session_id: str) -> Optional[dict]:
    session_id = str(session_id or "")
    with get_db() as conn:
        row = conn.execute(
            "SELECT code, session_id, email, days, created_at, used_at, used_by "
            "FROM access_codes WHERE session_id = ? AND used_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
        return dict(row) if row is not None else None


def find_access_code(code: str) -> Optional[dict]:
    normalized = _norm_code(code)
    if not normalized:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT code, session_id, email, days, created_at, used_at, used_by "
            "FROM access_codes WHERE code = ?", (normalized,)).fetchone()
        return dict(row) if row is not None else None


def mark_code_used(code: str, used_by: str = "") -> bool:
    normalized = _norm_code(code)
    if not normalized:
        return False
    try:
        with get_db() as conn:
            cur = conn.execute(
                "UPDATE access_codes SET used_at = CURRENT_TIMESTAMP, used_by = ? "
                "WHERE code = ? AND used_at IS NULL", (str(used_by or ""), normalized))
            return cur.rowcount == 1
    except Exception as exc:
        _warn(f"mark_code_used failed: {exc}")
        return False


def redeem_code_atomic(code: str, sid: str, days: int):
    """Погашение кода и продление подписки в одной транзакции. Возвращает until или None."""
    normalized = _norm_code(code)
    if not normalized or not sid:
        return None
    now = datetime.now()
    base = now
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE access_codes SET used_at = CURRENT_TIMESTAMP, used_by = ? "
            "WHERE code = ? AND used_at IS NULL", (str(sid), normalized))
        if cur.rowcount != 1:
            return None
        row = conn.execute("SELECT unlimited_until FROM users WHERE session_id = ?", (sid,)).fetchone()
        if row and row["unlimited_until"]:
            try:
                cur_dt = datetime.fromisoformat(row["unlimited_until"])
                if cur_dt > base:
                    base = cur_dt
            except ValueError:
                pass
        until = (base + timedelta(days=max(1, int(days)))).isoformat()
        conn.execute(
            "INSERT INTO users (session_id, unlimited_until, files_today, day, free_trials_used) "
            "VALUES (?, ?, 0, ?, 0) ON CONFLICT(session_id) DO UPDATE SET unlimited_until = excluded.unlimited_until, "
            "files_today = 0, day = excluded.day, free_trials_used = 0",
            (sid, until, now.date().isoformat()))
    return until


def db_info() -> Dict[str, Any]:
    """Return a diagnostics dictionary describing the current database."""
    info: Dict[str, Any] = {
        "db_path": DB_PATH,
        "db_abs": os.path.abspath(DB_PATH),
        "db_exists": False,
        "db_size": 0,
        "is_absolute": os.path.isabs(DB_PATH),
        "wal_enabled": None,
        "users": 0,
        "payments": 0,
        "cache": 0,
        "looks_ephemeral": False,
        "duplicate_emails": None,
        "sessions_with_email": None,
        "active_subscriptions": None,
    }
    try:
        info["db_exists"] = os.path.exists(DB_PATH)
        if info["db_exists"]:
            try:
                info["db_size"] = os.path.getsize(DB_PATH)
            except OSError as exc:
                info["db_size_error"] = str(exc)

        normalized = os.path.abspath(DB_PATH).replace("\\", "/")
        info["looks_ephemeral"] = bool(
            (not info["is_absolute"])
            or normalized == "/app"
            or normalized.startswith("/app/")
        )

        with get_db() as conn:
            try:
                row = conn.execute("PRAGMA journal_mode").fetchone()
                if row is not None:
                    info["wal_enabled"] = str(row[0])
            except sqlite3.Error as exc:
                info["wal_error"] = str(exc)

            for key, table in (
                ("users", "users"),
                ("payments", "payments"),
                ("cache", "translation_cache"),
            ):
                try:
                    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                    info[key] = int(row[0]) if row is not None else 0
                except sqlite3.Error as exc:
                    info[f"{key}_error"] = str(exc)

            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT email FROM users WHERE email IS NOT NULL GROUP BY email HAVING COUNT(*) > 1)"
                ).fetchone()
                info["duplicate_emails"] = int(row[0]) if row is not None else 0
            except Exception as exc:
                info["duplicate_emails"] = None
                info["duplicate_emails_error"] = str(exc)

            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE email IS NOT NULL"
                ).fetchone()
                info["sessions_with_email"] = int(row[0]) if row is not None else 0
            except Exception as exc:
                info["sessions_with_email"] = None
                info["sessions_with_email_error"] = str(exc)

            try:
                from datetime import datetime as _dt
                row = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE unlimited_until IS NOT NULL AND unlimited_until > ?",
                    (_dt.now().isoformat(),),
                ).fetchone()
                info["active_subscriptions"] = int(row[0]) if row is not None else 0
            except Exception as exc:
                info["active_subscriptions"] = None
                info["active_subscriptions_error"] = str(exc)
    except Exception as exc:
        info["error"] = str(exc)
    return info

# --- reviews ---------------------------------------------------------------

REVIEW_MAX_TEXT = 500
_BAD_LINK_RE = re.compile(r"(https?://|www\.|t\.me/|@[A-Za-z0-9_]{4,})", re.I)


def add_review(task_id: str, sid: str, rating: int, text: str = "",
               engine: str = "", target_lang: str = "", rows: int = 0) -> dict:
    """Upsert one review per task_id. Returns {ok, rating, published, updated}."""
    try:
        rating = int(rating)
    except (TypeError, ValueError):
        rating = 0
    if rating < 1 or rating > 5:
        return {"ok": False, "reason": "rating"}
    tid = str(task_id or "").strip()[:64]
    if not tid:
        return {"ok": False, "reason": "task"}
    body = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text or "")).strip()[:REVIEW_MAX_TEXT]
    published = 0 if _BAD_LINK_RE.search(body) else 1
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT id FROM reviews WHERE task_id = ?", (tid,)).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE reviews SET rating = ?, text = ?, published = ?, engine = ?, "
                    "target_lang = ?, rows = ? WHERE task_id = ?",
                    (rating, body, published, str(engine or "")[:32], str(target_lang or "")[:16], int(rows or 0), tid),
                )
                updated = True
            else:
                conn.execute(
                    "INSERT INTO reviews (task_id, sid, rating, text, engine, target_lang, rows, published) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (tid, str(sid or ""), rating, body, str(engine or "")[:32], str(target_lang or "")[:16], int(rows or 0), published),
                )
                updated = False
        return {"ok": True, "rating": rating, "published": bool(published), "updated": updated}
    except Exception as exc:
        logger.warning("add_review failed: %s", exc)
        return {"ok": False, "reason": "db"}


def get_review_for_task(task_id: str) -> Optional[dict]:
    try:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM reviews WHERE task_id = ?", (str(task_id or ""),)).fetchone()
        return dict(row) if row is not None else None
    except Exception:
        return None


def review_stats(by_engine: bool = False) -> dict:
    out = {"count": 0, "avg": 0.0, "dist": {}, "engines": []}
    try:
        with get_db() as conn:
            row = conn.execute("SELECT COUNT(*) AS n, AVG(rating) AS a FROM reviews WHERE published = 1").fetchone()
            out["count"] = int(row["n"] or 0) if row is not None else 0
            out["avg"] = round(float(row["a"] or 0), 2) if row is not None else 0.0
            for r in conn.execute("SELECT rating, COUNT(*) AS n FROM reviews WHERE published = 1 GROUP BY rating").fetchall():
                out["dist"][str(int(r["rating"]))] = int(r["n"])
            if by_engine:
                for r in conn.execute(
                    "SELECT engine, COUNT(*) AS n, AVG(rating) AS a FROM reviews "
                    "WHERE published = 1 AND engine IS NOT NULL AND engine <> '' GROUP BY engine"
                ).fetchall():
                    out["engines"].append({"engine": r["engine"], "count": int(r["n"]), "avg": round(float(r["a"] or 0), 2)})
    except Exception as exc:
        logger.warning("review_stats failed: %s", exc)
    return out


def list_reviews(limit: int = 50, offset: int = 0) -> List[dict]:
    try:
        limit = max(1, min(200, int(limit or 50)))
        offset = max(0, int(offset or 0))
        with get_db() as conn:
            rows = conn.execute(
                "SELECT task_id, rating, text, engine, target_lang, rows, created_at "
                "FROM reviews WHERE published = 1 ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.warning("list_reviews failed: %s", exc)
        return []
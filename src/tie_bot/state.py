import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .checker import CheckResult

DB_PATH = Path("memory/checks.db")
LOG_PATH = Path("memory/checks.log")
OPTION_CACHE_TTL_SECONDS = 365 * 24 * 60 * 60


@dataclass(frozen=True)
class User:
    chat_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None


@dataclass(frozen=True)
class SearchProfile:
    id: int
    chat_id: int
    province_value: str
    province_label: str
    office_value: str
    office_label: str
    year: int
    lot_number: int
    is_active: bool = True
    is_paused: bool = False
    ready_notified: bool = False


@dataclass(frozen=True)
class ConversationState:
    chat_id: int
    step: str
    data: dict


@dataclass(frozen=True)
class LotCacheEntry:
    province_value: str
    office_value: str
    year: int
    current_lot: int
    raw_header: str
    status_text: str
    fetched_at: float
    error_count: int = 0
    backoff_until: float = 0.0
    last_error: str | None = None


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER,
                timestamp TEXT NOT NULL,
                is_ready INTEGER NOT NULL,
                your_lot INTEGER,
                current_lot INTEGER,
                status_text TEXT,
                raw_header TEXT,
                snapshot_path TEXT,
                error TEXT
            )
        """)
        _ensure_column(conn, "checks", "profile_id", "INTEGER")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS flags (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL UNIQUE,
                province_value TEXT NOT NULL,
                province_label TEXT NOT NULL,
                office_value TEXT NOT NULL,
                office_label TEXT NOT NULL,
                year INTEGER NOT NULL,
                lot_number INTEGER NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                is_paused INTEGER NOT NULL DEFAULT 0,
                ready_notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (chat_id) REFERENCES users(chat_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversation_state (
                chat_id INTEGER PRIMARY KEY,
                step TEXT NOT NULL,
                data_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (chat_id) REFERENCES users(chat_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS option_cache (
                kind TEXT NOT NULL,
                parent_value TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                fetched_at REAL NOT NULL,
                PRIMARY KEY (kind, parent_value)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS lot_cache (
                province_value TEXT NOT NULL,
                office_value TEXT NOT NULL,
                year INTEGER NOT NULL,
                current_lot INTEGER NOT NULL DEFAULT 0,
                raw_header TEXT NOT NULL DEFAULT '',
                status_text TEXT NOT NULL DEFAULT '',
                fetched_at REAL NOT NULL,
                error_count INTEGER NOT NULL DEFAULT 0,
                backoff_until REAL NOT NULL DEFAULT 0,
                last_error TEXT,
                PRIMARY KEY (province_value, office_value, year)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_checks_profile_recent
            ON checks(profile_id, id DESC)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_search_profiles_active_paused_id
            ON search_profiles(is_active, is_paused, id)
        """)
        conn.execute(
            "INSERT OR IGNORE INTO flags (key, value) VALUES ('ready_notified', '0')"
        )


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _user_from_row(row: sqlite3.Row) -> User:
    return User(
        chat_id=row["chat_id"],
        username=row["username"],
        first_name=row["first_name"],
        last_name=row["last_name"],
    )


def _profile_from_row(row: sqlite3.Row) -> SearchProfile:
    return SearchProfile(
        id=row["id"],
        chat_id=row["chat_id"],
        province_value=row["province_value"],
        province_label=row["province_label"],
        office_value=row["office_value"],
        office_label=row["office_label"],
        year=row["year"],
        lot_number=row["lot_number"],
        is_active=bool(row["is_active"]),
        is_paused=bool(row["is_paused"]),
        ready_notified=bool(row["ready_notified"]),
    )


def _check_result_from_row(row: sqlite3.Row) -> CheckResult:
    return CheckResult(
        is_ready=bool(row["is_ready"]),
        your_lot=row["your_lot"] or 0,
        current_lot=row["current_lot"] or 0,
        status_text=row["status_text"] or "",
        raw_header=row["raw_header"] or "",
        snapshot_path=row["snapshot_path"],
        error=row["error"],
    )


def _lot_cache_from_row(row: sqlite3.Row) -> LotCacheEntry:
    return LotCacheEntry(
        province_value=str(row["province_value"] or ""),
        office_value=str(row["office_value"] or ""),
        year=int(row["year"] or 0),
        current_lot=int(row["current_lot"] or 0),
        raw_header=str(row["raw_header"] or ""),
        status_text=str(row["status_text"] or ""),
        fetched_at=float(row["fetched_at"] or 0.0),
        error_count=int(row["error_count"] or 0),
        backoff_until=float(row["backoff_until"] or 0.0),
        last_error=row["last_error"],
    )


def upsert_user(
    chat_id: int,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> User:
    ts = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO users (chat_id, username, first_name, last_name, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   username = excluded.username,
                   first_name = excluded.first_name,
                   last_name = excluded.last_name,
                   updated_at = excluded.updated_at""",
            (chat_id, username, first_name, last_name, ts, ts),
        )
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
    return _user_from_row(row)


def save_search_profile(
    chat_id: int,
    province_value: str,
    province_label: str,
    office_value: str,
    office_label: str,
    year: int,
    lot_number: int,
) -> SearchProfile:
    upsert_user(chat_id)
    ts = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO search_profiles
               (chat_id, province_value, province_label, office_value, office_label, year,
                lot_number, is_active, is_paused, ready_notified, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   province_value = excluded.province_value,
                   province_label = excluded.province_label,
                   office_value = excluded.office_value,
                   office_label = excluded.office_label,
                   year = excluded.year,
                   lot_number = excluded.lot_number,
                   is_active = 1,
                   is_paused = 0,
                   ready_notified = 0,
                   updated_at = excluded.updated_at""",
            (
                chat_id,
                province_value,
                province_label,
                office_value,
                office_label,
                int(year),
                int(lot_number),
                ts,
                ts,
            ),
        )
        row = conn.execute(
            "SELECT * FROM search_profiles WHERE chat_id = ?", (chat_id,)
        ).fetchone()
    return _profile_from_row(row)


def get_search_profile_by_chat_id(chat_id: int) -> SearchProfile | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM search_profiles WHERE chat_id = ? AND is_active = 1",
            (chat_id,),
        ).fetchone()
    return _profile_from_row(row) if row else None


def get_search_profile(profile_id: int) -> SearchProfile | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM search_profiles WHERE id = ? AND is_active = 1",
            (profile_id,),
        ).fetchone()
    return _profile_from_row(row) if row else None


def list_active_profiles() -> list[SearchProfile]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM search_profiles
               WHERE is_active = 1 AND is_paused = 0
               ORDER BY id"""
        ).fetchall()
    return [_profile_from_row(row) for row in rows]


def set_profile_paused(chat_id: int, paused: bool) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE search_profiles
               SET is_paused = ?, updated_at = ?
               WHERE chat_id = ? AND is_active = 1""",
            (int(paused), datetime.now().isoformat(), chat_id),
        )
    return cur.rowcount > 0


def reset_user_profile(chat_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE search_profiles
               SET is_active = 0, ready_notified = 0, updated_at = ?
               WHERE chat_id = ?""",
            (datetime.now().isoformat(), chat_id),
        )
        conn.execute("DELETE FROM conversation_state WHERE chat_id = ?", (chat_id,))


def set_conversation_state(chat_id: int, step: str, data: dict | None = None) -> None:
    upsert_user(chat_id)
    with _connect() as conn:
        conn.execute(
            """INSERT INTO conversation_state (chat_id, step, data_json, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                   step = excluded.step,
                   data_json = excluded.data_json,
                   updated_at = excluded.updated_at""",
            (chat_id, step, json.dumps(data or {}), datetime.now().isoformat()),
        )


def get_conversation_state(chat_id: int) -> ConversationState | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM conversation_state WHERE chat_id = ?", (chat_id,)
        ).fetchone()
    if not row:
        return None
    return ConversationState(
        chat_id=row["chat_id"],
        step=row["step"],
        data=json.loads(row["data_json"] or "{}"),
    )


def clear_conversation_state(chat_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM conversation_state WHERE chat_id = ?", (chat_id,))


def set_cached_options(kind: str, parent_value: str | None, options: list[dict]) -> None:
    parent = parent_value or ""
    with _connect() as conn:
        conn.execute(
            """INSERT INTO option_cache (kind, parent_value, payload_json, fetched_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(kind, parent_value) DO UPDATE SET
                   payload_json = excluded.payload_json,
                   fetched_at = excluded.fetched_at""",
            (kind, parent, json.dumps(options), time.time()),
        )


def get_cached_options(
    kind: str,
    parent_value: str | None = None,
    max_age_seconds: int = OPTION_CACHE_TTL_SECONDS,
) -> list[dict] | None:
    parent = parent_value or ""
    with _connect() as conn:
        row = conn.execute(
            """SELECT payload_json, fetched_at FROM option_cache
               WHERE kind = ? AND parent_value = ?""",
            (kind, parent),
        ).fetchone()
    if not row:
        return None
    if max_age_seconds > 0 and time.time() - float(row["fetched_at"]) > max_age_seconds:
        return None
    return json.loads(row["payload_json"])


def get_lot_cache_entry(province_value: str, office_value: str, year: int) -> LotCacheEntry | None:
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM lot_cache
               WHERE province_value = ? AND office_value = ? AND year = ?""",
            (province_value, office_value, int(year)),
        ).fetchone()
    return _lot_cache_from_row(row) if row else None


def upsert_lot_cache_success(
    province_value: str,
    office_value: str,
    year: int,
    current_lot: int,
    raw_header: str,
    status_text: str,
) -> None:
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO lot_cache
               (province_value, office_value, year, current_lot, raw_header, status_text,
                fetched_at, error_count, backoff_until, last_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, NULL)
               ON CONFLICT(province_value, office_value, year) DO UPDATE SET
                   current_lot = excluded.current_lot,
                   raw_header = excluded.raw_header,
                   status_text = excluded.status_text,
                   fetched_at = excluded.fetched_at,
                   error_count = 0,
                   backoff_until = 0,
                   last_error = NULL""",
            (
                province_value,
                office_value,
                int(year),
                int(current_lot),
                raw_header,
                status_text,
                now,
            ),
        )


def mark_lot_cache_error(
    province_value: str,
    office_value: str,
    year: int,
    error_message: str,
    backoff_seconds: int,
) -> None:
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO lot_cache
               (province_value, office_value, year, current_lot, raw_header, status_text,
                fetched_at, error_count, backoff_until, last_error)
               VALUES (?, ?, ?, 0, '', '', ?, 1, ?, ?)
               ON CONFLICT(province_value, office_value, year) DO UPDATE SET
                   fetched_at = excluded.fetched_at,
                   error_count = lot_cache.error_count + 1,
                   backoff_until = excluded.backoff_until,
                   last_error = excluded.last_error""",
            (
                province_value,
                office_value,
                int(year),
                now,
                now + max(backoff_seconds, 0),
                error_message,
            ),
        )


def record_check(result: CheckResult) -> None:
    _record_check(result, profile_id=None)


def record_check_for_profile(profile_id: int, result: CheckResult) -> None:
    _record_check(result, profile_id=profile_id)
    if not result.is_ready:
        reset_ready_notified_for_profile(profile_id)


def _record_check(result: CheckResult, profile_id: int | None) -> None:
    ts = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO checks
               (profile_id, timestamp, is_ready, your_lot, current_lot, status_text, raw_header, snapshot_path, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                profile_id,
                ts,
                int(result.is_ready),
                result.your_lot,
                result.current_lot,
                result.status_text,
                result.raw_header,
                result.snapshot_path,
                result.error,
            ),
        )
        if not result.is_ready:
            conn.execute(
                "UPDATE flags SET value = '0' WHERE key = 'ready_notified'"
            )
    # append to JSON log
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": ts,
        "is_ready": result.is_ready,
        "your_lot": result.your_lot,
        "current_lot": result.current_lot,
        "status_text": result.status_text,
        "raw_header": result.raw_header,
        "error": result.error,
    }
    with LOG_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def get_last_check() -> CheckResult | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM checks ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return _check_result_from_row(row)


def get_last_check_for_profile(profile_id: int) -> CheckResult | None:
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM checks
               WHERE profile_id = ?
               ORDER BY id DESC LIMIT 1""",
            (profile_id,),
        ).fetchone()
    return _check_result_from_row(row) if row else None


def was_ready_notified() -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT value FROM flags WHERE key = 'ready_notified'"
        ).fetchone()
    return row and row["value"] == "1"


def mark_ready_notified() -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE flags SET value = '1' WHERE key = 'ready_notified'"
        )


def reset_ready_notified() -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE flags SET value = '0' WHERE key = 'ready_notified'"
        )


def was_ready_notified_for_profile(profile_id: int) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT ready_notified FROM search_profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
    return bool(row and row["ready_notified"])


def mark_ready_notified_for_profile(profile_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE search_profiles SET ready_notified = 1, updated_at = ? WHERE id = ?",
            (datetime.now().isoformat(), profile_id),
        )


def reset_ready_notified_for_profile(profile_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE search_profiles SET ready_notified = 0, updated_at = ? WHERE id = ?",
            (datetime.now().isoformat(), profile_id),
        )

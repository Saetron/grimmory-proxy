import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
import uuid
import aiosqlite

from app.config import settings
from app.services.filter_utils import KNOWN_AUTHOR_ROLES
from app.services.memory import release_memory

logger = logging.getLogger("grimmory_proxy.database")

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS libraries (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    root TEXT,
    organization_mode TEXT,
    raw_json TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS series (
    id TEXT PRIMARY KEY,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    sort_title TEXT,
    books_count INTEGER DEFAULT 0,
    created TEXT,
    last_modified TEXT,
    release_date TEXT,
    age_rating INTEGER,
    raw_json TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (library_id) REFERENCES libraries (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY,
    series_id TEXT NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    number REAL DEFAULT 1.0,
    book_type TEXT,
    file_path TEXT,
    file_size_kb INTEGER DEFAULT 0,
    page_count INTEGER DEFAULT 0,
    deleted INTEGER DEFAULT 0,
    released TEXT,
    koreader_hash TEXT,
    created TEXT,
    last_modified TEXT,
    release_date TEXT,
    age_rating INTEGER,
    upstream_raw_json TEXT,
    raw_json TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (series_id) REFERENCES series (id) ON DELETE CASCADE,
    FOREIGN KEY (library_id) REFERENCES libraries (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    token TEXT,
    is_admin INTEGER DEFAULT 0,
    assigned_libraries TEXT,
    last_connected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_sync_progress_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS proxy_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_proxy_sessions_user ON proxy_sessions(user_id);

CREATE TABLE IF NOT EXISTS read_progress (
    user_id INTEGER NOT NULL,
    book_id INTEGER NOT NULL,
    page INTEGER DEFAULT 1,
    completed INTEGER DEFAULT 0,
    read_date TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, book_id),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS client_settings (
    scope TEXT NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    allow_unauthorized INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (scope, user_id, name)
);

CREATE TABLE IF NOT EXISTS r2_progression (
    user_id INTEGER NOT NULL,
    book_id INTEGER NOT NULL,
    progression_json TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, book_id),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_pages (
    book_id INTEGER NOT NULL,
    page_number INTEGER NOT NULL,
    file_name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    width INTEGER DEFAULT 0,
    height INTEGER DEFAULT 0,
    size_bytes INTEGER DEFAULT 0,
    PRIMARY KEY (book_id, page_number),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS authors (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'writer',
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name, role)
);

CREATE TABLE IF NOT EXISTS tags (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name)
);

CREATE TABLE IF NOT EXISTS genres (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name)
);

CREATE TABLE IF NOT EXISTS moods (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name)
);

CREATE TABLE IF NOT EXISTS publishers (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name)
);

CREATE TABLE IF NOT EXISTS languages (
    library_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    count INTEGER DEFAULT 1,
    PRIMARY KEY (library_id, name)
);

CREATE TABLE IF NOT EXISTS book_authors (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'writer',
    PRIMARY KEY (book_id, name, role),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_tags (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (book_id, name),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_genres (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (book_id, name),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_moods (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (book_id, name),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_publishers (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (book_id, name),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS book_languages (
    book_id INTEGER NOT NULL,
    library_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (book_id, name),
    FOREIGN KEY (book_id) REFERENCES books (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS metadata_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0,
    source_field TEXT NOT NULL,
    match_type TEXT NOT NULL DEFAULT 'case_insensitive',
    match_pattern TEXT NOT NULL,
    action TEXT NOT NULL,
    target_field TEXT,
    target_value TEXT,
    age_rating INTEGER,
    content_rating TEXT,
    age_rating_mode TEXT NOT NULL DEFAULT 'max',
    library_id INTEGER,
    stop_on_match INTEGER NOT NULL DEFAULT 0,
    conditions_json TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS metadata_rule_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reason TEXT NOT NULL DEFAULT '',
    rule_count INTEGER NOT NULL DEFAULT 0,
    rules_json TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS page_calc_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    total_books INTEGER DEFAULT 0,
    processed_books INTEGER DEFAULT 0,
    updated_books INTEGER DEFAULT 0,
    removed_books INTEGER DEFAULT 0,
    error_count INTEGER DEFAULT 0,
    current_book TEXT,
    started_at TEXT,
    completed_at TEXT,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS page_calc_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    book_id INTEGER NOT NULL UNIQUE,
    book_title TEXT,
    series_name TEXT,
    library_id INTEGER,
    book_type TEXT,
    file_path TEXT,
    error_message TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_page_calc_errors_book_id ON page_calc_errors (book_id);
CREATE INDEX IF NOT EXISTS idx_page_calc_errors_created ON page_calc_errors (created_at DESC);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    key TEXT UNIQUE NOT NULL,
    comment TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_books_series_id ON books(series_id);
CREATE INDEX IF NOT EXISTS idx_books_library_id ON books(library_id);
CREATE INDEX IF NOT EXISTS idx_books_page_count ON books(page_count);
CREATE INDEX IF NOT EXISTS idx_books_created ON books(created);
CREATE INDEX IF NOT EXISTS idx_books_deleted ON books(deleted);
CREATE INDEX IF NOT EXISTS idx_read_progress_user ON read_progress(user_id);
CREATE INDEX IF NOT EXISTS idx_read_progress_book ON read_progress(book_id);
CREATE INDEX IF NOT EXISTS idx_read_progress_date ON read_progress(read_date);
CREATE INDEX IF NOT EXISTS idx_read_progress_user_comp ON read_progress(user_id, completed);
CREATE INDEX IF NOT EXISTS idx_r2_progression_user ON r2_progression(user_id);
CREATE INDEX IF NOT EXISTS idx_r2_progression_book ON r2_progression(book_id);
CREATE INDEX IF NOT EXISTS idx_api_keys_key ON api_keys(key);
CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);
CREATE INDEX IF NOT EXISTS idx_series_library_id ON series(library_id);
CREATE INDEX IF NOT EXISTS idx_series_name ON series(name);
CREATE INDEX IF NOT EXISTS idx_series_slug ON series(slug);
CREATE INDEX IF NOT EXISTS idx_series_sort_title ON series(sort_title);
CREATE INDEX IF NOT EXISTS idx_books_series_number ON books(series_id, number);
CREATE INDEX IF NOT EXISTS idx_books_deleted_series ON books(deleted, series_id, number);
CREATE INDEX IF NOT EXISTS idx_books_deleted_library ON books(deleted, library_id);
CREATE INDEX IF NOT EXISTS idx_books_released ON books(released);
CREATE INDEX IF NOT EXISTS idx_series_library_sort ON series(library_id, sort_title);
CREATE INDEX IF NOT EXISTS idx_series_created ON series(created);
CREATE INDEX IF NOT EXISTS idx_series_last_modified ON series(last_modified);
CREATE INDEX IF NOT EXISTS idx_read_progress_user_date ON read_progress(user_id, read_date DESC);
CREATE INDEX IF NOT EXISTS idx_authors_name ON authors(name);
CREATE INDEX IF NOT EXISTS idx_tags_name ON tags(name);
CREATE INDEX IF NOT EXISTS idx_genres_name ON genres(name);
CREATE INDEX IF NOT EXISTS idx_moods_name ON moods(name);
CREATE INDEX IF NOT EXISTS idx_publishers_name ON publishers(name);
CREATE INDEX IF NOT EXISTS idx_languages_name ON languages(name);
CREATE INDEX IF NOT EXISTS idx_book_authors_name ON book_authors(name);
CREATE INDEX IF NOT EXISTS idx_book_authors_lib_name ON book_authors(library_id, name);
CREATE INDEX IF NOT EXISTS idx_book_tags_name ON book_tags(name);
CREATE INDEX IF NOT EXISTS idx_book_tags_lib_name ON book_tags(library_id, name);
CREATE INDEX IF NOT EXISTS idx_book_genres_name ON book_genres(name);
CREATE INDEX IF NOT EXISTS idx_book_genres_lib_name ON book_genres(library_id, name);
CREATE INDEX IF NOT EXISTS idx_book_moods_name ON book_moods(name);
CREATE INDEX IF NOT EXISTS idx_book_moods_lib_name ON book_moods(library_id, name);
CREATE INDEX IF NOT EXISTS idx_book_publishers_name ON book_publishers(name);
CREATE INDEX IF NOT EXISTS idx_book_publishers_lib_name ON book_publishers(library_id, name);
CREATE INDEX IF NOT EXISTS idx_book_languages_name ON book_languages(name);
CREATE INDEX IF NOT EXISTS idx_book_languages_lib_name ON book_languages(library_id, name);
CREATE INDEX IF NOT EXISTS idx_metadata_rules_position ON metadata_rules(position ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);

CREATE TABLE IF NOT EXISTS metadata_mapping_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    library_id INTEGER NOT NULL DEFAULT 1,
    target_name TEXT NOT NULL,
    series_name TEXT,
    volume_number REAL,
    status TEXT NOT NULL DEFAULT 'pending_fetch',
    providers_json TEXT,
    candidates_json TEXT,
    selected_provider TEXT,
    selected_external_id TEXT,
    selected_url TEXT,
    confidence REAL DEFAULT 0.0,
    proposed_metadata_json TEXT,
    merge_mode TEXT NOT NULL DEFAULT 'fill_missing',
    selected_fields_json TEXT,
    error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(target_type, target_id)
);
CREATE INDEX IF NOT EXISTS idx_mapping_queue_status ON metadata_mapping_queue(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_mapping_queue_target ON metadata_mapping_queue(target_type, target_id);

CREATE TABLE IF NOT EXISTS missing_series_books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id TEXT NOT NULL,
    library_id INTEGER NOT NULL DEFAULT 1,
    series_name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'bookwalker',
    series_url TEXT NOT NULL,
    external_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'volume',
    title TEXT NOT NULL,
    number REAL,
    url TEXT NOT NULL,
    published_date TEXT,
    isbn TEXT,
    dismissed INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(series_id, provider, external_id)
);
CREATE INDEX IF NOT EXISTS idx_missing_series_books_active ON missing_series_books(dismissed, series_name, kind, number);
CREATE INDEX IF NOT EXISTS idx_missing_series_books_series ON missing_series_books(series_id, provider);

CREATE TABLE IF NOT EXISTS book_provider_mappings (
    book_id INTEGER NOT NULL,
    provider TEXT NOT NULL DEFAULT 'bookwalker',
    url TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (book_id, provider)
);

CREATE TABLE IF NOT EXISTS target_provider_links (
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    library_id INTEGER NOT NULL DEFAULT 1,
    external_id TEXT,
    url TEXT NOT NULL,
    proposed_metadata_json TEXT,
    confidence REAL DEFAULT 1.0,
    match_source TEXT DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (target_type, target_id, provider)
);
CREATE INDEX IF NOT EXISTS idx_target_provider_links_provider ON target_provider_links(provider, target_type);
CREATE INDEX IF NOT EXISTS idx_target_provider_links_target ON target_provider_links(target_type, target_id);
"""


_SERIES_PROGRESS_COLS = """
    s.*,
    (SELECT COUNT(*) FROM books b JOIN read_progress rp ON b.id = rp.book_id WHERE b.series_id = s.id AND b.deleted = 0 AND rp.user_id = ? AND rp.completed = 1) as books_read_count,
    (SELECT COUNT(*) FROM books b JOIN read_progress rp ON b.id = rp.book_id WHERE b.series_id = s.id AND b.deleted = 0 AND rp.user_id = ? AND rp.completed = 0 AND (rp.page > 0 OR rp.read_date IS NOT NULL)) as books_in_progress_count
"""


def _parse_author_filter(a: Any) -> Tuple[Optional[str], Optional[str]]:
    auth_name = None
    auth_role = None
    if isinstance(a, dict):
        auth_name = a.get("name")
        auth_role = a.get("role")
    elif isinstance(a, str):
        if "," in a:
            parts = [p.strip() for p in a.split(",")]
            if len(parts) == 2 and parts[1].lower() in KNOWN_AUTHOR_ROLES:
                auth_name = parts[0]
                auth_role = parts[1].lower()
            else:
                auth_name = a.strip()
        else:
            auth_name = a.strip()
    return auth_name, auth_role


def _build_book_author_clause(auth_name: str, auth_role: Optional[str]) -> Tuple[str, List[str]]:
    like_param = f"%{auth_name}%"
    if auth_role:
        sql = """(
            b.raw_json LIKE ? AND (
                EXISTS (
                    SELECT 1 FROM json_each(b.raw_json, '$.metadata.authors')
                    WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                      AND (type != 'object' OR json_extract(value, '$.role') IS NULL OR LOWER(json_extract(value, '$.role')) = LOWER(?))
                )
                OR EXISTS (
                    SELECT 1 FROM json_each(b.raw_json, '$.authors')
                    WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                      AND (type != 'object' OR json_extract(value, '$.role') IS NULL OR LOWER(json_extract(value, '$.role')) = LOWER(?))
                )
                OR (
                    LOWER(COALESCE(json_extract(b.raw_json, '$.metadata.author.name'), json_extract(b.raw_json, '$.metadata.author'), json_extract(b.raw_json, '$.author.name'), json_extract(b.raw_json, '$.author'))) = LOWER(?)
                    AND (
                        COALESCE(json_extract(b.raw_json, '$.metadata.author.role'), json_extract(b.raw_json, '$.author.role')) IS NULL
                        OR LOWER(COALESCE(json_extract(b.raw_json, '$.metadata.author.role'), json_extract(b.raw_json, '$.author.role'))) = LOWER(?)
                    )
                )
            )
        )"""
        return sql, [like_param, auth_name, auth_role, auth_name, auth_role, auth_name, auth_role]
    else:
        sql = """(
            b.raw_json LIKE ? AND (
                EXISTS (
                    SELECT 1 FROM json_each(b.raw_json, '$.metadata.authors')
                    WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                )
                OR EXISTS (
                    SELECT 1 FROM json_each(b.raw_json, '$.authors')
                    WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                )
                OR LOWER(COALESCE(json_extract(b.raw_json, '$.metadata.author.name'), json_extract(b.raw_json, '$.metadata.author'), json_extract(b.raw_json, '$.author.name'), json_extract(b.raw_json, '$.author'))) = LOWER(?)
            )
        )"""
        return sql, [like_param, auth_name, auth_name, auth_name]


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._pool: Optional[aiosqlite.Connection] = None
        self._write_lock: Optional[asyncio.Lock] = None
        self._pool_enabled: bool = False
        self._pool_max_size: int = 4
        self._pool_conns: List[aiosqlite.Connection] = []
        self._pool_loop = None
        self._pool_db_path: Optional[str] = None
        self._api_key_last_touch: Dict[str, float] = {}

    def enable_pool(self, max_size: int = 4) -> None:
        self._pool_enabled = True
        self._pool_max_size = max(1, int(max_size))

    async def close(self) -> None:
        self._pool_enabled = False
        conns = list(self._pool_conns)
        self._pool_conns.clear()
        for conn in conns:
            try:
                await conn.close()
            except Exception:
                pass

    def get_pool_stats(self) -> Dict[str, Any]:
        return {
            "enabled": self._pool_enabled,
            "idle": len(self._pool_conns),
            "max_size": self._pool_max_size,
        }

    async def _open_configured_connection(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path, timeout=60.0, cached_statements=32)
        await conn.execute("PRAGMA busy_timeout = 60000")
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.execute(f"PRAGMA cache_size = {settings.sqlite_cache_size}")
        await conn.execute(f"PRAGMA mmap_size = {settings.sqlite_mmap_size}")
        await conn.execute("PRAGMA temp_store = DEFAULT")
        return conn

    async def shrink_pool_memory(self, close_idle: bool = False) -> None:
        if not self._pool_enabled or not self._pool_conns:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._pool_loop != loop or self._pool_db_path != self.db_path:
            return
        # Pop idle connections out before awaiting so concurrent get_db() calls
        # cannot reuse the same aiosqlite connection simultaneously.
        conns = list(self._pool_conns)
        self._pool_conns.clear()
        for conn in conns:
            healthy = True
            try:
                if not getattr(conn, "_running", True):
                    healthy = False
                else:
                    await conn.execute("PRAGMA shrink_memory")
            except Exception:
                healthy = False
            finally:
                if (
                    not close_idle
                    and healthy
                    and self._pool_enabled
                    and self._pool_loop == loop
                    and self._pool_db_path == self.db_path
                    and len(self._pool_conns) < self._pool_max_size
                ):
                    self._pool_conns.append(conn)
                else:
                    try:
                        await conn.close()
                    except Exception:
                        pass

    @property
    def write_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._write_lock is None or getattr(self, "_lock_loop", None) != loop:
            self._write_lock = asyncio.Lock()
            self._lock_loop = loop
        return self._write_lock

    @asynccontextmanager
    async def get_db(self):
        if not self._pool_enabled:
            async with aiosqlite.connect(self.db_path, timeout=60.0, cached_statements=32) as db:
                await db.execute("PRAGMA busy_timeout = 60000")
                await db.execute("PRAGMA synchronous = NORMAL")
                await db.execute(f"PRAGMA cache_size = {settings.sqlite_cache_size}")
                await db.execute(f"PRAGMA mmap_size = {settings.sqlite_mmap_size}")
                await db.execute("PRAGMA temp_store = DEFAULT")
                yield db
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._pool_loop != loop or self._pool_db_path != self.db_path:
            stale = list(self._pool_conns)
            same_loop = self._pool_loop == loop
            self._pool_conns.clear()
            self._pool_loop = loop
            self._pool_db_path = self.db_path
            if same_loop:
                for stale_conn in stale:
                    try:
                        await stale_conn.close()
                    except Exception:
                        pass

        conn: Optional[aiosqlite.Connection] = None
        while self._pool_conns:
            cand = self._pool_conns.pop()
            if getattr(cand, "_running", True):
                conn = cand
                break
            try:
                await cand.close()
            except Exception:
                pass

        if conn is None:
            conn = await self._open_configured_connection()

        had_error = False
        try:
            yield conn
        except Exception:
            had_error = True
            raise
        finally:
            try:
                conn.row_factory = None
            except Exception:
                pass
            if had_error:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                try:
                    await conn.close()
                except Exception:
                    pass
            elif (
                self._pool_enabled
                and self._pool_loop == loop
                and self._pool_db_path == self.db_path
                and len(self._pool_conns) < self._pool_max_size
            ):
                self._pool_conns.append(conn)
            else:
                try:
                    await conn.close()
                except Exception:
                    pass

    @asynccontextmanager
    async def write_db(self):
        async with self.write_lock:
            async with self.get_db() as db:
                yield db

    async def _execute_write_with_retry(self, operation, op_name: str = "write") -> Any:
        for attempt in range(5):
            try:
                async with self.write_db() as db:
                    result = await operation(db)
                    await db.commit()
                    return result
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 4:
                    wait_time = 0.1 * (2 ** attempt)
                    logger.warning(
                        f"Database locked in {op_name}, retrying in {wait_time:.2f}s (attempt {attempt + 1}/5)..."
                    )
                    await asyncio.sleep(wait_time)
                else:
                    raise

    async def checkpoint(self, mode: str = "PASSIVE", close_idle_pool: bool = False) -> None:
        """
        Runs a WAL checkpoint to flush WAL frames to the database and reclaim memory/disk.
        Modes: 'PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'.
        """
        try:
            async with self.write_db() as db:
                await db.execute(f"PRAGMA wal_checkpoint({mode})")
                await db.execute("PRAGMA shrink_memory")
            await self.shrink_pool_memory(close_idle=close_idle_pool)
        except Exception as e:
            logger.debug(f"WAL checkpoint ({mode}) exception: {e}")

    async def connect(self) -> None:
        try:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            pass
        async with aiosqlite.connect(self.db_path, timeout=60.0) as db:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA busy_timeout = 60000")
            await db.execute("PRAGMA synchronous = NORMAL")
            await db.execute("PRAGMA foreign_keys = ON")
            await db.execute(f"PRAGMA cache_size = {settings.sqlite_cache_size}")
            await db.execute(f"PRAGMA mmap_size = {settings.sqlite_mmap_size}")
            await db.execute(f"PRAGMA wal_autocheckpoint = {settings.sqlite_wal_autocheckpoint}")
            await db.executescript(SCHEMA_SQL)
            # Automatic schema migration for existing databases
            try:
                await db.execute("ALTER TABLE books ADD COLUMN released TEXT")
            except Exception:
                pass
            try:
                await db.execute("CREATE INDEX IF NOT EXISTS idx_books_released ON books(released)")
            except Exception:
                pass
            try:
                await db.execute("ALTER TABLE authors ADD COLUMN role TEXT DEFAULT 'writer'")
            except Exception:
                pass
            # Migrate authors table to composite primary key (library_id, name, role)
            try:
                cur = await db.execute("PRAGMA table_info(authors)")
                cols = [r[1] for r in await cur.fetchall()]
                if cols and "library_id" not in cols:
                    await db.execute("""
                        CREATE TABLE IF NOT EXISTS authors_new (
                            library_id INTEGER NOT NULL DEFAULT 1,
                            name TEXT NOT NULL,
                            role TEXT NOT NULL DEFAULT 'writer',
                            count INTEGER DEFAULT 1,
                            PRIMARY KEY (library_id, name, role)
                        )
                    """)
                    await db.execute("""
                        INSERT OR IGNORE INTO authors_new (library_id, name, role, count)
                        SELECT 1, name, COALESCE(role, 'writer'), COALESCE(count, 1) FROM authors
                    """)
                    await db.execute("DROP TABLE authors")
                    await db.execute("ALTER TABLE authors_new RENAME TO authors")
            except Exception as e:
                logger.debug(f"Authors table schema migration: {e}")

            try:
                await db.execute("CREATE INDEX IF NOT EXISTS idx_authors_lib_name ON authors(library_id, name)")
            except Exception:
                pass

            try:
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS page_calc_errors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id INTEGER,
                        book_id INTEGER NOT NULL UNIQUE,
                        book_title TEXT,
                        series_name TEXT,
                        library_id INTEGER,
                        book_type TEXT,
                        file_path TEXT,
                        error_message TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                await db.execute("CREATE INDEX IF NOT EXISTS idx_page_calc_errors_book_id ON page_calc_errors (book_id)")
                await db.execute("CREATE INDEX IF NOT EXISTS idx_page_calc_errors_created ON page_calc_errors (created_at DESC)")
            except Exception as e:
                logger.debug(f"page_calc_errors table initialization: {e}")

            # Backfill authors per library from books if not already done
            try:
                chk_cur = await db.execute("SELECT value FROM sync_state WHERE key = 'authors_library_migrated_v2'")
                chk_row = await chk_cur.fetchone()
                if not chk_row:
                    await db.execute("""
                        INSERT OR IGNORE INTO authors (library_id, name, role, count)
                        SELECT DISTINCT
                            b.library_id,
                            CASE WHEN a.type = 'object' THEN json_extract(a.value, '$.name') ELSE a.value END as name,
                            CASE WHEN a.type = 'object' THEN COALESCE(json_extract(a.value, '$.role'), 'writer') ELSE 'writer' END as role,
                            1
                        FROM books b, json_each(b.raw_json, '$.metadata.authors') as a
                        WHERE b.deleted = 0 AND name IS NOT NULL AND TRIM(name) != ''
                        UNION
                        SELECT DISTINCT
                            b.library_id,
                            CASE WHEN a.type = 'object' THEN json_extract(a.value, '$.name') ELSE a.value END as name,
                            CASE WHEN a.type = 'object' THEN COALESCE(json_extract(a.value, '$.role'), 'writer') ELSE 'writer' END as role,
                            1
                        FROM books b, json_each(b.raw_json, '$.authors') as a
                        WHERE b.deleted = 0 AND name IS NOT NULL AND TRIM(name) != ''
                    """)
                    await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('authors_library_migrated_v2', 'true')")
            except Exception as e:
                logger.debug(f"Authors library backfill: {e}")
            try:
                await db.execute("ALTER TABLE page_calc_jobs ADD COLUMN removed_books INTEGER DEFAULT 0")
            except Exception:
                pass
            try:
                await db.execute("ALTER TABLE books ADD COLUMN koreader_hash TEXT")
            except Exception:
                pass
            try:
                await db.execute("CREATE INDEX IF NOT EXISTS idx_books_koreader_hash ON books(koreader_hash)")
            except Exception:
                pass
            try:
                await db.execute("ALTER TABLE series ADD COLUMN release_date TEXT")
            except Exception:
                pass
            try:
                await db.execute("CREATE INDEX IF NOT EXISTS idx_series_release_date ON series(release_date)")
            except Exception:
                pass
            for alter_sql in (
                "ALTER TABLE books ADD COLUMN release_date TEXT",
                "ALTER TABLE books ADD COLUMN age_rating INTEGER",
                "ALTER TABLE books ADD COLUMN upstream_raw_json TEXT",
                "ALTER TABLE series ADD COLUMN age_rating INTEGER",
                "ALTER TABLE metadata_rules ADD COLUMN content_rating TEXT",
                "ALTER TABLE metadata_rules ADD COLUMN conditions_json TEXT",
            ):
                try:
                    await db.execute(alter_sql)
                except Exception:
                    pass
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_books_age_rating ON books(age_rating)",
                "CREATE INDEX IF NOT EXISTS idx_series_age_rating ON series(age_rating)",
                "CREATE INDEX IF NOT EXISTS idx_books_deleted_series ON books(deleted, series_id, number)",
                "CREATE INDEX IF NOT EXISTS idx_books_deleted_library ON books(deleted, library_id)",
                "CREATE INDEX IF NOT EXISTS idx_books_released ON books(released)",
                "CREATE INDEX IF NOT EXISTS idx_series_library_sort ON series(library_id, sort_title)",
                "CREATE INDEX IF NOT EXISTS idx_series_created ON series(created)",
                "CREATE INDEX IF NOT EXISTS idx_series_last_modified ON series(last_modified)",
                "CREATE INDEX IF NOT EXISTS idx_read_progress_user_date ON read_progress(user_id, read_date DESC)",
                "CREATE INDEX IF NOT EXISTS idx_target_provider_links_provider ON target_provider_links(provider, target_type)",
                "CREATE INDEX IF NOT EXISTS idx_target_provider_links_target ON target_provider_links(target_type, target_id)",
            ):
                try:
                    await db.execute(idx_sql)
                except Exception:
                    pass
            # Backfill target_provider_links from existing applied metadata_mapping_queue rows
            try:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO target_provider_links (
                        target_type, target_id, provider, library_id, external_id,
                        url, proposed_metadata_json, confidence, match_source, created_at, updated_at
                    )
                    SELECT
                        target_type,
                        target_id,
                        LOWER(TRIM(selected_provider)),
                        COALESCE(library_id, 1),
                        selected_external_id,
                        TRIM(selected_url),
                        proposed_metadata_json,
                        COALESCE(confidence, 1.0),
                        'legacy_queue',
                        COALESCE(created_at, CURRENT_TIMESTAMP),
                        COALESCE(updated_at, CURRENT_TIMESTAMP)
                    FROM metadata_mapping_queue
                    WHERE status = 'applied'
                      AND selected_provider IS NOT NULL AND TRIM(selected_provider) != ''
                      AND selected_url IS NOT NULL AND TRIM(selected_url) != ''
                    """
                )
            except Exception:
                pass
            taxonomy_rebuilt = False
            try:
                chk_tax = await db.execute("SELECT 1 FROM sync_state WHERE key = 'taxonomy_tables_backfilled_v2'")
                if not await chk_tax.fetchone():
                    has_books_cur = await db.execute("SELECT 1 FROM books WHERE deleted = 0 LIMIT 1")
                    if await has_books_cur.fetchone():
                        try:
                            await db.execute(
                                "UPDATE books SET upstream_raw_json = raw_json WHERE upstream_raw_json IS NULL AND raw_json IS NOT NULL"
                            )
                        except Exception:
                            pass
                        await self._rebuild_taxonomy_tables_conn(db, from_books_raw=True)
                        taxonomy_rebuilt = True
                        # Refresh series genres/tags from active books so categories are no longer misclassified as tags
                        from app.services.mapper import extract_genres, extract_tags, parse_raw_json

                        s_cur = await db.execute(
                            """
                            SELECT s.id, s.raw_json, b.raw_json
                            FROM series s
                            JOIN books b ON b.series_id = s.id
                            WHERE b.deleted = 0 AND b.raw_json IS NOT NULL
                            ORDER BY b.number ASC, b.id ASC
                            """
                        )
                        s_rows = await s_cur.fetchall()
                        if s_rows:
                            series_map: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}
                            for sid, s_raw_str, b_raw_str in s_rows:
                                if sid not in series_map:
                                    series_map[sid] = (s_raw_str, [])
                                b_data = parse_raw_json(b_raw_str)
                                if b_data:
                                    series_map[sid][1].append(b_data)
                            s_updates = []
                            for sid, (s_raw_str, b_list) in series_map.items():
                                s_raw = parse_raw_json(s_raw_str)
                                g_list: List[str] = []
                                g_seen = set()
                                t_list: List[str] = []
                                t_seen = set()
                                for b_data in b_list:
                                    for g in extract_genres(b_data):
                                        if g.lower() not in g_seen:
                                            g_seen.add(g.lower())
                                            g_list.append(g)
                                    for t in extract_tags(b_data):
                                        if t.lower() not in t_seen:
                                            t_seen.add(t.lower())
                                            t_list.append(t)
                                if s_raw.get("genres") != g_list or s_raw.get("tags") != t_list:
                                    s_raw["genres"] = g_list
                                    s_raw["tags"] = t_list
                                    s_updates.append((json.dumps(s_raw), sid))
                            if s_updates:
                                await db.executemany("UPDATE series SET raw_json = ? WHERE id = ?", s_updates)
                    await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('taxonomy_tables_backfilled_v2', 'true')")
            except Exception as e:
                logger.debug(f"Taxonomy tables backfill: {e}")
            try:
                chk_pub = await db.execute("SELECT 1 FROM sync_state WHERE key = 'publishers_table_backfilled_v1'")
                if not await chk_pub.fetchone():
                    if not taxonomy_rebuilt:
                        has_books_cur = await db.execute("SELECT 1 FROM books WHERE deleted = 0 LIMIT 1")
                        if await has_books_cur.fetchone():
                            await self._rebuild_taxonomy_tables_conn(db, from_books_raw=True)
                            taxonomy_rebuilt = True
                    await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('publishers_table_backfilled_v1', 'true')")
            except Exception as e:
                logger.debug(f"Publishers taxonomy table backfill: {e}")
            try:
                chk_lang = await db.execute("SELECT 1 FROM sync_state WHERE key = 'languages_table_backfilled_v1'")
                if not await chk_lang.fetchone():
                    if not taxonomy_rebuilt:
                        has_books_cur = await db.execute("SELECT 1 FROM books WHERE deleted = 0 LIMIT 1")
                        if await has_books_cur.fetchone():
                            await self._rebuild_taxonomy_tables_conn(db, from_books_raw=True)
                            taxonomy_rebuilt = True
                    await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('languages_table_backfilled_v1', 'true')")
            except Exception as e:
                logger.debug(f"Languages taxonomy table backfill: {e}")
            try:
                chk_rel = await db.execute("SELECT 1 FROM sync_state WHERE key = 'series_release_date_backfilled_v1'")
                if not await chk_rel.fetchone():
                    await db.execute("""
                        UPDATE series
                        SET release_date = NULLIF(COALESCE(
                            json_extract(raw_json, '$.releaseDate'),
                            (SELECT MIN(NULLIF(COALESCE(b.released, json_extract(b.raw_json, '$.metadata.releaseDate'), json_extract(b.raw_json, '$.releaseDate')), ''))
                             FROM books b WHERE b.series_id = series.id AND b.deleted = 0)
                        ), '')
                    """)
                    await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('series_release_date_backfilled_v1', 'true')")
            except Exception as e:
                logger.debug(f"Series release_date backfill: {e}")
            # Backfill released column from raw_json if books were previously synced without released column
            try:
                await db.execute("""
                    UPDATE books SET released = (
                        COALESCE(
                            json_extract(raw_json, '$.metadata.released'),
                            json_extract(raw_json, '$.released'),
                            json_extract(raw_json, '$.metadata.releaseDate'),
                            json_extract(raw_json, '$.metadata.publishedDate')
                        )
                    )
                    WHERE (released IS NULL OR released = '') AND raw_json IS NOT NULL
                """)
            except Exception:
                pass

            # Backfill series raw_json with aggregated authors, genres, tags, publisher if missing
            try:
                chk_cur = await db.execute("SELECT value FROM sync_state WHERE key = 'series_metadata_backfilled_v1'")
                chk_row = await chk_cur.fetchone()
                if not chk_row:
                    needs_cur = await db.execute("""
                        SELECT 1 FROM series
                        WHERE raw_json IS NULL
                           OR raw_json NOT LIKE '%"authors"%'
                           OR raw_json NOT LIKE '%"genres"%'
                        LIMIT 1
                    """)
                    needs_row = await needs_cur.fetchone()
                    if not needs_row:
                        await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('series_metadata_backfilled_v1', 'true')")
                    else:
                        cursor = await db.execute("""
                            SELECT s.id, s.library_id, s.raw_json, b.raw_json
                            FROM series s
                            JOIN books b ON b.series_id = s.id
                            WHERE b.deleted = 0 AND b.raw_json IS NOT NULL
                              AND (s.raw_json IS NULL OR s.raw_json NOT LIKE '%"authors"%' OR s.raw_json NOT LIKE '%"genres"%')
                        """)
                        rows = await cursor.fetchall()
                        if rows:
                            from app.services.mapper import (
                                extract_authors_data,
                                extract_genres,
                                extract_publisher,
                                extract_summary,
                                extract_tags,
                                parse_raw_json,
                            )

                            series_books: Dict[str, Tuple[int, str, List[Dict[str, Any]]]] = {}
                            for sid, s_lib_id, s_raw_str, b_raw_str in rows:
                                if sid not in series_books:
                                    series_books[sid] = (s_lib_id or 1, s_raw_str, [])
                                b_data = parse_raw_json(b_raw_str)
                                if b_data:
                                    series_books[sid][2].append(b_data)

                            series_updates = []
                            backfill_authors = set()
                            for sid, (s_lib_id, s_raw_str, b_list) in series_books.items():
                                s_raw = parse_raw_json(s_raw_str)

                                needs_update = not s_raw.get("authors") or not s_raw.get("publisher") or not s_raw.get("genres") or not s_raw.get("tags")
                                if needs_update:
                                    authors_set = set()
                                    authors_list = list(s_raw.get("authors", []))
                                    for a in authors_list:
                                        if isinstance(a, dict) and "name" in a:
                                            authors_set.add((a["name"].lower(), a.get("role", "writer").lower()))
                                    genres_set = {g.lower() for g in s_raw.get("genres", [])}
                                    genres_list = list(s_raw.get("genres", []))
                                    tags_set = {t.lower() for t in s_raw.get("tags", [])}
                                    tags_list = list(s_raw.get("tags", []))
                                    pub = s_raw.get("publisher", "")
                                    summary = s_raw.get("summary", "")
                                    release_date = s_raw.get("releaseDate")

                                    for b_data in b_list:
                                        for a in extract_authors_data(b_data):
                                            backfill_authors.add((s_lib_id, a["name"], a["role"]))
                                            if (a["name"].lower(), a["role"].lower()) not in authors_set:
                                                authors_set.add((a["name"].lower(), a["role"].lower()))
                                                authors_list.append(a)
                                        for g in extract_genres(b_data):
                                            if g.lower() not in genres_set:
                                                genres_set.add(g.lower())
                                                genres_list.append(g)
                                        for t in extract_tags(b_data):
                                            if t.lower() not in tags_set:
                                                tags_set.add(t.lower())
                                                tags_list.append(t)
                                        if not pub:
                                            pub = extract_publisher(b_data)
                                        if not summary:
                                            summary = extract_summary(b_data)
                                        b_rel = b_data.get("released") or (b_data.get("metadata", {}).get("released") if isinstance(b_data.get("metadata"), dict) else None)
                                        if b_rel and (not release_date or str(b_rel) < str(release_date)):
                                            release_date = str(b_rel)

                                    s_raw["authors"] = authors_list
                                    s_raw["genres"] = genres_list
                                    s_raw["tags"] = tags_list
                                    if pub:
                                        s_raw["publisher"] = pub
                                    if summary:
                                        s_raw["summary"] = summary
                                    if release_date:
                                        s_raw["releaseDate"] = release_date

                                    series_updates.append((json.dumps(s_raw), sid))

                            if series_updates:
                                await db.executemany("UPDATE series SET raw_json = ? WHERE id = ?", series_updates)
                            if backfill_authors:
                                await db.executemany(
                                    "INSERT INTO authors (library_id, name, role, count) VALUES (?, ?, ?, 1) ON CONFLICT(library_id, name, role) DO UPDATE SET count = count + 1",
                                    list(backfill_authors),
                                )
                            await db.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('series_metadata_backfilled_v1', 'true')")
            except Exception as e:
                logger.debug(f"Series metadata backfill check: {e}")

            # Prune any invalid read progress records where non-admin users with restricted library access
            # have records for books belonging to libraries they are not assigned to
            try:
                await db.execute("""
                    DELETE FROM read_progress
                    WHERE rowid IN (
                        SELECT rp.rowid
                        FROM read_progress rp
                        JOIN users u ON rp.user_id = u.id
                        JOIN books b ON rp.book_id = b.id
                        WHERE u.is_admin = 0
                          AND u.assigned_libraries IS NOT NULL
                          AND u.assigned_libraries != ''
                          AND u.assigned_libraries != '[]'
                          AND b.library_id NOT IN (
                              SELECT value FROM json_each(u.assigned_libraries)
                          )
                    )
                """)
            except Exception as e:
                logger.debug(f"Unauthorized read progress cleanup migration: {e}")

            await db.commit()
            try:
                await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
        release_memory()
        logger.info(f"Database initialized at {self.db_path} (WAL mode enabled, busy_timeout=60s)")

    def get_connection(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, timeout=60.0)

    # ---------------- Library Operations ----------------

    async def upsert_libraries(self, libraries: List[Dict[str, Any]]) -> None:
        if not libraries:
            return
        rows = []
        for lib in libraries:
            paths = lib.get("paths", [])
            root = paths[0].get("path", "") if paths else ""
            rows.append((
                lib["id"],
                lib.get("name", f"Library {lib['id']}"),
                root,
                lib.get("organizationMode", "BOOK_PER_FILE"),
                json.dumps(lib),
            ))
        async with self.write_db() as db:
            await db.executemany(
                """
                INSERT INTO libraries (id, name, root, organization_mode, raw_json, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    root = excluded.root,
                    organization_mode = excluded.organization_mode,
                    raw_json = excluded.raw_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                rows,
            )
            await db.commit()

    async def get_libraries(self) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM libraries ORDER BY name ASC")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_library(self, library_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM libraries WHERE id = ?", (library_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    # ---------------- Series Operations ----------------

    async def upsert_series_batch(self, series_list: List[Dict[str, Any]]) -> None:
        if not series_list:
            return
        chunk_size = 1000
        for i in range(0, len(series_list), chunk_size):
            chunk = series_list[i : i + chunk_size]
            params = []
            for s in chunk:
                raw_val = s.get("raw_json", {})
                if isinstance(raw_val, str):
                    raw_str = raw_val
                    rel_date = s.get("release_date")
                    age_rating = s.get("age_rating")
                    if (rel_date is None and '"releaseDate"' in raw_str) or (age_rating is None and '"ageRating"' in raw_str):
                        try:
                            parsed_s = json.loads(raw_str)
                            if rel_date is None:
                                rel_date = parsed_s.get("releaseDate") or None
                            if age_rating is None:
                                age_rating = parsed_s.get("ageRating")
                        except Exception:
                            pass
                else:
                    raw_str = json.dumps(raw_val)
                    rel_date = s.get("release_date") or (raw_val.get("releaseDate") if isinstance(raw_val, dict) else None) or None
                    age_rating = s.get("age_rating")
                    if age_rating is None and isinstance(raw_val, dict):
                        age_rating = raw_val.get("ageRating")

                if age_rating is not None and not isinstance(age_rating, bool):
                    try:
                        age_rating = int(age_rating)
                        if age_rating < 0:
                            age_rating = None
                    except (ValueError, TypeError):
                        age_rating = None
                else:
                    age_rating = None

                params.append((
                    s["id"],
                    s["library_id"],
                    s["name"],
                    s["slug"],
                    s.get("sort_title", s["name"]),
                    s.get("books_count", 0),
                    s.get("created"),
                    s.get("last_modified"),
                    rel_date,
                    age_rating,
                    raw_str,
                ))

            async def _op(db, rows=params):
                await db.executemany(
                    """
                    INSERT INTO series (id, library_id, name, slug, sort_title, books_count, created, last_modified, release_date, age_rating, raw_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        slug = excluded.slug,
                        sort_title = excluded.sort_title,
                        books_count = excluded.books_count,
                        last_modified = excluded.last_modified,
                        release_date = COALESCE(excluded.release_date, series.release_date),
                        age_rating = excluded.age_rating,
                        raw_json = excluded.raw_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    rows,
                )

            await self._execute_write_with_retry(_op, "upsert_series_batch")
            await asyncio.sleep(0)

    def _build_series_where_clause(
        self,
        library_id: Optional[int] = None,
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        search: Optional[str] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        series_status: Optional[List[str]] = None,
        age_ratings: Optional[List[int]] = None,
    ) -> Optional[Tuple[str, List[Any]]]:
        conditions = []
        params: List[Any] = []

        target_libs = library_ids if library_ids is not None else ([library_id] if library_id is not None else None)
        if target_libs is not None:
            if len(target_libs) == 0:
                return None
            placeholders = ",".join("?" for _ in target_libs)
            conditions.append(f"library_id IN ({placeholders})")
            params.extend(target_libs)

        if series_ids:
            expanded_ids: List[str] = []
            seen_ids = set()
            for raw_sid in series_ids:
                sid = str(raw_sid).strip()
                if not sid:
                    continue
                for cand in ([sid, sid[7:]] if sid.startswith("series-") and len(sid) > 7 else [sid]):
                    if cand not in seen_ids:
                        seen_ids.add(cand)
                        expanded_ids.append(cand)
            if expanded_ids:
                sid_ph = ",".join("?" for _ in expanded_ids)
                conditions.append(f"(id IN ({sid_ph}) OR slug IN ({sid_ph}))")
                params.extend(expanded_ids)
                params.extend(expanded_ids)

        if search:
            conditions.append("name LIKE ?")
            params.append(f"%{search}%")

        if genres:
            genre_clauses = []
            for g in genres:
                genre_clauses.append("EXISTS (SELECT 1 FROM json_each(raw_json, '$.genres') WHERE LOWER(value) = LOWER(?))")
                params.append(g)
            if genre_clauses:
                conditions.append(f"({' OR '.join(genre_clauses)})")

        if tags:
            tag_clauses = []
            for t in tags:
                tag_clauses.append("EXISTS (SELECT 1 FROM json_each(raw_json, '$.tags') WHERE LOWER(value) = LOWER(?))")
                params.append(t)
            if tag_clauses:
                conditions.append(f"({' OR '.join(tag_clauses)})")

        if publishers:
            pub_clauses = []
            for p in publishers:
                pub_clauses.append("LOWER(json_extract(raw_json, '$.publisher')) = LOWER(?)")
                params.append(p)
            if pub_clauses:
                conditions.append(f"({' OR '.join(pub_clauses)})")

        if authors:
            auth_clauses = []
            for a in authors:
                auth_name, auth_role = _parse_author_filter(a)
                if not auth_name:
                    continue

                book_auth_sql, book_params = _build_book_author_clause(auth_name, auth_role)
                like_param = f"%{auth_name}%"

                if target_libs:
                    lib_ph = ",".join("?" for _ in target_libs)
                    book_subquery = f"SELECT b.series_id FROM books b WHERE b.deleted = 0 AND b.library_id IN ({lib_ph}) AND {book_auth_sql}"
                    subquery_params = list(target_libs) + book_params
                else:
                    book_subquery = f"SELECT b.series_id FROM books b WHERE b.deleted = 0 AND {book_auth_sql}"
                    subquery_params = book_params

                if auth_role:
                    series_auth_sql = f"""(
                        (raw_json LIKE ? AND EXISTS (
                            SELECT 1 FROM json_each(raw_json, '$.authors')
                            WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                              AND (type != 'object' OR json_extract(value, '$.role') IS NULL OR LOWER(json_extract(value, '$.role')) = LOWER(?))
                        ))
                        OR series.id IN ({book_subquery})
                    )"""
                    auth_clauses.append(series_auth_sql)
                    params.extend([like_param, auth_name, auth_role] + subquery_params)
                else:
                    series_auth_sql = f"""(
                        (raw_json LIKE ? AND EXISTS (
                            SELECT 1 FROM json_each(raw_json, '$.authors')
                            WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)
                        ))
                        OR series.id IN ({book_subquery})
                    )"""
                    auth_clauses.append(series_auth_sql)
                    params.extend([like_param, auth_name] + subquery_params)

            if auth_clauses:
                conditions.append(f"({' OR '.join(auth_clauses)})")

        if series_status:
            placeholders = ",".join("?" for _ in series_status)
            conditions.append(
                f"UPPER(COALESCE(json_extract(raw_json, '$.status'), 'ONGOING')) IN ({placeholders})"
            )
            params.extend([s.upper() for s in series_status])

        if age_ratings:
            placeholders = ",".join("?" for _ in age_ratings)
            conditions.append(
                f"COALESCE(age_rating, CAST(json_extract(raw_json, '$.ageRating') AS INTEGER)) IN ({placeholders})"
            )
            params.extend([int(r) for r in age_ratings])

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where_clause, params

    async def get_series_list(
        self,
        library_id: Optional[int] = None,
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        search: Optional[str] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        series_status: Optional[List[str]] = None,
        age_ratings: Optional[List[int]] = None,
        offset: int = 0,
        limit: int = 20,
        sort_by: str = "name",
        sort_dir: str = "asc",
        unpaged: bool = False,
        user_id: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        built = self._build_series_where_clause(
            library_id=library_id,
            library_ids=library_ids,
            series_ids=series_ids,
            search=search,
            genres=genres,
            tags=tags,
            publishers=publishers,
            authors=authors,
            series_status=series_status,
            age_ratings=age_ratings,
        )
        if built is None:
            return [], 0
        where_clause, params = built

        # Normalize sort column
        clean_sort = sort_by.lower().replace("metadata.", "").replace("sort", "").strip()
        order_direction = "DESC" if sort_dir.lower() == "desc" else "ASC"
        join_clause = ""
        join_params: List[Any] = []

        if clean_sort == "random":
            order_by_sql = "RANDOM()"
        elif clean_sort in ("releasedate", "booksreleasedate", "release", "booksrelease"):
            order_by_sql = f"series.release_date {order_direction} NULLS LAST, series.sort_title ASC"
        elif clean_sort in ("readdate", "readprogress.readdate", "readprogress") and user_id is not None:
            join_clause = (
                "LEFT JOIN ("
                "SELECT b.series_id, MAX(NULLIF(rp.read_date, '')) as max_read_date "
                "FROM read_progress rp "
                "JOIN books b ON b.id = rp.book_id "
                "WHERE rp.user_id = ? AND b.deleted = 0 "
                "GROUP BY b.series_id"
                ") srp ON srp.series_id = series.id"
            )
            join_params.append(user_id)
            order_by_sql = f"srp.max_read_date {order_direction} NULLS LAST, series.sort_title ASC"
        else:
            allowed_sorts = {
                "name": "sort_title",
                "title": "sort_title",
                "created": "created",
                "createddate": "created",
                "lastmodified": "last_modified",
                "lastmodifieddate": "last_modified",
                "books_count": "books_count",
                "bookscount": "books_count",
            }
            order_col = allowed_sorts.get(clean_sort, "sort_title")
            order_by_sql = f"series.{order_col} {order_direction}"

        limit_clause = "" if unpaged else "LIMIT ? OFFSET ?"
        limit_params = [] if unpaged else [limit, offset]

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if unpaged:
                total = 0
            else:
                count_cursor = await db.execute(f"SELECT COUNT(*) as total FROM series {where_clause}", params)
                count_row = await count_cursor.fetchone()
                total = count_row["total"] if count_row else 0

            if user_id is not None:
                query = f"""
                    SELECT {_SERIES_PROGRESS_COLS}
                    FROM (
                        SELECT series.* FROM series {join_clause} {where_clause}
                        ORDER BY {order_by_sql}
                        {limit_clause}
                    ) s
                """
                cursor = await db.execute(query, [user_id, user_id] + join_params + params + limit_params)
            else:
                query = f"""
                    SELECT series.* FROM series {join_clause} {where_clause}
                    ORDER BY {order_by_sql}
                    {limit_clause}
                """
                cursor = await db.execute(query, join_params + params + limit_params)

            rows = await cursor.fetchall()
            result = [dict(r) for r in rows]
            return result, (len(result) if unpaged else total)

    async def get_series_alphabetical_groups(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        series_status: Optional[List[str]] = None,
        age_ratings: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        built = self._build_series_where_clause(
            library_ids=library_ids,
            search=search,
            genres=genres,
            tags=tags,
            publishers=publishers,
            authors=authors,
            series_status=series_status,
            age_ratings=age_ratings,
        )
        if built is None:
            return []
        where_clause, params = built

        query = f"""
            SELECT UPPER(SUBSTR(name, 1, 1)) AS first_char, COUNT(*) AS cnt
            FROM series
            {where_clause}
            GROUP BY first_char
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()

        groups: Dict[str, int] = {}
        for ch, cnt in rows:
            first_char = ch if (ch and ch.isalpha()) else "#"
            groups[first_char] = groups.get(first_char, 0) + cnt
        return [{"group": k, "count": v} for k, v in sorted(groups.items())]

    async def get_series_by_id(self, series_id: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if user_id is not None:
                query = f"""
                    SELECT {_SERIES_PROGRESS_COLS}
                    FROM series s WHERE s.id = ?
                """
                cursor = await db.execute(query, (user_id, user_id, series_id))
            else:
                cursor = await db.execute("SELECT * FROM series WHERE id = ?", (series_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def cleanup_empty_series(self) -> None:
        async with self.write_db() as db:
            # Recalculate books_count on series for accuracy
            await db.execute("""
                UPDATE series SET books_count = (
                    SELECT COUNT(*) FROM books WHERE books.series_id = series.id AND books.deleted = 0
                )
            """)
            # Prune empty series
            await db.execute("""
                DELETE FROM series
                WHERE id NOT IN (SELECT DISTINCT series_id FROM books WHERE deleted = 0)
                   OR books_count = 0
            """)
            await db.commit()

    async def find_series_by_id_or_slug(self, identifier: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        # Strip fav-{uid}- prefix if present to locate canonical series
        if identifier.startswith("fav-"):
            parts = identifier.split("-", 2)
            if len(parts) >= 3 and parts[1].isdigit():
                identifier = parts[2]

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT id FROM series WHERE id = ?", (identifier,))
            row = await cursor.fetchone()
            if not row:
                cursor = await db.execute("SELECT id FROM series WHERE id LIKE ? ORDER BY id ASC LIMIT 1", (f"{identifier}-%",))
                row = await cursor.fetchone()
            if not row:
                cursor = await db.execute("SELECT id FROM series WHERE slug = ? OR slug LIKE ? ORDER BY id ASC LIMIT 1", (identifier, f"{identifier}-%"))
                row = await cursor.fetchone()
            if not row:
                cursor = await db.execute("SELECT id FROM series WHERE id LIKE ? ORDER BY id ASC LIMIT 1", (f"%-{identifier}",))
                row = await cursor.fetchone()
            if not row:
                cursor = await db.execute("SELECT id FROM series WHERE name = ? COLLATE NOCASE ORDER BY id ASC LIMIT 1", (identifier,))
                row = await cursor.fetchone()
            if not row and "-" in identifier and identifier.split("-")[0].isdigit():
                slug_part = identifier.split("-", 1)[1]
                cursor = await db.execute("SELECT id FROM series WHERE slug = ? OR slug LIKE ? OR id LIKE ? ORDER BY id ASC LIMIT 1", (slug_part, f"{slug_part}-%", f"%-{slug_part}"))
                row = await cursor.fetchone()
            if not row and identifier.startswith("series-"):
                slug_part = identifier[len("series-"):]
                cursor = await db.execute("SELECT id FROM series WHERE slug = ? OR slug LIKE ? OR id LIKE ? OR name = ? COLLATE NOCASE ORDER BY id ASC LIMIT 1", (slug_part, f"{slug_part}-%", f"%-{slug_part}%", slug_part))
                row = await cursor.fetchone()
            if row:
                actual_id = row["id"]
                return await self.get_series_by_id(actual_id, user_id=user_id)
            return None

    async def count_books_in_series(self, series_id: str, book_ids: Optional[List[int]] = None) -> int:
        conditions = ["b.deleted = 0", "(b.series_id = ? OR b.series_id LIKE ? OR b.series_id LIKE ?)"]
        params: List[Any] = [series_id, f"{series_id}-%", f"%-{series_id}"]
        if book_ids is not None:
            if not book_ids:
                return 0
            placeholders = ",".join("?" for _ in book_ids)
            conditions.append(f"b.id IN ({placeholders})")
            params.extend(book_ids)
        query = f"SELECT COUNT(*) FROM books b WHERE {' AND '.join(conditions)}"
        async with self.get_db() as db:
            cursor = await db.execute(query, params)
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def count_books_by_series_for_book_ids(self, book_ids: List[int]) -> Dict[str, int]:
        """Returns {series_id: count} for non-deleted books matching book_ids in batched queries."""
        counts: Dict[str, int] = {}
        if not book_ids:
            return counts
        unique_ids = list(dict.fromkeys(book_ids))
        async with self.get_db() as db:
            for i in range(0, len(unique_ids), 500):
                chunk = unique_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"SELECT series_id, COUNT(*) AS cnt FROM books WHERE deleted = 0 AND id IN ({placeholders}) GROUP BY series_id",
                    chunk,
                )
                for row in await cursor.fetchall():
                    if row[0]:
                        counts[row[0]] = counts.get(row[0], 0) + int(row[1])
        return counts

    async def get_series_for_books(
        self,
        book_ids: List[int],
        library_ids: Optional[List[int]] = None,
        user_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        if not book_ids:
            return []
        placeholders = ",".join("?" for _ in book_ids)
        conditions = [f"b.id IN ({placeholders})", "b.deleted = 0"]
        params: List[Any] = list(book_ids)
        if library_ids is not None:
            if not library_ids:
                return []
            lib_placeholders = ",".join("?" for _ in library_ids)
            conditions.append(f"b.library_id IN ({lib_placeholders})")
            params.extend(library_ids)

        query = f"""
            SELECT DISTINCT b.series_id
            FROM books b
            WHERE {' AND '.join(conditions)}
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            series_ids = [r[0] for r in rows if r[0]]

            if not series_ids:
                return []

            s_placeholders = ",".join("?" for _ in series_ids)
            if user_id is not None:
                s_query = f"""
                    SELECT {_SERIES_PROGRESS_COLS}
                    FROM series s WHERE s.id IN ({s_placeholders})
                """
                s_cursor = await db.execute(s_query, [user_id, user_id] + series_ids)
            else:
                s_cursor = await db.execute(f"SELECT * FROM series WHERE id IN ({s_placeholders})", series_ids)
            s_rows = await s_cursor.fetchall()
            direct_map = {r["id"]: dict(r) for r in s_rows}

        series_list = []
        seen_ids = set()
        for sid in series_ids:
            s_row = direct_map.get(sid)
            if not s_row:
                s_row = await self.find_series_by_id_or_slug(sid, user_id=user_id)
            if s_row and s_row["id"] not in seen_ids:
                seen_ids.add(s_row["id"])
                series_list.append(s_row)
        return series_list

    async def get_books_by_series(self, series_id: str) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            s_cursor = await db.execute(
                "SELECT id FROM series WHERE id = ? OR slug = ? OR id LIKE ? OR id LIKE ?",
                (series_id, series_id, f"{series_id}-%", f"%-{series_id}"),
            )
            s_rows = await s_cursor.fetchall()
            target_series_ids = {r["id"] for r in s_rows}
            target_series_ids.add(series_id)

            placeholders = ",".join("?" for _ in target_series_ids)
            query = f"""
                SELECT id, series_id, library_id, name, number, book_type, page_count, raw_json
                FROM books
                WHERE (series_id IN ({placeholders}) OR series_id LIKE ? OR series_id LIKE ?)
                  AND deleted = 0
                ORDER BY number ASC
            """
            params = list(target_series_ids) + [f"{series_id}-%", f"%-{series_id}"]
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ---------------- Books Operations ----------------

    async def upsert_books_batch(self, books: List[Dict[str, Any]]) -> None:
        if not books:
            return
        from app.services.mapper import (
            extract_age_rating,
            extract_authors_data,
            extract_genres,
            extract_language,
            extract_moods,
            extract_publisher,
            extract_tags,
            parse_raw_json,
        )

        chunk_size = 1000
        for i in range(0, len(books), chunk_size):
            chunk = books[i : i + chunk_size]
            book_rows = []
            book_ids = []
            author_records = set()
            book_author_rows = []
            book_tag_rows = []
            book_genre_rows = []
            book_mood_rows = []
            book_publisher_rows = []
            book_language_rows = []

            for b in chunk:
                b_raw = b.get("raw_json")
                raw_str = b_raw if isinstance(b_raw, str) else json.dumps(b_raw or {})
                b_up = b.get("upstream_raw_json")
                if b_up is not None:
                    up_str = b_up if isinstance(b_up, str) else json.dumps(b_up)
                else:
                    up_str = raw_str if b_raw is not None else None
                b_data = parse_raw_json(b_raw)
                b_age = b.get("age_rating")
                if b_age is None:
                    b_age = extract_age_rating(b_data)
                if b_age is not None and not isinstance(b_age, bool):
                    try:
                        b_age = int(b_age)
                        if b_age < 0:
                            b_age = None
                    except (ValueError, TypeError):
                        b_age = None
                else:
                    b_age = None

                bid = b["id"]
                lib_id = b.get("library_id", 1)
                is_deleted = bool(b.get("deleted", 0))
                book_ids.append(bid)
                book_rows.append((
                    bid,
                    b["series_id"],
                    lib_id,
                    b["name"],
                    b.get("number", 1.0),
                    b.get("book_type"),
                    b.get("file_path"),
                    b.get("file_size_kb", 0),
                    b.get("page_count", 0),
                    b.get("deleted", 0),
                    b.get("released"),
                    b.get("created"),
                    b.get("last_modified"),
                    b_age,
                    up_str,
                    raw_str,
                ))
                if not is_deleted:
                    seen_a = set()
                    for a in extract_authors_data(b_data):
                        if a.get("name"):
                            role = a.get("role", "writer") or "writer"
                            key = (a["name"].lower(), role.lower())
                            if key not in seen_a:
                                seen_a.add(key)
                                author_records.add((lib_id, a["name"], role))
                                book_author_rows.append((bid, lib_id, a["name"], role))
                    for t in extract_tags(b_data):
                        book_tag_rows.append((bid, lib_id, t))
                    for g in extract_genres(b_data):
                        book_genre_rows.append((bid, lib_id, g))
                    for m in extract_moods(b_data):
                        book_mood_rows.append((bid, lib_id, m))
                    if pub := extract_publisher(b_data):
                        book_publisher_rows.append((bid, lib_id, pub))
                    if lang := extract_language(b_data):
                        book_language_rows.append((bid, lib_id, lang))

            async def _op(
                db,
                b_rows=book_rows,
                b_ids=book_ids,
                a_rows=list(author_records),
                ba_rows=book_author_rows,
                bt_rows=book_tag_rows,
                bg_rows=book_genre_rows,
                bm_rows=book_mood_rows,
                bp_rows=book_publisher_rows,
                bl_rows=book_language_rows,
            ):
                await db.executemany(
                    """
                    INSERT INTO books (id, series_id, library_id, name, number, book_type, file_path, file_size_kb, page_count, deleted, released, created, last_modified, age_rating, upstream_raw_json, raw_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(id) DO UPDATE SET
                        series_id = excluded.series_id,
                        library_id = excluded.library_id,
                        name = excluded.name,
                        number = excluded.number,
                        book_type = excluded.book_type,
                        file_path = excluded.file_path,
                        file_size_kb = excluded.file_size_kb,
                        page_count = CASE WHEN excluded.page_count > 0 THEN excluded.page_count ELSE books.page_count END,
                        deleted = excluded.deleted,
                        released = excluded.released,
                        last_modified = excluded.last_modified,
                        age_rating = excluded.age_rating,
                        upstream_raw_json = COALESCE(excluded.upstream_raw_json, books.upstream_raw_json),
                        raw_json = excluded.raw_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    b_rows,
                )
                if b_ids:
                    ph = ",".join("?" for _ in b_ids)
                    for tbl in ("book_authors", "book_tags", "book_genres", "book_moods", "book_publishers", "book_languages"):
                        await db.execute(f"DELETE FROM {tbl} WHERE book_id IN ({ph})", b_ids)
                if ba_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_authors (book_id, library_id, name, role) VALUES (?, ?, ?, ?)",
                        ba_rows,
                    )
                if bt_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_tags (book_id, library_id, name) VALUES (?, ?, ?)",
                        bt_rows,
                    )
                if bg_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_genres (book_id, library_id, name) VALUES (?, ?, ?)",
                        bg_rows,
                    )
                if bm_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_moods (book_id, library_id, name) VALUES (?, ?, ?)",
                        bm_rows,
                    )
                if bp_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_publishers (book_id, library_id, name) VALUES (?, ?, ?)",
                        bp_rows,
                    )
                if bl_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_languages (book_id, library_id, name) VALUES (?, ?, ?)",
                        bl_rows,
                    )
                if a_rows:
                    try:
                        await db.executemany(
                            """
                            INSERT INTO authors (library_id, name, role, count) VALUES (?, ?, ?, 1)
                            ON CONFLICT(library_id, name, role) DO UPDATE SET count = count + 1
                            """,
                            a_rows,
                        )
                    except Exception as auth_err:
                        logger.debug(f"Authors table sync in upsert_books_batch: {auth_err}")

            await self._execute_write_with_retry(_op, "upsert_books_batch")
            await asyncio.sleep(0)

    async def update_book_page_count(self, book_id: int, page_count: int) -> None:
        async def _op(db):
            cursor = await db.execute("SELECT raw_json FROM books WHERE id = ?", (book_id,))
            row = await cursor.fetchone()
            if row and row[0]:
                try:
                    data = json.loads(row[0])
                    if "metadata" in data and isinstance(data["metadata"], dict):
                        data["metadata"]["pageCount"] = page_count
                    updated_json = json.dumps(data)
                    await db.execute(
                        "UPDATE books SET page_count = ?, raw_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (page_count, updated_json, book_id),
                    )
                except Exception:
                    await db.execute(
                        "UPDATE books SET page_count = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (page_count, book_id),
                    )
            else:
                await db.execute(
                    "UPDATE books SET page_count = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (page_count, book_id),
                )

        await self._execute_write_with_retry(_op, "update_book_page_count")

    async def get_book_by_id(
        self, book_id: int, include_deleted: bool = False, user_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        clause = "WHERE b.id = ?" if include_deleted else "WHERE b.id = ? AND b.deleted = 0"
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if user_id is not None:
                query = f"""
                    SELECT b.*, rp.page as user_page, rp.completed as user_completed, rp.read_date as user_read_date
                    FROM books b
                    LEFT JOIN read_progress rp ON rp.book_id = b.id AND rp.user_id = ?
                    {clause}
                """
                cursor = await db.execute(query, (user_id, book_id))
            else:
                cursor = await db.execute(f"SELECT b.* FROM books b {clause}", (book_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_adjacent_book(
        self, book_id: int, direction: str = "next", user_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Find the next or previous book in the same series.
        direction: 'next' or 'previous'
        """
        target = await self.get_book_by_id(book_id, include_deleted=True)
        if not target:
            return None

        series_id = target["series_id"]
        curr_num = target.get("number", 1.0)
        curr_id = target["id"]

        user_select = ""
        user_join = ""
        params: List[Any] = []

        if user_id is not None:
            user_select = ", rp.page as user_page, rp.completed as user_completed, rp.read_date as user_read_date"
            user_join = "LEFT JOIN read_progress rp ON rp.book_id = b.id AND rp.user_id = ?"
            params.append(user_id)

        params.extend([series_id, curr_num, curr_num, curr_id])

        if direction.lower() == "next":
            order_clause = "ORDER BY b.number ASC, b.id ASC"
            comp_clause = "(b.number > ? OR (b.number = ? AND b.id > ?))"
        else:
            order_clause = "ORDER BY b.number DESC, b.id DESC"
            comp_clause = "(b.number < ? OR (b.number = ? AND b.id < ?))"

        query = f"""
            SELECT b.*, s.name as series_name{user_select}
            FROM books b
            JOIN series s ON b.series_id = s.id
            {user_join}
            WHERE b.series_id = ? AND b.deleted = 0 AND {comp_clause}
            {order_clause}
            LIMIT 1
        """

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query, tuple(params))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def mark_book_deleted(self, book_id: int) -> None:
        async with self.write_db() as db:
            await db.execute("UPDATE books SET deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (book_id,))
            await db.execute("DELETE FROM book_pages WHERE book_id = ?", (book_id,))
            await db.commit()
        await self.cleanup_empty_series()

    async def mark_books_deleted(self, book_ids: List[int]) -> int:
        if not book_ids:
            return 0
        async with self.write_db() as db:
            chunk_size = 500
            for i in range(0, len(book_ids), chunk_size):
                chunk = book_ids[i:i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(f"UPDATE books SET deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id IN ({placeholders})", chunk)
                await db.execute(f"DELETE FROM book_pages WHERE book_id IN ({placeholders})", chunk)
            await db.commit()
        await self.cleanup_empty_series()
        return len(book_ids)

    async def get_active_book_ids(self) -> List[int]:
        async with self.get_db() as db:
            cursor = await db.execute("SELECT id FROM books WHERE deleted = 0")
            rows = await cursor.fetchall()
            return [r[0] for r in rows]

    async def get_active_thumbnail_targets(self) -> Tuple[Set[int], Set[str]]:
        async with self.get_db() as db:
            cursor = await db.execute("SELECT id, series_id FROM books WHERE deleted = 0")
            rows = await cursor.fetchall()
            book_ids: Set[int] = set()
            series_ids: Set[str] = set()
            for r in rows:
                book_ids.add(int(r[0]))
                if r[1]:
                    series_ids.add(str(r[1]))
            return book_ids, series_ids

    async def get_series_ids_for_books(self, book_ids: List[int]) -> Set[str]:
        if not book_ids:
            return set()
        series_ids: Set[str] = set()
        async with self.get_db() as db:
            chunk_size = 500
            for i in range(0, len(book_ids), chunk_size):
                chunk = book_ids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"SELECT DISTINCT series_id FROM books WHERE id IN ({placeholders})",
                    chunk,
                )
                rows = await cursor.fetchall()
                for r in rows:
                    if r[0]:
                        series_ids.add(str(r[0]))
        return series_ids

    # ---------------- Read Progress Operations ----------------

    async def upsert_read_progress(
        self,
        user_id: int,
        book_id: int,
        page: int,
        completed: bool,
        read_date: str,
    ) -> None:
        async def _op(db):
            await db.execute(
                """
                INSERT INTO read_progress (user_id, book_id, page, completed, read_date, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, book_id) DO UPDATE SET
                    page = excluded.page,
                    completed = excluded.completed,
                    read_date = excluded.read_date,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (user_id, book_id, page, 1 if completed else 0, read_date),
            )

        await self._execute_write_with_retry(_op, "upsert_read_progress")

    async def delete_read_progress(self, user_id: int, book_id: int) -> None:
        async with self.write_db() as db:
            await db.execute("DELETE FROM read_progress WHERE user_id = ? AND book_id = ?", (user_id, book_id))
            await db.commit()

    async def delete_read_progress_batch(self, user_id: int, book_ids: List[int]) -> None:
        if not book_ids:
            return
        async with self.write_db() as db:
            chunk_size = 500
            for i in range(0, len(book_ids), chunk_size):
                chunk = book_ids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"DELETE FROM read_progress WHERE user_id = ? AND book_id IN ({placeholders})",
                    [user_id] + chunk,
                )
            await db.commit()

    async def upsert_read_progress_batch(self, records: List[Dict[str, Any]]) -> None:
        if not records:
            return
        chunk_size = 1000
        for i in range(0, len(records), chunk_size):
            chunk = records[i : i + chunk_size]
            params = [
                (
                    r["user_id"],
                    r["book_id"],
                    r.get("page", 1),
                    1 if r.get("completed") else 0,
                    r["read_date"],
                )
                for r in chunk
            ]

            async def _op(db, rows=params):
                await db.executemany(
                    """
                    INSERT INTO read_progress (user_id, book_id, page, completed, read_date, updated_at)
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id, book_id) DO UPDATE SET
                        page = excluded.page,
                        completed = excluded.completed,
                        read_date = excluded.read_date,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    rows,
                )

            await self._execute_write_with_retry(_op, "upsert_read_progress_batch")
            await asyncio.sleep(0)

    async def get_book_read_progress(self, user_id: int, book_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM read_progress WHERE user_id = ? AND book_id = ?", (user_id, book_id))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_all_user_read_progress(self, user_id: int) -> Dict[int, Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM read_progress WHERE user_id = ?", (user_id,))
            rows = await cursor.fetchall()
            return {r["book_id"]: dict(r) for r in rows}

    async def get_book_ids_for_libraries(self, library_ids: List[int]) -> Set[int]:
        if not library_ids:
            return set()
        async with self.get_db() as db:
            placeholders = ",".join("?" * len(library_ids))
            cursor = await db.execute(
                f"SELECT id FROM books WHERE library_id IN ({placeholders}) AND deleted = 0",
                library_ids,
            )
            rows = await cursor.fetchall()
            return {r[0] for r in rows}

    async def cleanup_unauthorized_read_progress(self, user_id: Optional[int] = None) -> int:
        """
        Deletes any read_progress records for non-admin users where the book
        belongs to a library that the user does not have access to.
        """
        async with self.write_db() as db:
            user_clause = "AND u.id = ?" if user_id is not None else ""
            params = [user_id] if user_id is not None else []
            cursor = await db.execute(
                f"""
                DELETE FROM read_progress
                WHERE rowid IN (
                    SELECT rp.rowid
                    FROM read_progress rp
                    JOIN users u ON rp.user_id = u.id
                    JOIN books b ON rp.book_id = b.id
                    WHERE u.is_admin = 0
                      AND u.assigned_libraries IS NOT NULL
                      AND u.assigned_libraries != ''
                      AND u.assigned_libraries != '[]'
                      {user_clause}
                      AND b.library_id NOT IN (
                          SELECT value FROM json_each(u.assigned_libraries)
                      )
                )
                """,
                params,
            )
            deleted = cursor.rowcount
            await db.commit()
            return deleted

    # ---------------- User Operations ----------------

    async def upsert_user(
        self,
        user_id: int,
        username: str,
        token: Optional[str] = None,
        is_admin: bool = False,
        assigned_libraries: Optional[List[int]] = None,
    ) -> None:
        assigned_json = json.dumps(assigned_libraries or [])

        async def _op(db):
            await db.execute(
                """
                INSERT INTO users (id, username, token, is_admin, assigned_libraries, last_connected_at, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    username = excluded.username,
                    token = COALESCE(excluded.token, users.token),
                    is_admin = excluded.is_admin,
                    assigned_libraries = excluded.assigned_libraries,
                    last_connected_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    user_id,
                    username,
                    token,
                    1 if is_admin else 0,
                    assigned_json,
                ),
            )

        await self._execute_write_with_retry(_op, "upsert_user")

    async def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_user_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM users WHERE token = ?", (token,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def upsert_proxy_session(self, token_hash: str, user_id: int, expires_at: str) -> None:
        async with self.write_db() as db:
            await db.execute(
                """
                INSERT INTO proxy_sessions (token_hash, user_id, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(token_hash) DO UPDATE SET
                    user_id = excluded.user_id,
                    expires_at = excluded.expires_at
                """,
                (token_hash, int(user_id), expires_at),
            )
            await db.commit()

    async def get_proxy_session_user_id(self, token_hash: str) -> Optional[int]:
        if not token_hash:
            return None
        async with self.get_db() as db:
            cursor = await db.execute(
                "SELECT user_id, expires_at FROM proxy_sessions WHERE token_hash = ?",
                (token_hash,),
            )
            row = await cursor.fetchone()
        if not row:
            return None
        user_id, expires_at = int(row[0]), str(row[1] or "")
        now_iso = datetime.now(timezone.utc).isoformat()
        if not expires_at or expires_at <= now_iso:
            await self.delete_proxy_session(token_hash)
            return None
        return user_id

    async def delete_proxy_session(self, token_hash: str) -> None:
        if not token_hash:
            return
        async with self.write_db() as db:
            await db.execute("DELETE FROM proxy_sessions WHERE token_hash = ?", (token_hash,))
            await db.commit()

    async def delete_proxy_sessions_for_user(self, user_id: int) -> None:
        async with self.write_db() as db:
            await db.execute("DELETE FROM proxy_sessions WHERE user_id = ?", (int(user_id),))
            await db.commit()

    async def prune_expired_proxy_sessions(self) -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self.write_db() as db:
            cursor = await db.execute(
                "DELETE FROM proxy_sessions WHERE expires_at <= ?",
                (now_iso,),
            )
            await db.commit()
            return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

    async def get_all_users(self) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM users ORDER BY last_connected_at DESC")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_users_with_tokens(self) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM users WHERE token IS NOT NULL AND token != '' ORDER BY last_connected_at DESC"
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def update_user_progress_sync_time(self, user_id: int) -> None:
        async with self.write_db() as db:
            await db.execute(
                "UPDATE users SET last_sync_progress_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (user_id,),
            )
            await db.commit()

    async def touch_user_last_connected(self, user_id: int) -> None:
        async with self.write_db() as db:
            await db.execute(
                "UPDATE users SET last_connected_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (user_id,),
            )
            await db.commit()

    async def purge_user(self, user_id: int) -> Dict[str, int]:
        """
        Permanently purge a user and all their cached progress, settings, and tokens from SQLite.
        Returns a dictionary of deleted row counts.
        """
        async with self.write_db() as db:
            cursor = await db.execute("DELETE FROM read_progress WHERE user_id = ?", (user_id,))
            progress_deleted = cursor.rowcount

            cursor = await db.execute("DELETE FROM r2_progression WHERE user_id = ?", (user_id,))
            r2_deleted = cursor.rowcount

            cursor = await db.execute("DELETE FROM client_settings WHERE user_id = ?", (user_id,))
            settings_deleted = cursor.rowcount

            cursor = await db.execute("DELETE FROM api_keys WHERE user_id = ?", (user_id,))
            keys_deleted = cursor.rowcount

            cursor = await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
            user_deleted = cursor.rowcount

            await db.commit()

            return {
                "user_deleted": user_deleted,
                "progress_deleted": progress_deleted,
                "r2_deleted": r2_deleted,
                "settings_deleted": settings_deleted,
                "keys_deleted": keys_deleted,
            }

    async def purge_user_read_progress(self, user_id: int) -> Dict[str, int]:
        """
        Purges cached read progress and R2 progression for a user,
        keeping their user record, credentials, and settings intact.
        """
        async with self.write_db() as db:
            c1 = await db.execute("DELETE FROM read_progress WHERE user_id = ?", (user_id,))
            p_deleted = c1.rowcount
            c2 = await db.execute("DELETE FROM r2_progression WHERE user_id = ?", (user_id,))
            r_deleted = c2.rowcount
            await db.commit()
            return {"progress_deleted": p_deleted, "r2_deleted": r_deleted}

    async def purge_all_read_progress(self) -> Dict[str, int]:
        """
        Purges all read progress and R2 progression records from SQLite for all users.
        """
        async with self.write_db() as db:
            c1 = await db.execute("DELETE FROM read_progress")
            p_deleted = c1.rowcount
            c2 = await db.execute("DELETE FROM r2_progression")
            r_deleted = c2.rowcount
            await db.commit()
            return {"progress_deleted": p_deleted, "r2_deleted": r_deleted}

    async def get_total_read_progress_count(self) -> int:
        """
        Returns the real count of distinct read progress records currently in SQLite.
        """
        async with self.get_db() as db:
            cursor = await db.execute("SELECT COUNT(*) FROM read_progress")
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def find_book_for_koreader(self, document_id_or_hash: str) -> Optional[Dict[str, Any]]:
        """
        Locates a book by KOReader hash, book ID, or primary file hash.
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if document_id_or_hash.isdigit():
                cur = await db.execute("SELECT * FROM books WHERE id = ? AND deleted = 0", (int(document_id_or_hash),))
                row = await cur.fetchone()
                if row:
                    return dict(row)

            try:
                cur = await db.execute("SELECT * FROM books WHERE koreader_hash = ? AND deleted = 0", (document_id_or_hash,))
                row = await cur.fetchone()
                if row:
                    return dict(row)
            except Exception:
                pass

            cur = await db.execute(
                """
                SELECT * FROM books
                WHERE deleted = 0
                  AND (
                    json_extract(raw_json, '$.hash') = ?
                    OR json_extract(raw_json, '$.primaryFile.hash') = ?
                    OR json_extract(raw_json, '$.primaryFile.md5') = ?
                  )
                LIMIT 1
                """,
                (document_id_or_hash, document_id_or_hash, document_id_or_hash),
            )
            row = await cur.fetchone()
            if row:
                return dict(row)

            return None

    async def get_users_detailed(self) -> List[Dict[str, Any]]:
        """
        Retrieves all users enriched with library access names, progress record counts,
        completion counts, and online status.
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row

            lib_cursor = await db.execute("SELECT id, name FROM libraries")
            lib_rows = await lib_cursor.fetchall()
            lib_map = {r["id"]: r["name"] for r in lib_rows}

            cursor = await db.execute(
                """
                SELECT 
                    u.id,
                    u.username,
                    u.is_admin,
                    u.assigned_libraries,
                    u.last_connected_at,
                    u.last_sync_progress_at,
                    u.updated_at,
                    (CASE WHEN u.token IS NOT NULL AND u.token != '' THEN 1 ELSE 0 END) as has_token,
                    (SELECT COUNT(*) FROM read_progress rp WHERE rp.user_id = u.id) as progress_count,
                    (SELECT COUNT(*) FROM read_progress rp WHERE rp.user_id = u.id AND rp.completed = 1) as completed_count
                FROM users u
                ORDER BY u.last_connected_at DESC
                """
            )
            rows = await cursor.fetchall()
            result = []
            now_utc = datetime.now(timezone.utc)

            for r in rows:
                d = dict(r)
                assigned = []
                try:
                    assigned = json.loads(d.get("assigned_libraries") or "[]")
                except Exception:
                    assigned = []
                d["assigned_libraries"] = assigned

                # Resolve human-readable library permissions
                if d["is_admin"] or not assigned:
                    d["libraries_display"] = "All Libraries"
                else:
                    names = [lib_map[lid] for lid in assigned if lid in lib_map]
                    d["libraries_display"] = ", ".join(names) if names else f"{len(assigned)} Libraries"

                # Check if connected recently (within last 15 minutes)
                is_online = False
                last_conn = d.get("last_connected_at")
                if last_conn:
                    try:
                        clean_ts = str(last_conn).replace("Z", "+00:00")
                        dt = datetime.fromisoformat(clean_ts)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        diff_sec = (now_utc - dt).total_seconds()
                        if 0 <= diff_sec <= 900:
                            is_online = True
                    except Exception:
                        pass
                d["is_online"] = is_online
                result.append(d)
            return result

    # ---------------- Client Settings Operations ----------------

    async def get_client_settings(
        self, scope: str, user_id: int = 0, allow_unauthorized_only: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        clause = "WHERE scope = ? AND user_id = ?"
        params: List[Any] = [scope, user_id]
        if allow_unauthorized_only:
            clause += " AND allow_unauthorized = 1"
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(f"SELECT * FROM client_settings {clause}", params)
            rows = await cursor.fetchall()
            return {
                r["name"]: {
                    "value": r["value"],
                    "allowUnauthorized": bool(r["allow_unauthorized"]),
                }
                for r in rows
            }

    async def save_client_settings(
        self, scope: str, user_id: int, settings: Dict[str, Dict[str, Any]]
    ) -> None:
        if not settings:
            return
        async with self.write_db() as db:
            await db.executemany(
                """
                INSERT INTO client_settings (scope, user_id, name, value, allow_unauthorized, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(scope, user_id, name) DO UPDATE SET
                    value = excluded.value,
                    allow_unauthorized = excluded.allow_unauthorized,
                    updated_at = CURRENT_TIMESTAMP
                """,
                [
                    (
                        scope,
                        user_id,
                        name,
                        data.get("value", ""),
                        1 if data.get("allowUnauthorized") else 0,
                    )
                    for name, data in settings.items()
                ],
            )
            await db.commit()

    async def delete_client_settings(
        self, scope: str, user_id: int, names: List[str]
    ) -> None:
        if not names:
            return
        async with self.write_db() as db:
            placeholders = ",".join("?" for _ in names)
            await db.execute(
                f"DELETE FROM client_settings WHERE scope = ? AND user_id = ? AND name IN ({placeholders})",
                [scope, user_id] + names,
            )
            await db.commit()

    # ---------------- R2 Progression Operations ----------------

    async def get_r2_progression(
        self, user_id: int, book_id: int
    ) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT progression_json FROM r2_progression WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            )
            row = await cursor.fetchone()
            if row and row["progression_json"]:
                try:
                    return json.loads(row["progression_json"])
                except Exception:
                    return None
            return None

    async def upsert_r2_progression(
        self, user_id: int, book_id: int, progression_json: str
    ) -> None:
        async def _op(db):
            await db.execute(
                """
                INSERT INTO r2_progression (user_id, book_id, progression_json, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, book_id) DO UPDATE SET
                    progression_json = excluded.progression_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (user_id, book_id, progression_json),
            )

        await self._execute_write_with_retry(_op, "upsert_r2_progression")

    async def delete_r2_progression(self, user_id: int, book_id: int) -> None:
        async with self.write_db() as db:
            await db.execute(
                "DELETE FROM r2_progression WHERE user_id = ? AND book_id = ?",
                (user_id, book_id),
            )
            await db.commit()

    async def delete_r2_progression_batch(self, user_id: int, book_ids: List[int]) -> None:
        if not book_ids:
            return
        async with self.write_db() as db:
            chunk_size = 500
            for i in range(0, len(book_ids), chunk_size):
                chunk = book_ids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"DELETE FROM r2_progression WHERE user_id = ? AND book_id IN ({placeholders})",
                    [user_id] + chunk,
                )
            await db.commit()

    # ---------------- API Key Operations ----------------

    async def create_api_key(
        self, user_id: int, comment: Optional[str] = None
    ) -> Dict[str, Any]:
        key_id = str(uuid.uuid4())
        key_val = secrets.token_urlsafe(32)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        async with self.write_db() as db:
            await db.execute(
                """
                INSERT INTO api_keys (id, user_id, key, comment, created_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (key_id, user_id, key_val, comment),
            )
            await db.commit()
        return {
            "id": key_id,
            "key": key_val,
            "comment": comment,
            "created": now_str,
            "lastUsed": None,
        }

    async def get_api_keys(self, user_id: int) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM api_keys WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            )
            rows = await cursor.fetchall()
            return [
                {
                    "id": r["id"],
                    "key": r["key"],
                    "comment": r["comment"],
                    "created": r["created_at"],
                    "lastUsed": r["last_used_at"],
                }
                for r in rows
            ]

    async def _touch_api_key_last_used(self, key_id: str) -> None:
        try:
            async with self.write_db() as db:
                await db.execute(
                    "UPDATE api_keys SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (key_id,),
                )
                await db.commit()
        except Exception as exc:
            logger.debug(f"Could not update api_keys.last_used_at: {exc}")

    async def get_user_id_by_api_key(self, key: str) -> Optional[int]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT id, user_id FROM api_keys WHERE key = ?",
                (key,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            key_id = str(row["id"])
            user_id = row["user_id"]

        now = time.monotonic()
        last_touch = self._api_key_last_touch.get(key_id, 0.0)
        if last_touch <= 0.0 or (now - last_touch) >= 60.0:
            if len(self._api_key_last_touch) >= 1000:
                cutoff = now - 60.0
                for kid, ts in list(self._api_key_last_touch.items()):
                    if ts <= cutoff:
                        self._api_key_last_touch.pop(kid, None)
                if len(self._api_key_last_touch) >= 1000:
                    self._api_key_last_touch.pop(next(iter(self._api_key_last_touch)), None)
            self._api_key_last_touch[key_id] = now
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._touch_api_key_last_used(key_id))
            except RuntimeError:
                pass
        return user_id

    async def delete_api_key(self, user_id: int, key_id: str) -> bool:
        async with self.write_db() as db:
            cursor = await db.execute(
                "DELETE FROM api_keys WHERE user_id = ? AND id = ?",
                (user_id, key_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_books_list(
        self,
        library_id: Optional[int] = None,
        library_ids: Optional[List[int]] = None,
        series_id: Optional[str] = None,
        series_ids: Optional[List[str]] = None,
        book_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
        read_status: Optional[List[str]] = None,
        genres: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        publishers: Optional[List[str]] = None,
        authors: Optional[List[Any]] = None,
        user_id: Optional[int] = None,
        offset: int = 0,
        limit: int = 20,
        sort_by: str = "number",
        sort_dir: str = "asc",
        unpaged: bool = False,
        sort: Optional[Union[str, List[str]]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        conditions = ["b.deleted = 0"]
        params: List[Any] = []

        if book_ids is not None:
            if len(book_ids) == 0:
                return [], 0
            placeholders = ",".join("?" for _ in book_ids)
            conditions.append(f"b.id IN ({placeholders})")
            params.extend(book_ids)

        target_libs = library_ids if library_ids is not None else ([library_id] if library_id is not None else None)
        if target_libs is not None:
            if len(target_libs) == 0:
                return [], 0
            placeholders = ",".join("?" for _ in target_libs)
            conditions.append(f"b.library_id IN ({placeholders})")
            params.extend(target_libs)

        target_series = series_ids if series_ids is not None else ([series_id] if series_id is not None else None)
        if target_series is not None:
            if len(target_series) == 0:
                return [], 0
            series_clauses = []
            for s_id in target_series:
                series_clauses.append("(b.series_id = ? OR b.series_id LIKE ? OR b.series_id LIKE ?)")
                params.extend([s_id, f"{s_id}-%", f"%-{s_id}"])
            conditions.append(f"({' OR '.join(series_clauses)})")

        if search:
            like_val = f"%{search}%"
            if search.strip().isdigit():
                conditions.append("(b.name LIKE ? OR s.name LIKE ? OR b.id = ?)")
                params.extend([like_val, like_val, int(search.strip())])
            else:
                conditions.append("(b.name LIKE ? OR s.name LIKE ?)")
                params.extend([like_val, like_val])

        if tags:
            tag_clauses = []
            for t in tags:
                like_t = f"%{t}%"
                tag_clauses.append(
                    "(b.raw_json LIKE ? AND ("
                    "EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.metadata.tags') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)) "
                    "OR EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.tags') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?))"
                    "))"
                )
                params.extend([like_t, t, t])
            if tag_clauses:
                conditions.append(f"({' OR '.join(tag_clauses)})")

        if authors:
            auth_clauses = []
            for a in authors:
                auth_name, auth_role = _parse_author_filter(a)
                if not auth_name:
                    continue
                book_auth_sql, book_params = _build_book_author_clause(auth_name, auth_role)
                auth_clauses.append(book_auth_sql)
                params.extend(book_params)

            if auth_clauses:
                conditions.append(f"({' OR '.join(auth_clauses)})")

        if genres:
            genre_clauses = []
            for g in genres:
                like_g = f"%{g}%"
                genre_clauses.append(
                    "(b.raw_json LIKE ? AND ("
                    "EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.metadata.genres') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)) "
                    "OR EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.genres') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)) "
                    "OR EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.metadata.categories') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?)) "
                    "OR EXISTS (SELECT 1 FROM json_each(b.raw_json, '$.categories') WHERE LOWER(CASE WHEN type = 'object' THEN json_extract(value, '$.name') ELSE value END) = LOWER(?))"
                    "))"
                )
                params.extend([like_g, g, g, g, g])
            if genre_clauses:
                conditions.append(f"({' OR '.join(genre_clauses)})")

        if publishers:
            pub_clauses = []
            for p in publishers:
                like_p = f"%{p}%"
                pub_clauses.append(
                    "(b.raw_json LIKE ? AND LOWER(COALESCE(json_extract(b.raw_json, '$.metadata.publisher.name'), json_extract(b.raw_json, '$.metadata.publisher'), json_extract(b.raw_json, '$.publisher.name'), json_extract(b.raw_json, '$.publisher'))) = LOWER(?))"
                )
                params.extend([like_p, p])
            if pub_clauses:
                conditions.append(f"({' OR '.join(pub_clauses)})")

        # Read status expressions
        if user_id is not None:
            eff_read_date = "rp.read_date"
            is_completed = "(rp.completed = 1)"
            is_in_prog = "(rp.completed = 0 AND (rp.page > 0 OR rp.read_date IS NOT NULL))"
            join_rp_clause = "LEFT JOIN read_progress rp ON (b.id = rp.book_id AND rp.user_id = ?)"
            rp_join_params = [user_id]
        else:
            eff_read_date = "COALESCE(rp.read_date, json_extract(b.raw_json, '$.dateFinished'), json_extract(b.raw_json, '$.cbxProgress.lastRead'), json_extract(b.raw_json, '$.epubProgress.lastRead'), json_extract(b.raw_json, '$.pdfProgress.lastRead'))"
            is_completed = "(rp.completed = 1 OR (rp.book_id IS NULL AND json_extract(b.raw_json, '$.readStatus') = 'READ'))"
            is_in_prog = "((rp.book_id IS NOT NULL AND rp.completed = 0 AND (rp.page > 0 OR rp.read_date IS NOT NULL)) OR (rp.book_id IS NULL AND (json_extract(b.raw_json, '$.readStatus') IN ('READING', 'IN_PROGRESS') OR (json_extract(b.raw_json, '$.cbxProgress.percentage') > 0 AND json_extract(b.raw_json, '$.cbxProgress.percentage') < 99) OR (json_extract(b.raw_json, '$.epubProgress.percentage') > 0 AND json_extract(b.raw_json, '$.epubProgress.percentage') < 99) OR (json_extract(b.raw_json, '$.pdfProgress.percentage') > 0 AND json_extract(b.raw_json, '$.pdfProgress.percentage') < 99))))"
            join_rp_clause = "LEFT JOIN read_progress rp ON (1 = 0)"
            rp_join_params = []
        is_unread = f"(NOT {is_completed} AND NOT {is_in_prog})"

        if read_status:
            statuses = {str(s).upper() for s in read_status}
            status_clauses = []
            if "IN_PROGRESS" in statuses:
                status_clauses.append(is_in_prog)
            if "READ" in statuses:
                status_clauses.append(is_completed)
            if "UNREAD" in statuses:
                status_clauses.append(is_unread)
            if status_clauses:
                conditions.append(f"({' OR '.join(status_clauses)})")

        eff_release_date = "COALESCE(b.released, json_extract(b.raw_json, '$.metadata.released'), json_extract(b.raw_json, '$.released'), json_extract(b.raw_json, '$.metadata.releaseDate'), json_extract(b.raw_json, '$.releaseDate'), json_extract(b.raw_json, '$.metadata.publishedDate'))"

        # Build multi-column sort expressions
        sort_specs: List[str] = []
        if sort:
            if isinstance(sort, list):
                sort_specs.extend([str(s) for s in sort if s])
            elif isinstance(sort, str):
                sort_specs.append(sort)
        elif sort_by:
            sort_specs.append(f"{sort_by},{sort_dir}")

        allowed_sorts = {
            "number": "b.number",
            "numbersort": "b.number",
            "name": "b.name",
            "title": "b.name",
            "titlesort": "b.name",
            "series": "COALESCE(s.sort_title, s.name, b.series_id)",
            "seriestitle": "COALESCE(s.sort_title, s.name, b.series_id)",
            "seriessort": "COALESCE(s.sort_title, s.name, b.series_id)",
            "series.name": "COALESCE(s.sort_title, s.name, b.series_id)",
            "series.title": "COALESCE(s.sort_title, s.name, b.series_id)",
            "created": "b.created",
            "createddate": "b.created",
            "lastmodified": "b.last_modified",
            "lastmodifieddate": "b.last_modified",
            "filelastmodified": "b.last_modified",
            "release": eff_release_date,
            "releasedate": eff_release_date,
            "readdate": eff_read_date,
            "readprogress.readdate": eff_read_date,
            "readprogress": eff_read_date,
        }

        order_clauses: List[str] = []
        requires_read_date = False
        requires_release_date = False

        for spec in sort_specs:
            parts = [p.strip() for p in spec.split(",") if p.strip()]
            if not parts:
                continue

            direction = "ASC"
            if parts[-1].lower() in ("asc", "desc"):
                direction = "DESC" if parts[-1].lower() == "desc" else "ASC"
                fields = parts[:-1]
            else:
                fields = parts

            for field in fields:
                clean_field = field.lower().replace("metadata.", "").strip()
                col_expr = allowed_sorts.get(clean_field)
                if not col_expr:
                    col_expr = allowed_sorts.get(clean_field.replace("sort", ""))
                if not col_expr:
                    col_expr = "b.number"

                if col_expr == eff_read_date:
                    requires_read_date = True
                if col_expr == eff_release_date:
                    requires_release_date = True

                order_clauses.append(f"{col_expr} {direction}")

        if not order_clauses:
            order_clauses.append("b.number ASC")

        if requires_read_date and not read_status:
            # When sorting by read date without explicit read_status, only include books with read progress
            conditions.append(f"{eff_read_date} IS NOT NULL")

        if requires_release_date:
            # Ignore books without release data in Grimmory in the new releases list
            conditions.append(f"({eff_release_date} IS NOT NULL AND {eff_release_date} != '')")

        order_by_sql = ", ".join(order_clauses)
        where_clause = f"WHERE {' AND '.join(conditions)}"

        limit_clause = "" if unpaged else "LIMIT ? OFFSET ?"
        limit_params = [] if unpaged else [limit, offset]

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if unpaged:
                total = 0
            else:
                join_series_count = "LEFT JOIN series s ON b.series_id = s.id" if search else ""
                count_query = f"""
                    SELECT COUNT(*) as total FROM books b
                    {join_series_count}
                    {join_rp_clause}
                    {where_clause}
                """
                count_cursor = await db.execute(count_query, rp_join_params + params)
                count_row = await count_cursor.fetchone()
                total = count_row["total"] if count_row else 0

            select_cols = """
                b.*, s.name as series_name,
                rp.page as user_page, rp.completed as user_completed, rp.read_date as user_read_date
            """
            query = f"""
                SELECT {select_cols} FROM books b
                LEFT JOIN series s ON b.series_id = s.id
                {join_rp_clause}
                {where_clause}
                ORDER BY {order_by_sql}
                {limit_clause}
            """
            cursor = await db.execute(query, rp_join_params + params + limit_params)
            rows = await cursor.fetchall()
            result = [dict(r) for r in rows]
            return result, (len(result) if unpaged else total)

    async def get_books_ondeck(
        self,
        library_ids: Optional[List[int]] = None,
        user_id: Optional[int] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Calculates On Deck books for the user according to Komga specifications:
        For each series that has been started:
        1. If a book in the series is currently in progress, that in-progress book is On Deck.
        2. Else if at least one book in the series has been completed, the NEXT unread book in that series is On Deck.
        Series that have never been started (or are completely finished) are excluded.
        """
        if library_ids is not None and len(library_ids) == 0:
            return [], 0

        lib_filter = ""
        lib_params = []
        if library_ids:
            placeholders = ",".join("?" for _ in library_ids)
            lib_filter = f"AND b.library_id IN ({placeholders})"
            lib_params = list(library_ids)

        active_series_clause = ""
        active_series_params: List[Any] = []
        if user_id is not None:
            join_rp_clause = "LEFT JOIN read_progress rp ON (b.id = rp.book_id AND rp.user_id = ?)"
            rp_params = [user_id]
            # Limit candidate series to those where the user has active progress or finished books
            active_series_clause = """
                AND b.series_id IN (
                    SELECT DISTINCT b2.series_id
                    FROM read_progress rp2
                    JOIN books b2 ON rp2.book_id = b2.id
                    WHERE rp2.user_id = ?
                )
            """
            active_series_params = [user_id]
        else:
            join_rp_clause = "LEFT JOIN read_progress rp ON (1 = 0)"
            rp_params = []

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            query = f"""
                SELECT b.*, s.name as series_name,
                       rp.page as user_page, rp.completed as user_completed, rp.read_date as user_read_date
                FROM books b
                LEFT JOIN series s ON b.series_id = s.id
                {join_rp_clause}
                WHERE b.deleted = 0 {active_series_clause} {lib_filter}
                ORDER BY b.series_id, b.number ASC
            """
            cursor = await db.execute(query, rp_params + active_series_params + lib_params)
            rows = await cursor.fetchall()

        series_books: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            book_dict = dict(r)
            series_books.setdefault(book_dict["series_id"], []).append(book_dict)

        ondeck_candidates = []
        from app.services.mapper import parse_raw_json

        for s_id, books in series_books.items():
            books.sort(key=lambda x: x.get("number", 1.0))

            in_progress_books = []
            completed_numbers = []
            unread_books = []
            latest_activity_date = None

            for b in books:
                if user_id is not None:
                    is_comp = bool(b.get("user_completed"))
                    is_prog = not is_comp and ((b.get("user_page") or 0) > 0 or b.get("user_read_date") is not None)
                    r_date = b.get("user_read_date")
                else:
                    raw = parse_raw_json(b.get("raw_json"))
                    is_comp = raw.get("readStatus") == "READ" or raw.get("cbxProgress", {}).get("percentage", 0) >= 95.0 or raw.get("epubProgress", {}).get("percentage", 0) >= 95.0 or raw.get("pdfProgress", {}).get("percentage", 0) >= 95.0
                    cbx_perc = raw.get("cbxProgress", {}).get("percentage", 0)
                    epub_perc = raw.get("epubProgress", {}).get("percentage", 0)
                    pdf_perc = raw.get("pdfProgress", {}).get("percentage", 0)
                    is_prog = not is_comp and (raw.get("readStatus") in ("READING", "IN_PROGRESS") or 0 < cbx_perc < 95.0 or 0 < epub_perc < 95.0 or 0 < pdf_perc < 95.0)
                    r_date = raw.get("dateFinished") or raw.get("cbxProgress", {}).get("lastRead") or raw.get("epubProgress", {}).get("lastRead") or raw.get("pdfProgress", {}).get("lastRead")

                if r_date and (not latest_activity_date or r_date > latest_activity_date):
                    latest_activity_date = r_date

                if is_prog:
                    in_progress_books.append((b, r_date or b.get("last_modified") or ""))
                elif is_comp:
                    completed_numbers.append(b.get("number", 1.0))
                else:
                    unread_books.append(b)

            if in_progress_books:
                # Pick the most recently active in-progress book in the series
                in_progress_books.sort(key=lambda x: x[1], reverse=True)
                chosen = in_progress_books[0][0]
                ondeck_candidates.append({
                    "book": chosen,
                    "activity_date": in_progress_books[0][1] or latest_activity_date or chosen.get("last_modified") or "",
                })
            elif completed_numbers:
                max_completed = max(completed_numbers)
                next_books = [ub for ub in unread_books if ub.get("number", 1.0) > max_completed]
                if not next_books and unread_books:
                    next_books = unread_books
                if next_books:
                    next_book = next_books[0]
                    ondeck_candidates.append({
                        "book": next_book,
                        "activity_date": latest_activity_date or next_book.get("last_modified") or "",
                    })

        ondeck_candidates.sort(key=lambda x: x["activity_date"], reverse=True)
        total = len(ondeck_candidates)
        sliced = [c["book"] for c in ondeck_candidates[offset : offset + limit]]
        return sliced, total

    async def get_books_missing_pages(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        query = """
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.book_type, b.file_path, b.file_size_kb, b.page_count, b.deleted, b.released, b.created, b.last_modified,
                   s.name as series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            WHERE b.deleted = 0
              AND (
                b.page_count IS NULL
                OR b.page_count <= 0
                OR NOT EXISTS (SELECT 1 FROM book_pages bp WHERE bp.book_id = b.id)
              )
            ORDER BY b.id ASC
        """
        if limit:
            query += f" LIMIT {limit}"
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query)
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_all_books_for_page_calc(self) -> List[Dict[str, Any]]:
        query = """
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.book_type, b.file_path, b.file_size_kb, b.page_count, b.deleted, b.released, b.created, b.last_modified,
                   s.name as series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            WHERE b.deleted = 0
            ORDER BY b.id ASC
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query)
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_books_with_page_calc_errors(self) -> List[Dict[str, Any]]:
        query = """
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.book_type, b.file_path, b.file_size_kb, b.page_count, b.deleted, b.released, b.created, b.last_modified,
                   s.name as series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            JOIN page_calc_errors pce ON pce.book_id = b.id
            WHERE b.deleted = 0
            ORDER BY b.id ASC
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query)
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ---------------- Page Dimension / Detail Cache ----------------

    async def upsert_book_pages(self, book_id: int, pages: List[Dict[str, Any]]) -> None:
        rows = [
            (
                book_id,
                p["number"],
                p.get("fileName", f"page-{p['number']}"),
                p.get("mediaType", "image/jpeg"),
                p.get("width", 0),
                p.get("height", 0),
                p.get("sizeBytes", 0),
            )
            for p in pages
        ]
        async with self.write_db() as db:
            await db.execute("DELETE FROM book_pages WHERE book_id = ?", (book_id,))
            if rows:
                await db.executemany(
                    """
                    INSERT INTO book_pages (book_id, page_number, file_name, media_type, width, height, size_bytes)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            await db.commit()

    async def get_book_pages(self, book_id: int) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM book_pages WHERE book_id = ? ORDER BY page_number ASC",
                (book_id,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ---------------- Sync & Stats State ----------------

    async def set_state(self, key: str, value: str) -> None:
        async with self.write_db() as db:
            await db.execute(
                """
                INSERT INTO sync_state (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, value),
            )
            await db.commit()

    async def get_state(self, key: str) -> Optional[str]:
        async with self.get_db() as db:
            cursor = await db.execute("SELECT value FROM sync_state WHERE key = ?", (key,))
            row = await cursor.fetchone()
            return row[0] if row else None

    async def get_stats(self) -> Dict[str, Any]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row

            lib_count = (await (await db.execute("SELECT COUNT(*) as count FROM libraries")).fetchone())["count"]
            series_count = (await (await db.execute("SELECT COUNT(*) as count FROM series")).fetchone())["count"]

            books_row = await (await db.execute(
                """
                SELECT COUNT(*) as total,
                       SUM(CASE WHEN b.page_count > 0 AND EXISTS (SELECT 1 FROM book_pages bp WHERE bp.book_id = b.id) THEN 1 ELSE 0 END) as with_pages,
                       COALESCE(SUM(b.page_count), 0) as total_pages,
                       COALESCE(SUM(b.file_size_kb), 0) as total_file_size_kb
                FROM books b
                WHERE b.deleted = 0
                """
            )).fetchone()
            books_count = int(books_row["total"] or 0) if books_row else 0
            books_with_pages = int(books_row["with_pages"] or 0) if books_row else 0
            total_pages = int(books_row["total_pages"] or 0) if books_row else 0
            total_file_size_kb = int(books_row["total_file_size_kb"] or 0) if books_row else 0
            books_missing_pages = max(0, books_count - books_with_pages)

            users_count = (await (await db.execute("SELECT COUNT(*) as count FROM users")).fetchone())["count"]

            # Formats breakdown
            type_cursor = await db.execute("SELECT book_type, COUNT(*) as count FROM books WHERE deleted = 0 GROUP BY book_type")
            type_rows = await type_cursor.fetchall()
            formats_breakdown = {r["book_type"] or "UNKNOWN": r["count"] for r in type_rows}

            state_cursor = await db.execute("SELECT key, value FROM sync_state WHERE key IN ('last_sync_time', 'sync_status')")
            state_rows = await state_cursor.fetchall()
            state_map = {r["key"]: r["value"] for r in state_rows}
            last_sync = state_map.get("last_sync_time")
            sync_status = state_map.get("sync_status") or "idle"

            # Check DB and WAL file sizes
            db_size_bytes = 0
            wal_size_bytes = 0
            db_path_obj = Path(self.db_path)
            if db_path_obj.exists():
                try:
                    db_size_bytes = db_path_obj.stat().st_size
                except OSError:
                    pass
            wal_path_obj = Path(f"{self.db_path}-wal")
            if wal_path_obj.exists():
                try:
                    wal_size_bytes = wal_path_obj.stat().st_size
                except OSError:
                    pass

            return {
                "libraries_count": lib_count,
                "series_count": series_count,
                "books_count": books_count,
                "books_with_pages": books_with_pages,
                "books_missing_pages": books_missing_pages,
                "total_pages": total_pages,
                "total_file_size_kb": total_file_size_kb,
                "users_count": users_count,
                "formats_breakdown": formats_breakdown,
                "last_sync_time": last_sync,
                "sync_status": sync_status,
                "database_size_bytes": db_size_bytes,
                "wal_size_bytes": wal_size_bytes,
                "total_storage_bytes": db_size_bytes + wal_size_bytes,
            }

    async def get_detailed_stats(self) -> Dict[str, Any]:
        """Collects rich, SQL-backed catalog, storage, reading, taxonomy, and metadata analytics."""
        base = await self.get_stats()
        taxonomy_counts = await self.get_taxonomy_summary()
        total_books = int(base.get("books_count") or 0)

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row

            async def _scalar(sql: str) -> Any:
                cur = await db.execute(sql)
                row = await cur.fetchone()
                return row[0] if row else None

            avg_pages_raw = await _scalar("SELECT AVG(page_count) FROM books WHERE deleted = 0 AND page_count > 0")
            avg_pages_per_book = round(float(avg_pages_raw), 1) if avg_pages_raw is not None else 0.0
            indexed_page_rows = int(await _scalar("SELECT COUNT(*) FROM book_pages") or 0)
            deleted_books_count = int(await _scalar("SELECT COUNT(*) FROM books WHERE deleted = 1") or 0)
            page_calc_errors_count = int(await _scalar("SELECT COUNT(*) FROM page_calc_errors") or 0)

            # Per-library breakdown
            lib_rows = await (await db.execute(
                """
                SELECT
                    l.id AS id,
                    l.name AS name,
                    COALESCE(s_agg.series_count, 0) AS series_count,
                    COALESCE(b_agg.books_count, 0) AS books_count,
                    COALESCE(b_agg.books_with_pages, 0) AS books_with_pages,
                    COALESCE(b_agg.total_pages, 0) AS total_pages,
                    COALESCE(b_agg.total_size_kb, 0) AS total_size_kb
                FROM libraries l
                LEFT JOIN (
                    SELECT library_id, COUNT(*) AS series_count
                    FROM series
                    GROUP BY library_id
                ) s_agg ON s_agg.library_id = l.id
                LEFT JOIN (
                    SELECT
                        b.library_id,
                        COUNT(*) AS books_count,
                        SUM(CASE WHEN b.page_count > 0 AND EXISTS (SELECT 1 FROM book_pages bp WHERE bp.book_id = b.id) THEN 1 ELSE 0 END) AS books_with_pages,
                        COALESCE(SUM(b.page_count), 0) AS total_pages,
                        COALESCE(SUM(b.file_size_kb), 0) AS total_size_kb
                    FROM books b
                    WHERE b.deleted = 0
                    GROUP BY b.library_id
                ) b_agg ON b_agg.library_id = l.id
                ORDER BY books_count DESC, l.name ASC
                """
            )).fetchall()
            libraries_breakdown = []
            for r in lib_rows:
                b_cnt = int(r["books_count"] or 0)
                w_pages = int(r["books_with_pages"] or 0)
                libraries_breakdown.append({
                    "id": int(r["id"]),
                    "name": r["name"],
                    "series_count": int(r["series_count"] or 0),
                    "books_count": b_cnt,
                    "books_with_pages": w_pages,
                    "total_pages": int(r["total_pages"] or 0),
                    "total_size_kb": int(r["total_size_kb"] or 0),
                    "coverage_pct": round((w_pages / b_cnt) * 100.0, 1) if b_cnt > 0 else 0.0,
                })

            # Detailed formats breakdown
            fmt_rows = await (await db.execute(
                """
                SELECT
                    COALESCE(NULLIF(book_type, ''), 'UNKNOWN') AS fmt,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(file_size_kb), 0) AS size_kb,
                    COALESCE(SUM(page_count), 0) AS total_pages,
                    COALESCE(AVG(CASE WHEN page_count > 0 THEN page_count END), 0) AS avg_pages
                FROM books
                WHERE deleted = 0
                GROUP BY fmt
                ORDER BY cnt DESC, fmt ASC
                """
            )).fetchall()
            formats_detailed = []
            for r in fmt_rows:
                cnt = int(r["cnt"] or 0)
                formats_detailed.append({
                    "format": r["fmt"],
                    "count": cnt,
                    "size_kb": int(r["size_kb"] or 0),
                    "total_pages": int(r["total_pages"] or 0),
                    "avg_pages": round(float(r["avg_pages"] or 0), 1),
                    "share_pct": round((cnt / total_books) * 100.0, 1) if total_books > 0 else 0.0,
                })

            # Reading activity summary & per-user breakdown
            ra_row = await (await db.execute(
                """
                SELECT
                    COUNT(*) AS total_records,
                    COALESCE(SUM(CASE WHEN rp.completed = 1 THEN 1 ELSE 0 END), 0) AS completed_books,
                    COALESCE(SUM(CASE WHEN rp.completed = 0 THEN 1 ELSE 0 END), 0) AS in_progress_books,
                    COALESCE(SUM(CASE WHEN rp.completed = 1 AND b.page_count > 0 THEN b.page_count ELSE COALESCE(rp.page, 0) END), 0) AS total_pages_read,
                    COUNT(DISTINCT rp.user_id) AS active_readers
                FROM read_progress rp
                JOIN books b ON b.id = rp.book_id AND b.deleted = 0
                """
            )).fetchone()
            user_rows = await (await db.execute(
                """
                SELECT
                    u.id AS user_id,
                    u.username AS username,
                    u.is_admin AS is_admin,
                    COALESCE(SUM(CASE WHEN b.id IS NOT NULL AND rp.completed = 1 THEN 1 ELSE 0 END), 0) AS completed_count,
                    COALESCE(SUM(CASE WHEN b.id IS NOT NULL AND rp.completed = 0 THEN 1 ELSE 0 END), 0) AS in_progress_count,
                    COALESCE(SUM(CASE WHEN b.id IS NOT NULL THEN (CASE WHEN rp.completed = 1 AND b.page_count > 0 THEN b.page_count ELSE COALESCE(rp.page, 0) END) ELSE 0 END), 0) AS total_pages_read,
                    MAX(CASE WHEN b.id IS NOT NULL THEN rp.read_date END) AS last_read_at
                FROM users u
                LEFT JOIN read_progress rp ON rp.user_id = u.id
                LEFT JOIN books b ON b.id = rp.book_id AND b.deleted = 0
                GROUP BY u.id, u.username, u.is_admin
                ORDER BY (completed_count + in_progress_count) DESC, u.username ASC
                """
            )).fetchall()
            reading_activity = {
                "total_records": int(ra_row["total_records"] or 0) if ra_row else 0,
                "completed_books": int(ra_row["completed_books"] or 0) if ra_row else 0,
                "in_progress_books": int(ra_row["in_progress_books"] or 0) if ra_row else 0,
                "total_pages_read": int(ra_row["total_pages_read"] or 0) if ra_row else 0,
                "active_readers": int(ra_row["active_readers"] or 0) if ra_row else 0,
                "per_user": [
                    {
                        "user_id": int(r["user_id"]),
                        "username": r["username"],
                        "is_admin": bool(r["is_admin"]),
                        "completed_count": int(r["completed_count"] or 0),
                        "in_progress_count": int(r["in_progress_count"] or 0),
                        "total_pages_read": int(r["total_pages_read"] or 0),
                        "last_read_at": r["last_read_at"],
                    }
                    for r in user_rows
                ],
            }

            # Metadata completeness across active books
            def _pct(count: int) -> float:
                return round((count / total_books) * 100.0, 1) if total_books > 0 else 0.0

            with_authors = int(await _scalar("SELECT COUNT(DISTINCT ba.book_id) FROM book_authors ba JOIN books b ON b.id = ba.book_id AND b.deleted = 0") or 0)
            with_tags = int(await _scalar("SELECT COUNT(DISTINCT bt.book_id) FROM book_tags bt JOIN books b ON b.id = bt.book_id AND b.deleted = 0") or 0)
            with_genres = int(await _scalar("SELECT COUNT(DISTINCT bg.book_id) FROM book_genres bg JOIN books b ON b.id = bg.book_id AND b.deleted = 0") or 0)
            with_moods = int(await _scalar("SELECT COUNT(DISTINCT bm.book_id) FROM book_moods bm JOIN books b ON b.id = bm.book_id AND b.deleted = 0") or 0)
            with_publisher = int(await _scalar("SELECT COUNT(DISTINCT bp.book_id) FROM book_publishers bp JOIN books b ON b.id = bp.book_id AND b.deleted = 0") or 0)
            with_language = int(await _scalar("SELECT COUNT(DISTINCT bl.book_id) FROM book_languages bl JOIN books b ON b.id = bl.book_id AND b.deleted = 0") or 0)
            with_age_rating = int(await _scalar("SELECT COUNT(*) FROM books WHERE deleted = 0 AND age_rating IS NOT NULL") or 0)
            with_pages = int(base.get("books_with_pages") or 0)

            metadata_completeness = [
                {"key": "with_pages", "label": "Page Counts", "count": with_pages, "pct": _pct(with_pages)},
                {"key": "with_authors", "label": "Authors", "count": with_authors, "pct": _pct(with_authors)},
                {"key": "with_tags", "label": "Tags", "count": with_tags, "pct": _pct(with_tags)},
                {"key": "with_genres", "label": "Genres", "count": with_genres, "pct": _pct(with_genres)},
                {"key": "with_moods", "label": "Moods", "count": with_moods, "pct": _pct(with_moods)},
                {"key": "with_publisher", "label": "Publishers", "count": with_publisher, "pct": _pct(with_publisher)},
                {"key": "with_language", "label": "Languages", "count": with_language, "pct": _pct(with_language)},
                {"key": "with_age_rating", "label": "Age Ratings", "count": with_age_rating, "pct": _pct(with_age_rating)},
            ]

            # Age rating distribution
            age_rows = await (await db.execute(
                """
                SELECT age_rating, COUNT(*) AS cnt
                FROM books
                WHERE deleted = 0
                GROUP BY age_rating
                ORDER BY age_rating IS NULL, age_rating ASC
                """
            )).fetchall()
            age_rating_distribution = []
            for r in age_rows:
                rating_val = r["age_rating"]
                cnt = int(r["cnt"] or 0)
                age_rating_distribution.append({
                    "rating": rating_val,
                    "label": "Unrated" if rating_val is None else f"{rating_val}+",
                    "count": cnt,
                    "share_pct": _pct(cnt),
                })

            # Top 10 taxonomy items per category
            top_taxonomy: Dict[str, List[Dict[str, Any]]] = {}
            for tbl in ("genres", "tags", "authors", "moods", "publishers", "languages"):
                t_rows = await (await db.execute(
                    f"""
                    SELECT name, SUM(count) AS total_count
                    FROM {tbl}
                    GROUP BY LOWER(name)
                    ORDER BY total_count DESC, name ASC
                    LIMIT 10
                    """
                )).fetchall()
                top_taxonomy[tbl] = [
                    {"name": r["name"], "count": int(r["total_count"] or 0)}
                    for r in t_rows
                ]

            # Largest Books (Top 10 by file size)
            lb_rows = await (await db.execute(
                """
                SELECT
                    b.id AS id,
                    b.name AS name,
                    COALESCE(s.name, '') AS series_name,
                    COALESCE(l.name, '') AS library_name,
                    COALESCE(NULLIF(b.book_type, ''), 'UNKNOWN') AS book_type,
                    COALESCE(b.file_size_kb, 0) AS file_size_kb,
                    COALESCE(b.page_count, 0) AS page_count
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                LEFT JOIN libraries l ON l.id = b.library_id
                WHERE b.deleted = 0
                ORDER BY b.file_size_kb DESC, b.page_count DESC, b.id ASC
                LIMIT 10
                """
            )).fetchall()
            largest_books = [
                {
                    "id": int(r["id"]),
                    "name": r["name"],
                    "series_name": r["series_name"],
                    "library_name": r["library_name"],
                    "book_type": r["book_type"],
                    "file_size_kb": int(r["file_size_kb"] or 0),
                    "page_count": int(r["page_count"] or 0),
                }
                for r in lb_rows
            ]

            # Largest Series (Top 10 by cumulative file size)
            ls_rows = await (await db.execute(
                """
                SELECT
                    s.id AS id,
                    s.name AS name,
                    COALESCE(l.name, '') AS library_name,
                    COUNT(b.id) AS books_count,
                    COALESCE(SUM(b.page_count), 0) AS total_pages,
                    COALESCE(SUM(b.file_size_kb), 0) AS total_size_kb
                FROM series s
                JOIN books b ON b.series_id = s.id AND b.deleted = 0
                LEFT JOIN libraries l ON l.id = s.library_id
                GROUP BY s.id, s.name, l.name
                ORDER BY total_size_kb DESC, total_pages DESC, s.name ASC
                LIMIT 10
                """
            )).fetchall()
            largest_series = [
                {
                    "id": str(r["id"]),
                    "name": r["name"],
                    "library_name": r["library_name"],
                    "books_count": int(r["books_count"] or 0),
                    "total_pages": int(r["total_pages"] or 0),
                    "total_size_kb": int(r["total_size_kb"] or 0),
                }
                for r in ls_rows
            ]

            # Monthly Reading Completions (last 12 active months, chronological order)
            tl_rows = await (await db.execute(
                """
                SELECT
                    substr(rp.read_date, 1, 7) AS month,
                    COUNT(*) AS completed_count,
                    COALESCE(SUM(CASE WHEN b.page_count > 0 THEN b.page_count ELSE COALESCE(rp.page, 0) END), 0) AS pages_read
                FROM read_progress rp
                JOIN books b ON b.id = rp.book_id AND b.deleted = 0
                WHERE rp.completed = 1 AND rp.read_date IS NOT NULL AND length(rp.read_date) >= 7
                GROUP BY month
                ORDER BY month DESC
                LIMIT 12
                """
            )).fetchall()
            reading_timeline = [
                {
                    "month": r["month"],
                    "completed_count": int(r["completed_count"] or 0),
                    "pages_read": int(r["pages_read"] or 0),
                }
                for r in reversed(tl_rows)
            ]

            # Recently Finished Books (Top 10)
            rf_rows = await (await db.execute(
                """
                SELECT
                    rp.book_id AS book_id,
                    b.name AS book_name,
                    COALESCE(s.name, '') AS series_name,
                    COALESCE(u.username, 'Unknown') AS username,
                    COALESCE(b.page_count, 0) AS page_count,
                    rp.read_date AS read_date
                FROM read_progress rp
                JOIN books b ON b.id = rp.book_id AND b.deleted = 0
                LEFT JOIN series s ON s.id = b.series_id
                LEFT JOIN users u ON u.id = rp.user_id
                WHERE rp.completed = 1
                ORDER BY rp.read_date DESC
                LIMIT 10
                """
            )).fetchall()
            recently_finished = [
                {
                    "book_id": int(r["book_id"]),
                    "book_name": r["book_name"],
                    "series_name": r["series_name"],
                    "username": r["username"],
                    "page_count": int(r["page_count"] or 0),
                    "read_date": r["read_date"],
                }
                for r in rf_rows
            ]

        return {
            **base,
            "avg_pages_per_book": avg_pages_per_book,
            "indexed_page_rows": indexed_page_rows,
            "deleted_books_count": deleted_books_count,
            "page_calc_errors_count": page_calc_errors_count,
            "libraries_breakdown": libraries_breakdown,
            "formats_detailed": formats_detailed,
            "reading_activity": reading_activity,
            "taxonomy_counts": taxonomy_counts,
            "metadata_completeness": metadata_completeness,
            "age_rating_distribution": age_rating_distribution,
            "top_taxonomy": top_taxonomy,
            "largest_books": largest_books,
            "largest_series": largest_series,
            "reading_timeline": reading_timeline,
            "recently_finished": recently_finished,
        }

    # ---------------- Page Calculation Job Management ----------------

    async def create_page_calc_job(self, total_books: int) -> int:
        now = datetime.now(timezone.utc).isoformat()
        async with self.write_db() as db:
            cursor = await db.execute(
                """
                INSERT INTO page_calc_jobs (status, total_books, processed_books, updated_books, error_count, started_at)
                VALUES ('running', ?, 0, 0, 0, ?)
                """,
                (total_books, now),
            )
            await db.commit()
            return cursor.lastrowid or 1

    async def update_page_calc_progress(
        self,
        job_id: int,
        processed: int,
        updated: int,
        errors: int,
        removed: int = 0,
        current_book: str = "",
        status: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        async with self.write_db() as db:
            completed_at = datetime.now(timezone.utc).isoformat() if status in ["completed", "failed", "stopped"] else None
            if status:
                await db.execute(
                    """
                    UPDATE page_calc_jobs
                    SET processed_books = ?, updated_books = ?, removed_books = ?, error_count = ?, current_book = ?,
                        status = ?, completed_at = COALESCE(?, completed_at), error_message = ?
                    WHERE id = ?
                    """,
                    (processed, updated, removed, errors, current_book, status, completed_at, error_message, job_id),
                )
            else:
                await db.execute(
                    """
                    UPDATE page_calc_jobs
                    SET processed_books = ?, updated_books = ?, removed_books = ?, error_count = ?, current_book = ?
                    WHERE id = ?
                    """,
                    (processed, updated, removed, errors, current_book, job_id),
                )
            await db.commit()

    async def get_latest_page_calc_job(self) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM page_calc_jobs ORDER BY id DESC LIMIT 1")
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def cleanup_stale_page_calc_jobs(self) -> None:
        async with self.write_db() as db:
            await db.execute(
                "UPDATE page_calc_jobs SET status = 'stopped', current_book = 'Stopped (server restarted)' WHERE status = 'running'"
            )
            await db.commit()

    # ---------------- Page Calculation Error Tracking ----------------

    async def record_page_calc_error(
        self,
        book_id: int,
        book_title: str,
        series_name: Optional[str],
        library_id: Optional[int],
        book_type: Optional[str],
        file_path: Optional[str],
        error_message: str,
        job_id: Optional[int] = None,
    ) -> None:
        async with self.write_db() as db:
            await db.execute(
                """
                INSERT INTO page_calc_errors (
                    job_id, book_id, book_title, series_name, library_id, book_type, file_path, error_message, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(book_id) DO UPDATE SET
                    job_id = excluded.job_id,
                    book_title = excluded.book_title,
                    series_name = excluded.series_name,
                    library_id = excluded.library_id,
                    book_type = excluded.book_type,
                    file_path = excluded.file_path,
                    error_message = excluded.error_message,
                    created_at = CURRENT_TIMESTAMP
                """,
                (job_id, book_id, book_title, series_name, library_id, book_type, file_path, error_message),
            )
            await db.commit()

    async def get_page_calc_errors(self, limit: int = 100) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, job_id, book_id, book_title, series_name, library_id, book_type, file_path, error_message, created_at
                FROM page_calc_errors
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def delete_page_calc_error(self, book_id: int) -> None:
        async with self.write_db() as db:
            await db.execute("DELETE FROM page_calc_errors WHERE book_id = ?", (book_id,))
            await db.commit()

    async def clear_page_calc_errors(self) -> None:
        async with self.write_db() as db:
            await db.execute("DELETE FROM page_calc_errors")
            await db.commit()

    async def get_page_calc_error_count(self) -> int:
        async with self.get_db() as db:
            cursor = await db.execute("SELECT COUNT(*) FROM page_calc_errors")
            row = await cursor.fetchone()
            return row[0] if row else 0

    # ---------------- Metadata Queries (Genres, Publishers, Tags, Authors) ----------------

    async def get_all_genres(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_s = []
        clauses_b = ["b.deleted = 0"]
        params_s: List[Any] = []
        params_b: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_s.append(f"s.library_id IN ({ph})")
            params_s.extend(library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)

        where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""
        where_b = f"WHERE {' AND '.join(clauses_b)}"

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND genre LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT genre FROM (
                SELECT CASE WHEN g.type = 'object' THEN json_extract(g.value, '$.name') ELSE g.value END as genre
                FROM series s, json_each(s.raw_json, '$.genres') as g
                {where_s}
                UNION
                SELECT CASE WHEN g.type = 'object' THEN json_extract(g.value, '$.name') ELSE g.value END as genre
                FROM books b, json_each(b.raw_json, '$.metadata.genres') as g
                {where_b}
                UNION
                SELECT CASE WHEN g.type = 'object' THEN json_extract(g.value, '$.name') ELSE g.value END as genre
                FROM books b, json_each(b.raw_json, '$.genres') as g
                {where_b}
                UNION
                SELECT CASE WHEN g.type = 'object' THEN json_extract(g.value, '$.name') ELSE g.value END as genre
                FROM books b, json_each(b.raw_json, '$.metadata.categories') as g
                {where_b}
                UNION
                SELECT CASE WHEN g.type = 'object' THEN json_extract(g.value, '$.name') ELSE g.value END as genre
                FROM books b, json_each(b.raw_json, '$.categories') as g
                {where_b}
            )
            WHERE genre IS NOT NULL AND TRIM(genre) != '' {search_clause}
            ORDER BY genre COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_s + params_b * 4 + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_all_publishers(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_s = []
        clauses_b = ["b.deleted = 0"]
        params_s: List[Any] = []
        params_b: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_s.append(f"s.library_id IN ({ph})")
            params_s.extend(library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)

        where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""
        where_b = f"WHERE {' AND '.join(clauses_b)}"

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND pub LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT pub FROM (
                SELECT json_extract(s.raw_json, '$.publisher') as pub
                FROM series s
                {where_s}
                UNION
                SELECT COALESCE(
                    json_extract(b.raw_json, '$.metadata.publisher.name'),
                    json_extract(b.raw_json, '$.metadata.publisher'),
                    json_extract(b.raw_json, '$.publisher.name'),
                    json_extract(b.raw_json, '$.publisher')
                ) as pub
                FROM books b
                {where_b}
            )
            WHERE pub IS NOT NULL AND TRIM(pub) != '' {search_clause}
            ORDER BY pub COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_s + params_b + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_all_tags(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_s = []
        clauses_b = ["b.deleted = 0"]
        params_s: List[Any] = []
        params_b: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_s.append(f"s.library_id IN ({ph})")
            params_s.extend(library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)

        where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""
        where_b = f"WHERE {' AND '.join(clauses_b)}"

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND tag LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT tag FROM (
                SELECT CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
                FROM series s, json_each(s.raw_json, '$.tags') as t
                {where_s}
                UNION
                SELECT CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
                FROM books b, json_each(b.raw_json, '$.metadata.tags') as t
                {where_b}
                UNION
                SELECT CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
                FROM books b, json_each(b.raw_json, '$.tags') as t
                {where_b}
            )
            WHERE tag IS NOT NULL AND TRIM(tag) != '' {search_clause}
            ORDER BY tag COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_s + params_b + params_b + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_series_release_years(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses = ["release_date IS NOT NULL", "LENGTH(release_date) >= 4"]
        params: List[Any] = []
        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses.append(f"library_id IN ({ph})")
            params.extend(library_ids)
        if search:
            clauses.append("SUBSTR(release_date, 1, 4) LIKE ?")
            params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT SUBSTR(release_date, 1, 4) AS yr
            FROM series
            WHERE {' AND '.join(clauses)}
            ORDER BY yr DESC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0] and r[0].isdigit()]

    async def get_all_languages(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_s = []
        clauses_b = ["b.deleted = 0"]
        params_s: List[Any] = []
        params_b: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_s.append(f"s.library_id IN ({ph})")
            params_s.extend(library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)

        where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""
        where_b = f"WHERE {' AND '.join(clauses_b)}"

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND lang LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT lang FROM (
                SELECT json_extract(s.raw_json, '$.language') as lang FROM series s {where_s}
                UNION
                SELECT COALESCE(json_extract(b.raw_json, '$.metadata.language'), json_extract(b.raw_json, '$.language')) as lang FROM books b {where_b}
            )
            WHERE lang IS NOT NULL AND TRIM(lang) != '' {search_clause}
            ORDER BY lang COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_s + params_b + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_book_tags(
        self,
        library_ids: Optional[List[int]] = None,
        series_id: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_b = ["b.deleted = 0"]
        params_b: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)

        if series_id:
            clauses_b.append("(b.series_id = ? OR b.series_id LIKE ? OR b.series_id LIKE ?)")
            params_b.extend([series_id, f"{series_id}-%", f"%-{series_id}"])

        where_b = f"WHERE {' AND '.join(clauses_b)}"

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND tag LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT tag FROM (
                SELECT CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
                FROM books b, json_each(b.raw_json, '$.metadata.tags') as t
                {where_b}
                UNION
                SELECT CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
                FROM books b, json_each(b.raw_json, '$.tags') as t
                {where_b}
            )
            WHERE tag IS NOT NULL AND TRIM(tag) != '' {search_clause}
            ORDER BY tag COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_b + params_b + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_series_tags(
        self,
        library_ids: Optional[List[int]] = None,
        search: Optional[str] = None,
    ) -> List[str]:
        clauses_s = []
        params_s: List[Any] = []

        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            clauses_s.append(f"s.library_id IN ({ph})")
            params_s.extend(library_ids)

        where_s = f"WHERE {' AND '.join(clauses_s)}" if clauses_s else ""

        search_clause = ""
        search_params: List[Any] = []
        if search:
            search_clause = "AND tag LIKE ?"
            search_params.append(f"%{search}%")

        query = f"""
            SELECT DISTINCT
                CASE WHEN t.type = 'object' THEN json_extract(t.value, '$.name') ELSE t.value END as tag
            FROM series s, json_each(s.raw_json, '$.tags') as t
            {where_s}
            WHERE tag IS NOT NULL AND TRIM(tag) != '' {search_clause}
            ORDER BY tag COLLATE NOCASE ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params_s + search_params)
            rows = await cursor.fetchall()
            return [r[0] for r in rows if r[0]]

    async def get_author_roles(self) -> List[str]:
        standard = ["writer", "penciller", "inker", "colorist", "letterer", "cover", "editor", "translator"]
        async with self.get_db() as db:
            cursor = await db.execute("SELECT DISTINCT role FROM authors WHERE role IS NOT NULL AND TRIM(role) != ''")
            rows = await cursor.fetchall()
            db_roles = [r[0] for r in rows if r[0]]
        all_roles = sorted(set(standard + db_roles))
        return all_roles

    async def get_authors_list(
        self,
        search: Optional[str] = None,
        role: Optional[str] = None,
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        offset: int = 0,
        limit: int = 20,
        unpaged: bool = False,
    ) -> Tuple[List[Dict[str, str]], int]:
        outer_clauses = ["name IS NOT NULL AND TRIM(name) != ''"]
        outer_params: List[Any] = []
        if search:
            outer_clauses.append("name LIKE ?")
            outer_params.append(f"%{search}%")
        if role:
            outer_clauses.append("LOWER(role) = LOWER(?)")
            outer_params.append(role)
        where_outer = f"WHERE {' AND '.join(outer_clauses)}"

        if not series_ids:
            lib_clauses = list(outer_clauses)
            lib_params = list(outer_params)
            if library_ids is not None:
                if len(library_ids) == 0:
                    return [], 0
                ph = ",".join("?" for _ in library_ids)
                lib_clauses.append(f"library_id IN ({ph})")
                lib_params.extend(library_ids)

            where_lib = f"WHERE {' AND '.join(lib_clauses)}"

            # Fast path: query directly from indexed authors table if populated
            async with self.get_db() as db:
                db.row_factory = aiosqlite.Row
                count_q = f"SELECT COUNT(*) as total FROM (SELECT name, role FROM authors {where_lib} GROUP BY name, role)"
                cur = await db.execute(count_q, lib_params)
                row = await cur.fetchone()
                total = row["total"] if row else 0

                if total > 0 or library_ids is not None:
                    if unpaged:
                        data_q = f"SELECT name, role FROM authors {where_lib} GROUP BY name, role ORDER BY name COLLATE NOCASE ASC"
                        data_params = lib_params
                    else:
                        data_q = f"SELECT name, role FROM authors {where_lib} GROUP BY name, role ORDER BY name COLLATE NOCASE ASC LIMIT ? OFFSET ?"
                        data_params = lib_params + [limit, offset]

                    cur_data = await db.execute(data_q, data_params)
                    rows = await cur_data.fetchall()
                    return [{"name": r["name"], "role": r["role"]} for r in rows], total

        clauses_b = ["b.deleted = 0"]
        params_b: List[Any] = []
        if library_ids is not None:
            if len(library_ids) == 0:
                return [], 0
            ph = ",".join("?" for _ in library_ids)
            clauses_b.append(f"b.library_id IN ({ph})")
            params_b.extend(library_ids)
        if series_ids:
            s_clauses = []
            for s_id in series_ids:
                s_clauses.append("(b.series_id = ? OR b.series_id LIKE ? OR b.series_id LIKE ?)")
                params_b.extend([s_id, f"{s_id}-%", f"%-{s_id}"])
            clauses_b.append(f"({' OR '.join(s_clauses)})")

        where_b = f"WHERE {' AND '.join(clauses_b)}"

        base_cte = f"""
            WITH extracted_authors AS (
                SELECT DISTINCT
                    CASE WHEN a.type = 'object' THEN json_extract(a.value, '$.name') ELSE a.value END as name,
                    CASE WHEN a.type = 'object' THEN COALESCE(json_extract(a.value, '$.role'), 'writer') ELSE 'writer' END as role
                FROM books b, json_each(b.raw_json, '$.metadata.authors') as a
                {where_b}
                UNION
                SELECT DISTINCT
                    CASE WHEN a.type = 'object' THEN json_extract(a.value, '$.name') ELSE a.value END as name,
                    CASE WHEN a.type = 'object' THEN COALESCE(json_extract(a.value, '$.role'), 'writer') ELSE 'writer' END as role
                FROM books b, json_each(b.raw_json, '$.authors') as a
                {where_b}
            )
        """
        count_q = f"{base_cte} SELECT COUNT(*) as total FROM extracted_authors {where_outer}"
        if unpaged:
            data_q = f"{base_cte} SELECT name, role FROM extracted_authors {where_outer} ORDER BY name COLLATE NOCASE ASC"
            data_params = params_b + params_b + outer_params
        else:
            data_q = f"{base_cte} SELECT name, role FROM extracted_authors {where_outer} ORDER BY name COLLATE NOCASE ASC LIMIT ? OFFSET ?"
            data_params = params_b + params_b + outer_params + [limit, offset]

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(count_q, params_b + params_b + outer_params)
            row = await cur.fetchone()
            total = row["total"] if row else 0
            cur_data = await db.execute(data_q, data_params)
            rows = await cur_data.fetchall()
            return [{"name": r["name"], "role": r["role"]} for r in rows], total

    async def get_author_names_list(
        self,
        search: Optional[str] = None,
        role: Optional[str] = None,
        library_ids: Optional[List[int]] = None,
        series_ids: Optional[List[str]] = None,
        offset: int = 0,
        limit: int = 20,
        unpaged: bool = False,
    ) -> Tuple[List[str], int]:
        outer_clauses = ["name IS NOT NULL AND TRIM(name) != ''"]
        outer_params: List[Any] = []
        if search:
            outer_clauses.append("name LIKE ?")
            outer_params.append(f"%{search}%")
        if role:
            outer_clauses.append("LOWER(role) = LOWER(?)")
            outer_params.append(role)

        if not series_ids:
            lib_clauses = list(outer_clauses)
            lib_params = list(outer_params)
            if library_ids is not None:
                if len(library_ids) == 0:
                    return [], 0
                ph = ",".join("?" for _ in library_ids)
                lib_clauses.append(f"library_id IN ({ph})")
                lib_params.extend(library_ids)

            where_lib = f"WHERE {' AND '.join(lib_clauses)}"
            async with self.get_db() as db:
                db.row_factory = aiosqlite.Row
                count_q = f"SELECT COUNT(DISTINCT name) as total FROM authors {where_lib}"
                cur = await db.execute(count_q, lib_params)
                row = await cur.fetchone()
                total = row["total"] if row else 0

                if total > 0 or library_ids is not None:
                    if unpaged:
                        data_q = f"SELECT name FROM authors {where_lib} GROUP BY name ORDER BY name COLLATE NOCASE ASC"
                        data_params = lib_params
                    else:
                        data_q = f"SELECT name FROM authors {where_lib} GROUP BY name ORDER BY name COLLATE NOCASE ASC LIMIT ? OFFSET ?"
                        data_params = lib_params + [limit, offset]

                    cur_data = await db.execute(data_q, data_params)
                    rows = await cur_data.fetchall()
                    return [r["name"] for r in rows], total

        authors, total = await self.get_authors_list(
            search=search,
            role=role,
            library_ids=library_ids,
            series_ids=series_ids,
            offset=offset,
            limit=limit,
            unpaged=unpaged,
        )
        seen = set()
        names = []
        for a in authors:
            if a["name"].lower() not in seen:
                seen.add(a["name"].lower())
                names.append(a["name"])
        return names, total

    # ---------------- Taxonomy & Metadata Rules Operations ----------------

    @staticmethod
    async def _rebuild_taxonomy_tables_conn(db: aiosqlite.Connection, from_books_raw: bool = False) -> None:
        """Recomputes normalized taxonomy link and summary tables on an open write connection."""
        if from_books_raw:
            from app.services.mapper import (
                extract_authors_data,
                extract_genres,
                extract_language,
                extract_moods,
                extract_publisher,
                extract_tags,
                parse_raw_json,
            )

            for tbl in ("book_authors", "book_tags", "book_genres", "book_moods", "book_publishers", "book_languages"):
                await db.execute(f"DELETE FROM {tbl}")

            cursor = await db.execute("SELECT id, library_id, raw_json FROM books WHERE deleted = 0")
            while True:
                rows = await cursor.fetchmany(1000)
                if not rows:
                    break
                ba_rows = []
                bt_rows = []
                bg_rows = []
                bm_rows = []
                bp_rows = []
                bl_rows = []
                for bid, lib_id, raw_str in rows:
                    lib = lib_id or 1
                    b_data = parse_raw_json(raw_str)
                    seen_a = set()
                    for a in extract_authors_data(b_data):
                        if a.get("name"):
                            role = a.get("role", "writer") or "writer"
                            key = (a["name"].lower(), role.lower())
                            if key not in seen_a:
                                seen_a.add(key)
                                ba_rows.append((bid, lib, a["name"], role))
                    for t in extract_tags(b_data):
                        bt_rows.append((bid, lib, t))
                    for g in extract_genres(b_data):
                        bg_rows.append((bid, lib, g))
                    for m in extract_moods(b_data):
                        bm_rows.append((bid, lib, m))
                    if pub := extract_publisher(b_data):
                        bp_rows.append((bid, lib, pub))
                    if lang := extract_language(b_data):
                        bl_rows.append((bid, lib, lang))
                if ba_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_authors (book_id, library_id, name, role) VALUES (?, ?, ?, ?)",
                        ba_rows,
                    )
                if bt_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_tags (book_id, library_id, name) VALUES (?, ?, ?)",
                        bt_rows,
                    )
                if bg_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_genres (book_id, library_id, name) VALUES (?, ?, ?)",
                        bg_rows,
                    )
                if bm_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_moods (book_id, library_id, name) VALUES (?, ?, ?)",
                        bm_rows,
                    )
                if bp_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_publishers (book_id, library_id, name) VALUES (?, ?, ?)",
                        bp_rows,
                    )
                if bl_rows:
                    await db.executemany(
                        "INSERT OR IGNORE INTO book_languages (book_id, library_id, name) VALUES (?, ?, ?)",
                        bl_rows,
                    )
        else:
            for tbl in ("book_authors", "book_tags", "book_genres", "book_moods", "book_publishers", "book_languages"):
                await db.execute(
                    f"DELETE FROM {tbl} WHERE book_id NOT IN (SELECT id FROM books WHERE deleted = 0)"
                )

        await db.execute("DELETE FROM authors")
        await db.execute(
            """
            INSERT INTO authors (library_id, name, role, count)
            SELECT library_id, name, role, COUNT(*)
            FROM book_authors
            GROUP BY library_id, name, role
            """
        )

        for link_tbl, sum_tbl in (
            ("book_tags", "tags"),
            ("book_genres", "genres"),
            ("book_moods", "moods"),
            ("book_publishers", "publishers"),
            ("book_languages", "languages"),
        ):
            await db.execute(f"DELETE FROM {sum_tbl}")
            await db.execute(
                f"""
                INSERT INTO {sum_tbl} (library_id, name, count)
                SELECT library_id, name, COUNT(*)
                FROM {link_tbl}
                GROUP BY library_id, name
                """
            )

    async def rebuild_taxonomy_tables(self, from_books_raw: bool = False) -> None:
        async def _op(db):
            await self._rebuild_taxonomy_tables_conn(db, from_books_raw=from_books_raw)

        await self._execute_write_with_retry(_op, "rebuild_taxonomy_tables")

    async def get_taxonomy_items(
        self,
        kind: str,
        library_id: Optional[int] = None,
        search: Optional[str] = None,
        sort: str = "count_desc",
        offset: int = 0,
        limit: int = 50,
    ) -> Tuple[List[Dict[str, Any]], int]:
        table_map = {
            "author": ("authors", True),
            "tag": ("tags", False),
            "genre": ("genres", False),
            "mood": ("moods", False),
            "publisher": ("publishers", False),
            "language": ("languages", False),
        }
        if kind not in table_map:
            raise ValueError(f"Unsupported taxonomy kind: {kind}")

        table_name, has_role = table_map[kind]
        clauses: List[str] = ["name IS NOT NULL", "TRIM(name) != ''"]
        params: List[Any] = []
        if library_id is not None:
            clauses.append("library_id = ?")
            params.append(library_id)
        if search:
            clauses.append("name LIKE ?")
            params.append(f"%{search}%")

        where_sql = f"WHERE {' AND '.join(clauses)}"
        group_cols = "name, role" if has_role else "name"
        select_cols = "name, role, SUM(count) as count" if has_role else "name, SUM(count) as count"
        order_sql = (
            "name COLLATE NOCASE ASC"
            if sort == "name_asc"
            else "count DESC, name COLLATE NOCASE ASC"
        )

        count_q = f"SELECT COUNT(*) as total FROM (SELECT {group_cols} FROM {table_name} {where_sql} GROUP BY {group_cols})"
        data_q = (
            f"SELECT {select_cols} FROM {table_name} {where_sql} "
            f"GROUP BY {group_cols} ORDER BY {order_sql} LIMIT ? OFFSET ?"
        )

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur_c = await db.execute(count_q, params)
            c_row = await cur_c.fetchone()
            total = c_row["total"] if c_row else 0

            cur_d = await db.execute(data_q, params + [limit, offset])
            rows = await cur_d.fetchall()
            items = []
            for r in rows:
                entry: Dict[str, Any] = {"name": r["name"], "count": r["count"]}
                if has_role:
                    entry["role"] = r["role"]
                items.append(entry)
            return items, total

    async def get_all_taxonomy_counts(self, kind: str, library_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Returns all exact-name taxonomy entries and their book counts for duplicate detection."""
        table_map = {
            "author": "authors",
            "tag": "tags",
            "genre": "genres",
            "mood": "moods",
            "publisher": "publishers",
            "language": "languages",
        }
        if kind not in table_map:
            raise ValueError(f"Unsupported taxonomy kind: {kind}")

        table_name = table_map[kind]
        clauses = ["name IS NOT NULL", "TRIM(name) != ''"]
        params: List[Any] = []
        if library_id is not None:
            clauses.append("library_id = ?")
            params.append(library_id)

        where_sql = f"WHERE {' AND '.join(clauses)}"
        query = f"SELECT name, SUM(count) AS count FROM {table_name} {where_sql} GROUP BY name"
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(query, params)
            rows = await cur.fetchall()
            return [{"name": r["name"], "count": int(r["count"] or 0)} for r in rows]

    async def get_taxonomy_summary(self) -> Dict[str, int]:
        async with self.get_db() as db:
            async def _scalar(sql: str) -> int:
                cur = await db.execute(sql)
                row = await cur.fetchone()
                return int(row[0]) if row and row[0] is not None else 0

            return {
                "authors_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM authors"),
                "tags_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM tags"),
                "genres_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM genres"),
                "moods_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM moods"),
                "publishers_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM publishers"),
                "languages_count": await _scalar("SELECT COUNT(DISTINCT LOWER(name)) FROM languages"),
                "rated_series_count": await _scalar(
                    "SELECT COUNT(*) FROM series WHERE COALESCE(age_rating, CAST(json_extract(raw_json, '$.ageRating') AS INTEGER)) IS NOT NULL"
                ),
                "rated_books_count": await _scalar(
                    "SELECT COUNT(*) FROM books WHERE deleted = 0 AND COALESCE(age_rating, CAST(json_extract(raw_json, '$.metadata.ageRating') AS INTEGER)) IS NOT NULL"
                ),
                "isbn10_books_count": await _scalar(
                    "SELECT COUNT(*) FROM books WHERE deleted = 0 AND TRIM(COALESCE(json_extract(raw_json, '$.metadata.isbn10'), json_extract(raw_json, '$.isbn10'), '')) != ''"
                ),
                "rules_total": await _scalar("SELECT COUNT(*) FROM metadata_rules"),
                "rules_enabled": await _scalar("SELECT COUNT(*) FROM metadata_rules WHERE enabled = 1"),
            }

    async def get_all_age_ratings(self, library_ids: Optional[List[int]] = None) -> List[int]:
        clauses = ["rating IS NOT NULL"]
        sub_clauses: List[str] = []
        params: List[Any] = []
        if library_ids is not None:
            if len(library_ids) == 0:
                return []
            ph = ",".join("?" for _ in library_ids)
            sub_clauses.append(f"library_id IN ({ph})")
            params.extend(library_ids)

        where_sub = f"WHERE {' AND '.join(sub_clauses)}" if sub_clauses else ""
        query = f"""
            SELECT DISTINCT rating FROM (
                SELECT COALESCE(age_rating, CAST(json_extract(raw_json, '$.ageRating') AS INTEGER)) AS rating
                FROM series
                {where_sub}
            )
            WHERE {' AND '.join(clauses)}
            ORDER BY rating ASC
        """
        async with self.get_db() as db:
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            ratings: List[int] = []
            for r in rows:
                if r[0] is not None:
                    try:
                        val = int(r[0])
                        if val >= 0:
                            ratings.append(val)
                    except (ValueError, TypeError):
                        pass
            return sorted(set(ratings))

    @staticmethod
    def _row_to_rule(row: aiosqlite.Row) -> Dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled", 1))
        d["stop_on_match"] = bool(d.get("stop_on_match", 0))
        raw_conds = d.pop("conditions_json", None)
        conds: List[Dict[str, Any]] = []
        if raw_conds:
            try:
                parsed = json.loads(raw_conds)
                if isinstance(parsed, list):
                    conds = [c for c in parsed if isinstance(c, dict)]
            except Exception:
                conds = []
        d["conditions"] = conds
        return d

    async def get_metadata_rules(self, enabled_only: bool = False) -> List[Dict[str, Any]]:
        where_sql = "WHERE enabled = 1" if enabled_only else ""
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                f"SELECT * FROM metadata_rules {where_sql} ORDER BY position ASC, id ASC"
            )
            rows = await cursor.fetchall()
            return [self._row_to_rule(r) for r in rows]

    async def get_metadata_rule(self, rule_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM metadata_rules WHERE id = ?", (rule_id,))
            row = await cursor.fetchone()
            return self._row_to_rule(row) if row else None

    async def create_metadata_rule(self, rule: Dict[str, Any]) -> Dict[str, Any]:
        created_rule: Optional[Dict[str, Any]] = None

        async def _op(db):
            nonlocal created_rule
            pos = rule.get("position")
            if pos is None:
                cur = await db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM metadata_rules")
                row = await cur.fetchone()
                pos = int(row[0]) if row else 0

            conds = rule.get("conditions")
            conds_json = json.dumps(conds, separators=(",", ":")) if isinstance(conds, list) and conds else None

            cur = await db.execute(
                """
                INSERT INTO metadata_rules (
                    name, enabled, position, source_field, match_type, match_pattern,
                    action, target_field, target_value, age_rating, content_rating,
                    age_rating_mode, library_id, stop_on_match, conditions_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule.get("name", ""),
                    1 if rule.get("enabled", True) else 0,
                    int(pos),
                    rule["source_field"],
                    rule.get("match_type", "case_insensitive"),
                    rule["match_pattern"],
                    rule["action"],
                    rule.get("target_field"),
                    rule.get("target_value"),
                    rule.get("age_rating"),
                    rule.get("content_rating"),
                    rule.get("age_rating_mode", "max"),
                    rule.get("library_id"),
                    1 if rule.get("stop_on_match", False) else 0,
                    conds_json,
                ),
            )
            new_id = cur.lastrowid
            db.row_factory = aiosqlite.Row
            r_cur = await db.execute("SELECT * FROM metadata_rules WHERE id = ?", (new_id,))
            row = await r_cur.fetchone()
            created_rule = self._row_to_rule(row) if row else None

        await self._execute_write_with_retry(_op, "create_metadata_rule")
        return created_rule  # type: ignore[return-value]

    async def update_metadata_rule(self, rule_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        updated_rule: Optional[Dict[str, Any]] = None
        allowed = (
            "name", "enabled", "position", "source_field", "match_type", "match_pattern",
            "action", "target_field", "target_value", "age_rating", "content_rating",
            "age_rating_mode", "library_id", "stop_on_match",
        )

        async def _op(db):
            nonlocal updated_rule
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM metadata_rules WHERE id = ?", (rule_id,))
            existing = await cur.fetchone()
            if not existing:
                return

            set_clauses = []
            params: List[Any] = []
            for key in allowed:
                if key in updates:
                    val = updates[key]
                    if key in ("enabled", "stop_on_match"):
                        val = 1 if val else 0
                    set_clauses.append(f"{key} = ?")
                    params.append(val)
            if "conditions" in updates:
                c_val = updates["conditions"]
                c_json = json.dumps(c_val, separators=(",", ":")) if isinstance(c_val, list) and c_val else None
                set_clauses.append("conditions_json = ?")
                params.append(c_json)

            if set_clauses:
                set_clauses.append("updated_at = CURRENT_TIMESTAMP")
                params.append(rule_id)
                await db.execute(
                    f"UPDATE metadata_rules SET {', '.join(set_clauses)} WHERE id = ?",
                    params,
                )

            cur2 = await db.execute("SELECT * FROM metadata_rules WHERE id = ?", (rule_id,))
            row2 = await cur2.fetchone()
            updated_rule = self._row_to_rule(row2) if row2 else None

        await self._execute_write_with_retry(_op, "update_metadata_rule")
        return updated_rule

    async def delete_metadata_rule(self, rule_id: int) -> bool:
        deleted = False

        async def _op(db):
            nonlocal deleted
            cur = await db.execute("DELETE FROM metadata_rules WHERE id = ?", (rule_id,))
            deleted = (cur.rowcount or 0) > 0

        await self._execute_write_with_retry(_op, "delete_metadata_rule")
        return deleted

    async def bulk_update_metadata_rules(
        self,
        rule_ids: List[int],
        action: str,
        library_id: Optional[int] = None,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Bulk enable, disable, delete, or reassign library scope for metadata rules."""
        if action not in ("enable", "disable", "delete", "set_library"):
            raise ValueError(f"Unsupported bulk action: {action}")
        clean_ids: List[int] = []
        seen = set()
        for raw_id in rule_ids or []:
            try:
                rid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if rid > 0 and rid not in seen:
                seen.add(rid)
                clean_ids.append(rid)

        if not clean_ids:
            return 0, await self.get_metadata_rules(enabled_only=False)

        placeholders = ", ".join("?" for _ in clean_ids)
        affected = 0

        async def _op(db):
            nonlocal affected
            if action == "enable":
                cur = await db.execute(
                    f"UPDATE metadata_rules SET enabled = 1, updated_at = CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
                    clean_ids,
                )
            elif action == "disable":
                cur = await db.execute(
                    f"UPDATE metadata_rules SET enabled = 0, updated_at = CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
                    clean_ids,
                )
            elif action == "delete":
                cur = await db.execute(
                    f"DELETE FROM metadata_rules WHERE id IN ({placeholders})",
                    clean_ids,
                )
            else:
                cur = await db.execute(
                    f"UPDATE metadata_rules SET library_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
                    [library_id, *clean_ids],
                )
            affected = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, f"bulk_update_metadata_rules:{action}")
        return affected, await self.get_metadata_rules(enabled_only=False)

    async def apply_merged_metadata_rules(
        self,
        merged_groups: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Atomically applies merged rule updates, deletes absorbed rules, and re-indexes positions."""
        if not merged_groups:
            return await self.get_metadata_rules(enabled_only=False)

        async def _op(db):
            for grp in merged_groups:
                surv_id = grp.get("surviving_rule_id")
                merged_rule = grp.get("merged_rule") or {}
                absorbed_ids = [
                    int(rid) for rid in (grp.get("absorbed_rule_ids") or [])
                    if rid is not None and int(rid) > 0
                ]
                if surv_id is not None and merged_rule:
                    await db.execute(
                        """
                        UPDATE metadata_rules
                        SET name = ?, match_type = ?, match_pattern = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            str(merged_rule.get("name") or ""),
                            str(merged_rule.get("match_type") or "case_insensitive"),
                            str(merged_rule.get("match_pattern") or ""),
                            int(surv_id),
                        ),
                    )
                if absorbed_ids:
                    placeholders = ", ".join("?" for _ in absorbed_ids)
                    await db.execute(
                        f"DELETE FROM metadata_rules WHERE id IN ({placeholders})",
                        absorbed_ids,
                    )

            cur = await db.execute("SELECT id FROM metadata_rules ORDER BY position ASC, id ASC")
            remaining_ids = [int(r[0]) for r in await cur.fetchall()]
            if remaining_ids:
                await db.executemany(
                    "UPDATE metadata_rules SET position = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    [(idx, rid) for idx, rid in enumerate(remaining_ids)],
                )

        await self._execute_write_with_retry(_op, "apply_merged_metadata_rules")
        return await self.get_metadata_rules(enabled_only=False)

    async def create_metadata_rule_snapshot(
        self,
        reason: str,
        rules: Optional[List[Dict[str, Any]]] = None,
        max_keep: int = 20,
    ) -> Dict[str, Any]:
        """Stores a portable JSON snapshot of current metadata rules and prunes old snapshots."""
        snapshot_info: Dict[str, Any] = {}
        portable_keys = (
            "name", "enabled", "source_field", "match_type", "match_pattern",
            "conditions", "action", "target_field", "target_value", "age_rating",
            "content_rating", "age_rating_mode", "library_id", "stop_on_match",
        )

        async def _op(db):
            nonlocal snapshot_info
            db.row_factory = aiosqlite.Row
            src_rules = rules
            if src_rules is None:
                cur_r = await db.execute("SELECT * FROM metadata_rules ORDER BY position ASC, id ASC")
                src_rules = [self._row_to_rule(r) for r in await cur_r.fetchall()]
            portable = [{k: r.get(k) for k in portable_keys} for r in src_rules]
            rules_json = json.dumps(portable, separators=(",", ":"))
            cur = await db.execute(
                """
                INSERT INTO metadata_rule_snapshots (reason, rule_count, rules_json)
                VALUES (?, ?, ?)
                """,
                (str(reason or "")[:200], len(portable), rules_json),
            )
            snap_id = int(cur.lastrowid)
            if max_keep > 0:
                await db.execute(
                    """
                    DELETE FROM metadata_rule_snapshots
                    WHERE id NOT IN (
                        SELECT id FROM metadata_rule_snapshots ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (int(max_keep),),
                )
            cur_info = await db.execute(
                "SELECT id, reason, rule_count, created_at FROM metadata_rule_snapshots WHERE id = ?",
                (snap_id,),
            )
            row = await cur_info.fetchone()
            snapshot_info = dict(row) if row else {
                "id": snap_id,
                "reason": str(reason or "")[:200],
                "rule_count": len(portable),
                "created_at": "",
            }

        await self._execute_write_with_retry(_op, "create_metadata_rule_snapshot")
        return snapshot_info

    async def list_metadata_rule_snapshots(self, limit: int = 20) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT id, reason, rule_count, created_at
                FROM metadata_rule_snapshots
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_metadata_rule_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT id, reason, rule_count, rules_json, created_at FROM metadata_rule_snapshots WHERE id = ?",
                (int(snapshot_id),),
            )
            row = await cur.fetchone()
            if not row:
                return None
            data = dict(row)
            raw_json = data.pop("rules_json", "[]")
            try:
                parsed = json.loads(raw_json)
                data["rules"] = parsed if isinstance(parsed, list) else []
            except Exception:
                data["rules"] = []
            return data

    async def replace_metadata_rule_with_many(
        self,
        rule_id: int,
        new_rules: List[Dict[str, Any]],
    ) -> Optional[List[Dict[str, Any]]]:
        """Atomically replaces a single rule with multiple rules at the same position."""
        found = False

        async def _op(db):
            nonlocal found
            cur = await db.execute("SELECT id FROM metadata_rules ORDER BY position ASC, id ASC")
            existing_ids = [int(r[0]) for r in await cur.fetchall()]
            if int(rule_id) not in existing_ids:
                return
            found = True
            target_idx = existing_ids.index(int(rule_id))
            await db.execute("DELETE FROM metadata_rules WHERE id = ?", (int(rule_id),))

            new_ids: List[int] = []
            for rule in new_rules:
                conds = rule.get("conditions")
                conds_json = json.dumps(conds, separators=(",", ":")) if isinstance(conds, list) and conds else None
                ins = await db.execute(
                    """
                    INSERT INTO metadata_rules (
                        name, enabled, position, source_field, match_type, match_pattern,
                        action, target_field, target_value, age_rating, content_rating,
                        age_rating_mode, library_id, stop_on_match, conditions_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rule.get("name", ""),
                        1 if rule.get("enabled", True) else 0,
                        target_idx,
                        rule["source_field"],
                        rule.get("match_type", "case_insensitive"),
                        rule["match_pattern"],
                        rule["action"],
                        rule.get("target_field"),
                        rule.get("target_value"),
                        rule.get("age_rating"),
                        rule.get("content_rating"),
                        rule.get("age_rating_mode", "max"),
                        rule.get("library_id"),
                        1 if rule.get("stop_on_match", False) else 0,
                        conds_json,
                    ),
                )
                new_ids.append(int(ins.lastrowid))

            ordered = existing_ids[:target_idx] + new_ids + existing_ids[target_idx + 1:]
            await db.executemany(
                "UPDATE metadata_rules SET position = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [(idx, rid) for idx, rid in enumerate(ordered)],
            )

        await self._execute_write_with_retry(_op, "replace_metadata_rule_with_many")
        if not found:
            return None
        return await self.get_metadata_rules(enabled_only=False)

    async def get_book_for_inspection(self, book_id: int) -> Optional[Dict[str, Any]]:
        """Fetches active book details with series and library names for the Metadata Inspector."""
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.book_type,
                       b.page_count, b.raw_json, b.upstream_raw_json, b.age_rating,
                       s.name AS series_name, l.name AS library_name
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                LEFT JOIN libraries l ON l.id = b.library_id
                WHERE b.id = ? AND b.deleted = 0
                """,
                (int(book_id),),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_books_by_series_ids(self, series_ids: Iterable[str]) -> List[Dict[str, Any]]:
        """Fetches active books belonging to the given series IDs in chunked queries."""
        clean_ids = [str(sid) for sid in series_ids if sid]
        if not clean_ids:
            return []
        results: List[Dict[str, Any]] = []
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(clean_ids), 500):
                chunk = clean_ids[i:i + 500]
                placeholders = ", ".join("?" for _ in chunk)
                cur = await db.execute(
                    f"""
                    SELECT id, series_id, library_id, raw_json, age_rating
                    FROM books
                    WHERE deleted = 0 AND series_id IN ({placeholders})
                    ORDER BY series_id ASC, number ASC, id ASC
                    """,
                    chunk,
                )
                results.extend(dict(r) for r in await cur.fetchall())
        return results

    async def reorder_metadata_rules(self, rule_ids: List[int]) -> List[Dict[str, Any]]:
        async def _op(db):
            cur = await db.execute("SELECT id FROM metadata_rules ORDER BY position ASC, id ASC")
            existing_ids = [int(r[0]) for r in await cur.fetchall()]
            ordered: List[int] = []
            seen = set()
            for rid in rule_ids:
                if rid in existing_ids and rid not in seen:
                    seen.add(rid)
                    ordered.append(rid)
            for rid in existing_ids:
                if rid not in seen:
                    seen.add(rid)
                    ordered.append(rid)

            await db.executemany(
                "UPDATE metadata_rules SET position = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [(idx, rid) for idx, rid in enumerate(ordered)],
            )

        await self._execute_write_with_retry(_op, "reorder_metadata_rules")
        return await self.get_metadata_rules(enabled_only=False)

    async def replace_or_append_metadata_rules(
        self,
        rules: List[Dict[str, Any]],
        mode: str = "append",
    ) -> List[Dict[str, Any]]:
        """Atomically imports validated metadata rules either replacing all or appending."""
        if mode not in ("append", "replace"):
            raise ValueError("mode must be 'append' or 'replace'")

        async def _op(db):
            if mode == "replace":
                await db.execute("DELETE FROM metadata_rules")
                start_pos = 0
            else:
                cur = await db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM metadata_rules")
                row = await cur.fetchone()
                start_pos = int(row[0]) if row else 0

            rows_to_insert = []
            for idx, rule in enumerate(rules):
                conds = rule.get("conditions")
                conds_json = json.dumps(conds, separators=(",", ":")) if isinstance(conds, list) and conds else None
                rows_to_insert.append((
                    rule.get("name", ""),
                    1 if rule.get("enabled", True) else 0,
                    start_pos + idx,
                    rule["source_field"],
                    rule.get("match_type", "case_insensitive"),
                    rule["match_pattern"],
                    rule["action"],
                    rule.get("target_field"),
                    rule.get("target_value"),
                    rule.get("age_rating"),
                    rule.get("content_rating"),
                    rule.get("age_rating_mode", "max"),
                    rule.get("library_id"),
                    1 if rule.get("stop_on_match", False) else 0,
                    conds_json,
                ))

            if rows_to_insert:
                await db.executemany(
                    """
                    INSERT INTO metadata_rules (
                        name, enabled, position, source_field, match_type, match_pattern,
                        action, target_field, target_value, age_rating, content_rating,
                        age_rating_mode, library_id, stop_on_match, conditions_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

        await self._execute_write_with_retry(_op, "replace_or_append_metadata_rules")
        return await self.get_metadata_rules(enabled_only=False)

    async def get_all_active_books_for_rules(self) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT b.id, b.series_id, b.library_id, b.name, b.raw_json, b.upstream_raw_json, b.age_rating,
                       s.raw_json AS series_raw_json, s.age_rating AS series_age_rating
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                WHERE b.deleted = 0
                ORDER BY b.series_id ASC, b.number ASC, b.id ASC
                """
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def iter_active_books_for_rules(self, batch_size: int = 500):
        """
        Yields active book dicts in bounded batches without joining series.raw_json
        onto every book row (significantly reducing peak memory on large libraries).
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, series_id, library_id, name, raw_json, upstream_raw_json, age_rating
                FROM books
                WHERE deleted = 0
                ORDER BY series_id ASC, number ASC, id ASC
                """
            )
            try:
                while True:
                    rows = await cursor.fetchmany(batch_size)
                    if not rows:
                        break
                    for r in rows:
                        yield dict(r)
            finally:
                await cursor.close()

    async def get_series_raw_map(self) -> Dict[str, Tuple[Optional[str], Optional[int]]]:
        """Returns {series_id: (raw_json, age_rating)} once per series."""
        async with self.get_db() as db:
            cursor = await db.execute("SELECT id, raw_json, age_rating FROM series")
            rows = await cursor.fetchall()
            return {str(r[0]): (r[1], r[2]) for r in rows}

    async def apply_book_rule_updates_batch_no_rebuild(
        self,
        book_updates: List[Tuple[str, str, Optional[int], int]],
    ) -> None:
        """Flushes a chunk of book rule updates without rebuilding taxonomy tables yet."""
        if not book_updates:
            return

        async def _op(db):
            await db.executemany(
                """
                UPDATE books
                SET raw_json = ?, upstream_raw_json = ?, age_rating = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                book_updates,
            )

        await self._execute_write_with_retry(_op, "apply_book_rule_updates_batch")

    async def apply_book_rule_updates(
        self,
        book_updates: List[Tuple[str, str, Optional[int], int]],
        series_updates: List[Tuple[str, Optional[int], str]],
    ) -> None:
        """
        Applies evaluated raw_json, upstream_raw_json, and age_rating updates to books and series,
        then rebuilds normalized taxonomy link & summary tables.
        """
        async def _op(db):
            chunk_size = 500
            for i in range(0, len(book_updates), chunk_size):
                chunk = book_updates[i : i + chunk_size]
                await db.executemany(
                    """
                    UPDATE books
                    SET raw_json = ?, upstream_raw_json = ?, age_rating = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    chunk,
                )
            for i in range(0, len(series_updates), chunk_size):
                chunk = series_updates[i : i + chunk_size]
                await db.executemany(
                    """
                    UPDATE series
                    SET raw_json = ?, age_rating = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    chunk,
                )
            await self._rebuild_taxonomy_tables_conn(db, from_books_raw=True)

        await self._execute_write_with_retry(_op, "apply_book_rule_updates")

    async def update_book_upstream_raw_json(self, book_id: int, upstream_raw_json: str) -> None:
        async def _op(db):
            await db.execute(
                "UPDATE books SET upstream_raw_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (upstream_raw_json, book_id),
            )

        await self._execute_write_with_retry(_op, "update_book_upstream_raw_json")

    async def get_active_books_by_series_for_rules(self, series_id: str) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.raw_json, b.upstream_raw_json, b.age_rating,
                       s.raw_json AS series_raw_json, s.age_rating AS series_age_rating
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                WHERE b.deleted = 0 AND b.series_id = ?
                ORDER BY b.number ASC, b.id ASC
                """,
                (series_id,),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def get_active_book_by_id_for_rules(self, book_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.raw_json, b.upstream_raw_json, b.age_rating,
                       s.raw_json AS series_raw_json, s.age_rating AS series_age_rating
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                WHERE b.deleted = 0 AND b.id = ?
                """,
                (book_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_series_for_mapping_enqueue(
        self,
        library_id: Optional[int] = None,
        target_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["EXISTS (SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0)"]
        params: List[Any] = []
        if library_id is not None:
            clauses.append("s.library_id = ?")
            params.append(library_id)
        if target_ids:
            ph = ",".join("?" for _ in target_ids)
            clauses.append(f"s.id IN ({ph})")
            params.extend(str(t) for t in target_ids)
        query = f"SELECT s.id, s.library_id, s.name, s.raw_json, s.books_count FROM series s WHERE {' AND '.join(clauses)} ORDER BY s.name ASC"
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(query, params)
            return [dict(r) for r in await cur.fetchall()]

    async def get_books_for_mapping_enqueue(
        self,
        library_id: Optional[int] = None,
        target_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        clauses = ["b.deleted = 0"]
        params: List[Any] = []
        if library_id is not None:
            clauses.append("b.library_id = ?")
            params.append(library_id)
        if target_ids:
            int_ids = [int(t) for t in target_ids if str(t).isdigit()]
            if not int_ids:
                return []
            ph = ",".join("?" for _ in int_ids)
            clauses.append(f"b.id IN ({ph})")
            params.extend(int_ids)
        query = f"""
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.raw_json, s.name AS series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            WHERE {' AND '.join(clauses)}
            ORDER BY s.name ASC, b.number ASC, b.id ASC
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(query, params)
            return [dict(r) for r in await cur.fetchall()]

    @staticmethod
    def _row_to_mapping_item(row: aiosqlite.Row) -> Dict[str, Any]:
        d = dict(row)
        for jcol, out_key, default in (
            ("providers_json", "providers", []),
            ("candidates_json", "candidates", []),
            ("proposed_metadata_json", "proposed_metadata", None),
            ("selected_fields_json", "selected_fields", None),
        ):
            raw_v = d.pop(jcol, None)
            if raw_v:
                try:
                    d[out_key] = json.loads(raw_v)
                except Exception:
                    d[out_key] = default
            else:
                d[out_key] = default
        return d

    async def enqueue_mapping_items(
        self,
        items: List[Dict[str, Any]],
        include_rejected: bool = False,
    ) -> Dict[str, int]:
        queued = 0
        skipped = 0
        if not items:
            return {"queued": 0, "skipped": 0}

        async def _op(db):
            nonlocal queued, skipped
            for item in items:
                ttype = str(item["target_type"])
                tid = str(item["target_id"])
                cur = await db.execute(
                    "SELECT id, status FROM metadata_mapping_queue WHERE target_type = ? AND target_id = ?",
                    (ttype, tid),
                )
                existing = await cur.fetchone()
                prov_json = json.dumps(item.get("providers") or [])
                if existing:
                    ex_id, ex_status = int(existing[0]), str(existing[1])
                    if ex_status in ("pending_fetch", "fetching", "pending_review"):
                        skipped += 1
                        continue
                    if ex_status == "rejected" and not include_rejected:
                        skipped += 1
                        continue
                    await db.execute(
                        """
                        UPDATE metadata_mapping_queue
                        SET library_id = ?, target_name = ?, series_name = ?, volume_number = ?,
                            status = 'pending_fetch', providers_json = ?, error_message = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            int(item.get("library_id") or 1),
                            item["target_name"],
                            item.get("series_name"),
                            item.get("volume_number"),
                            prov_json,
                            ex_id,
                        ),
                    )
                    queued += 1
                else:
                    await db.execute(
                        """
                        INSERT INTO metadata_mapping_queue (
                            target_type, target_id, library_id, target_name, series_name, volume_number,
                            status, providers_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'pending_fetch', ?)
                        """,
                        (
                            ttype,
                            tid,
                            int(item.get("library_id") or 1),
                            item["target_name"],
                            item.get("series_name"),
                            item.get("volume_number"),
                            prov_json,
                        ),
                    )
                    queued += 1

        await self._execute_write_with_retry(_op, "enqueue_mapping_items")
        return {"queued": queued, "skipped": skipped}

    async def get_mapping_queue(
        self,
        status: Optional[str] = None,
        target_type: Optional[str] = None,
        library_id: Optional[int] = None,
        offset: int = 0,
        limit: int = 50,
        provider: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        clauses: List[str] = []
        params: List[Any] = []
        if provider:
            clauses.append("selected_provider = ?")
            params.append(provider)
        if status:
            if status == "pending_fetch":
                clauses.append("status IN ('pending_fetch', 'fetching', 'applying')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type)
        if library_id is not None:
            clauses.append("library_id = ?")
            params.append(library_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            c_cur = await db.execute(f"SELECT COUNT(*) FROM metadata_mapping_queue {where_sql}", params)
            c_row = await c_cur.fetchone()
            total = int(c_row[0]) if c_row else 0

            d_cur = await db.execute(
                f"""
                SELECT * FROM metadata_mapping_queue
                {where_sql}
                ORDER BY updated_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            )
            rows = await d_cur.fetchall()
            return [self._row_to_mapping_item(r) for r in rows], total

    async def get_mapping_provider_stats(self) -> Dict[str, Any]:
        """Counts of applied mappings (series/books) grouped by the provider that supplied them."""
        providers: Dict[str, Dict[str, int]] = {}
        async with self.get_db() as db:
            # Applied series counts from target_provider_links UNION legacy applied queue rows
            cur = await db.execute(
                """
                SELECT provider, COUNT(DISTINCT target_id) FROM (
                    SELECT LOWER(TRIM(provider)) AS provider, target_id
                    FROM target_provider_links
                    WHERE target_type = 'series' AND provider IS NOT NULL AND TRIM(provider) != ''
                    UNION
                    SELECT LOWER(TRIM(selected_provider)) AS provider, target_id
                    FROM metadata_mapping_queue
                    WHERE target_type = 'series' AND status = 'applied'
                      AND selected_provider IS NOT NULL AND TRIM(selected_provider) != ''
                )
                GROUP BY provider
                """
            )
            for prov, cnt in await cur.fetchall():
                entry = providers.setdefault(
                    str(prov),
                    {"series": 0, "books": 0, "pending_series": 0, "pending_books": 0},
                )
                entry["series"] = int(cnt or 0)

            cur = await db.execute(
                """
                SELECT LOWER(TRIM(selected_provider)), target_type, COUNT(*)
                FROM metadata_mapping_queue
                WHERE selected_provider IS NOT NULL AND TRIM(selected_provider) != ''
                  AND status = 'pending_review'
                GROUP BY LOWER(TRIM(selected_provider)), target_type
                """
            )
            for prov, ttype, cnt in await cur.fetchall():
                entry = providers.setdefault(
                    str(prov),
                    {"series": 0, "books": 0, "pending_series": 0, "pending_books": 0},
                )
                key = "pending_series" if ttype == "series" else "pending_books"
                entry[key] += int(cnt or 0)

            # Books covered by a provider: books of series linked to it, individually linked
            # books, legacy applied queue rows, and per-volume BookWalker mappings (distinct per book).
            cur = await db.execute(
                """
                SELECT provider, COUNT(DISTINCT book_id) FROM (
                    SELECT LOWER(TRIM(tpl.provider)) AS provider, b.id AS book_id
                    FROM target_provider_links tpl
                    JOIN books b ON b.series_id = tpl.target_id AND b.deleted = 0
                    WHERE tpl.target_type = 'series' AND tpl.provider IS NOT NULL AND TRIM(tpl.provider) != ''
                    UNION ALL
                    SELECT LOWER(TRIM(tpl.provider)) AS provider, b.id AS book_id
                    FROM target_provider_links tpl
                    JOIN books b ON b.id = CAST(tpl.target_id AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(tpl.target_id) AND b.deleted = 0
                    WHERE tpl.target_type = 'book' AND tpl.provider IS NOT NULL AND TRIM(tpl.provider) != ''
                    UNION ALL
                    SELECT LOWER(TRIM(q.selected_provider)) AS provider, b.id AS book_id
                    FROM metadata_mapping_queue q
                    JOIN books b ON b.series_id = q.target_id AND b.deleted = 0
                    WHERE q.target_type = 'series' AND q.status = 'applied'
                      AND q.selected_provider IS NOT NULL AND TRIM(q.selected_provider) != ''
                    UNION ALL
                    SELECT LOWER(TRIM(q.selected_provider)) AS provider, b.id AS book_id
                    FROM metadata_mapping_queue q
                    JOIN books b ON b.id = CAST(q.target_id AS INTEGER) AND CAST(b.id AS TEXT) = TRIM(q.target_id) AND b.deleted = 0
                    WHERE q.target_type = 'book' AND q.status = 'applied'
                      AND q.selected_provider IS NOT NULL AND TRIM(q.selected_provider) != ''
                    UNION ALL
                    SELECT LOWER(TRIM(m.provider)) AS provider, b.id AS book_id
                    FROM book_provider_mappings m
                    JOIN books b ON b.id = m.book_id AND b.deleted = 0
                )
                GROUP BY provider
                """
            )
            for prov, cnt in await cur.fetchall():
                entry = providers.setdefault(
                    str(prov),
                    {"series": 0, "books": 0, "pending_series": 0, "pending_books": 0},
                )
                entry["books"] = int(cnt or 0)
        rows = [
            {"provider": p, **v, "total": v["series"] + v["books"]}
            for p, v in providers.items()
        ]
        rows.sort(key=lambda r: (-r["total"], r["provider"]))
        return {
            "providers": rows,
            "total_series": sum(r["series"] for r in rows),
            "total_books": sum(r["books"] for r in rows),
        }

    # ---------------- Multi-Provider Links (target_provider_links) ----------------

    @staticmethod
    def _row_to_provider_link(row: Any) -> Dict[str, Any]:
        d = dict(row)
        raw_meta = d.pop("proposed_metadata_json", None)
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                d["proposed_metadata"] = parsed if isinstance(parsed, dict) else None
            except Exception:
                d["proposed_metadata"] = None
        else:
            d["proposed_metadata"] = None
        d["confidence"] = float(d.get("confidence") if d.get("confidence") is not None else 1.0)
        return d

    async def upsert_target_provider_link(
        self,
        target_type: str,
        target_id: str,
        provider: str,
        url: str,
        library_id: int = 1,
        external_id: Optional[str] = None,
        proposed_metadata: Optional[Dict[str, Any]] = None,
        confidence: float = 1.0,
        match_source: str = "manual",
    ) -> Dict[str, Any]:
        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        prov = str(provider).strip().lower()
        clean_url = str(url).strip()
        if ttype not in ("series", "book") or not tid or not prov or not clean_url:
            raise ValueError("Invalid target_provider_link arguments")
        meta_json = json.dumps(proposed_metadata) if isinstance(proposed_metadata, dict) else None

        async def _op(db):
            await db.execute(
                """
                INSERT INTO target_provider_links (
                    target_type, target_id, provider, library_id, external_id,
                    url, proposed_metadata_json, confidence, match_source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_type, target_id, provider) DO UPDATE SET
                    library_id = excluded.library_id,
                    external_id = COALESCE(excluded.external_id, target_provider_links.external_id),
                    url = excluded.url,
                    proposed_metadata_json = COALESCE(excluded.proposed_metadata_json, target_provider_links.proposed_metadata_json),
                    confidence = excluded.confidence,
                    match_source = excluded.match_source,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    ttype,
                    tid,
                    prov,
                    int(library_id or 1),
                    str(external_id) if external_id is not None else None,
                    clean_url,
                    meta_json,
                    float(confidence if confidence is not None else 1.0),
                    str(match_source or "manual"),
                ),
            )

        await self._execute_write_with_retry(_op, "upsert_target_provider_link")
        links = await self.get_target_provider_links(ttype, tid)
        for lnk in links:
            if lnk["provider"] == prov:
                return lnk
        return {
            "target_type": ttype,
            "target_id": tid,
            "provider": prov,
            "library_id": int(library_id or 1),
            "external_id": external_id,
            "url": clean_url,
            "proposed_metadata": proposed_metadata,
            "confidence": float(confidence if confidence is not None else 1.0),
            "match_source": str(match_source or "manual"),
        }

    async def get_target_provider_links(self, target_type: str, target_id: str) -> List[Dict[str, Any]]:
        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT * FROM target_provider_links
                WHERE target_type = ? AND target_id = ?
                ORDER BY created_at ASC, provider ASC
                """,
                (ttype, tid),
            )
            rows = await cur.fetchall()
            return [self._row_to_provider_link(r) for r in rows]

    async def get_target_provider_links_batch(
        self,
        target_type: str,
        target_ids: List[str],
        include_metadata: bool = False,
    ) -> Dict[str, List[Dict[str, Any]]]:
        result: Dict[str, List[Dict[str, Any]]] = {}
        if not target_ids:
            return result
        ttype = str(target_type).strip().lower()
        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in target_ids if str(tid).strip()))
        cols = (
            "*"
            if include_metadata
            else "target_type, target_id, provider, library_id, external_id, url, confidence, match_source, created_at, updated_at"
        )
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(clean_ids), 500):
                chunk = clean_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                cur = await db.execute(
                    f"""
                    SELECT {cols}
                    FROM target_provider_links
                    WHERE target_type = ? AND target_id IN ({ph})
                    ORDER BY created_at ASC, provider ASC
                    """,
                    [ttype] + chunk,
                )
                for row in await cur.fetchall():
                    item = self._row_to_provider_link(row) if include_metadata else dict(row)
                    result.setdefault(str(item["target_id"]), []).append(item)
        return result

    async def get_books_with_provider_weblink_candidates(
        self,
        provider: str,
        host_patterns: List[str],
        book_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        prov = str(provider or "").strip().lower()
        clean_patterns = list(dict.fromkeys(str(p).strip() for p in (host_patterns or []) if str(p).strip()))
        if not prov or not clean_patterns:
            return []
        like_clauses = " OR ".join("b.raw_json LIKE ?" for _ in clean_patterns)
        params: List[Any] = [f"%{p}%" for p in clean_patterns] + [prov]
        where_parts = [
            "b.deleted = 0",
            f"({like_clauses})",
            "NOT EXISTS (SELECT 1 FROM target_provider_links tpl WHERE tpl.target_type = 'book' AND tpl.target_id = CAST(b.id AS TEXT) AND tpl.provider = ?)",
        ]
        if book_ids is not None:
            clean_ids = [int(bid) for bid in book_ids]
            if not clean_ids:
                return []
            ph = ",".join("?" for _ in clean_ids)
            where_parts.append(f"b.id IN ({ph})")
            params.extend(clean_ids)

        sql = f"""
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.raw_json, s.name AS series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY b.id ASC
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_books_with_koakuma_weblink_candidates(
        self,
        host_patterns: List[str],
        book_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        return await self.get_books_with_provider_weblink_candidates(
            "koakuma", host_patterns, book_ids=book_ids
        )

    async def get_books_with_isbn_candidates(
        self,
        providers: List[str],
        library_id: Optional[int] = None,
        book_ids: Optional[List[int]] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        clean_provs = list(dict.fromkeys(str(p or "").strip().lower() for p in (providers or []) if str(p or "").strip()))
        where_parts = [
            "b.deleted = 0",
            "(b.raw_json LIKE '%isbn13%' OR b.raw_json LIKE '%isbn10%' OR b.raw_json LIKE '%\"isbn\"%')",
        ]
        params: List[Any] = []
        if clean_provs:
            ph = ",".join("?" for _ in clean_provs)
            where_parts.append(
                f"NOT EXISTS (SELECT 1 FROM target_provider_links tpl "
                f"WHERE tpl.target_type = 'book' AND tpl.target_id = CAST(b.id AS TEXT) "
                f"AND tpl.provider IN ({ph}))"
            )
            params.extend(clean_provs)
        if library_id is not None:
            where_parts.append("b.library_id = ?")
            params.append(int(library_id))
        if book_ids is not None:
            clean_ids = [int(bid) for bid in book_ids]
            if not clean_ids:
                return []
            ph_ids = ",".join("?" for _ in clean_ids)
            where_parts.append(f"b.id IN ({ph_ids})")
            params.extend(clean_ids)
        params.append(max(1, min(1000, int(limit or 200))))

        sql = f"""
            SELECT b.id, b.series_id, b.library_id, b.name, b.number, b.raw_json, s.name AS series_name
            FROM books b
            LEFT JOIN series s ON s.id = b.series_id
            WHERE {' AND '.join(where_parts)}
            ORDER BY b.id ASC
            LIMIT ?
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_target_provider_links_by_provider(
        self,
        provider: str,
        target_type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        prov = str(provider).strip().lower()
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if target_type:
                cur = await db.execute(
                    """
                    SELECT * FROM target_provider_links
                    WHERE provider = ? AND target_type = ?
                    ORDER BY target_id ASC
                    """,
                    (prov, str(target_type).strip().lower()),
                )
            else:
                cur = await db.execute(
                    """
                    SELECT * FROM target_provider_links
                    WHERE provider = ?
                    ORDER BY target_type ASC, target_id ASC
                    """,
                    (prov,),
                )
            rows = await cur.fetchall()
            return [self._row_to_provider_link(r) for r in rows]

    async def delete_target_provider_link(self, target_type: str, target_id: str, provider: str) -> bool:
        ttype = str(target_type).strip().lower()
        tid = str(target_id).strip()
        prov = str(provider).strip().lower()
        deleted = 0

        async def _op(db):
            nonlocal deleted
            cur = await db.execute(
                "DELETE FROM target_provider_links WHERE target_type = ? AND target_id = ? AND provider = ?",
                (ttype, tid, prov),
            )
            deleted = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, "delete_target_provider_link")
        return deleted > 0

    async def delete_book_provider_mappings_for_series(self, series_id: str, provider: str = "bookwalker") -> int:
        prov = str(provider).strip().lower()
        deleted = 0

        async def _op(db):
            nonlocal deleted
            cur = await db.execute(
                """
                DELETE FROM book_provider_mappings
                WHERE provider = ?
                  AND book_id IN (SELECT id FROM books WHERE series_id = ?)
                """,
                (prov, str(series_id)),
            )
            deleted = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, "delete_book_provider_mappings_for_series")
        return deleted

    async def delete_missing_books_for_series(self, series_id: str, provider: str = "bookwalker") -> int:
        prov = str(provider).strip().lower()
        deleted = 0

        async def _op(db):
            nonlocal deleted
            cur = await db.execute(
                "DELETE FROM missing_series_books WHERE series_id = ? AND provider = ?",
                (str(series_id), prov),
            )
            deleted = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, "delete_missing_books_for_series")
        return deleted

    async def get_book_provider_mappings_batch(self, book_ids: List[int]) -> Dict[int, List[Dict[str, Any]]]:
        out: Dict[int, List[Dict[str, Any]]] = {}
        if not book_ids:
            return out
        unique_ids = list(dict.fromkeys(int(b) for b in book_ids))
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(unique_ids), 500):
                chunk = unique_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                cur = await db.execute(
                    f"SELECT book_id, provider, url, updated_at FROM book_provider_mappings WHERE book_id IN ({ph}) ORDER BY provider ASC",
                    chunk,
                )
                for r in await cur.fetchall():
                    out.setdefault(int(r["book_id"]), []).append(dict(r))
        return out

    async def get_mapping_queue_counts(self) -> Dict[str, int]:
        counts = {
            "pending_fetch": 0,
            "fetching": 0,
            "applying": 0,
            "pending_review": 0,
            "no_match": 0,
            "applied": 0,
            "rejected": 0,
            "error": 0,
            "total": 0,
        }
        async with self.get_db() as db:
            cur = await db.execute("SELECT status, COUNT(*) FROM metadata_mapping_queue GROUP BY status")
            for st, cnt in await cur.fetchall():
                key = str(st or "")
                val = int(cnt or 0)
                if key in counts:
                    counts[key] = val
                counts["total"] += val
        return counts

    async def get_mapping_queue_item(self, queue_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM metadata_mapping_queue WHERE id = ?", (queue_id,))
            row = await cur.fetchone()
            return self._row_to_mapping_item(row) if row else None

    async def get_mapping_queue_item_by_target(self, target_type: str, target_id: str) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM metadata_mapping_queue WHERE target_type = ? AND target_id = ?",
                (str(target_type).strip().lower(), str(target_id).strip()),
            )
            row = await cur.fetchone()
            return self._row_to_mapping_item(row) if row else None

    async def get_next_pending_mapping_item(self) -> Optional[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT * FROM metadata_mapping_queue WHERE status = 'pending_fetch' ORDER BY id ASC LIMIT 1"
            )
            row = await cur.fetchone()
            return self._row_to_mapping_item(row) if row else None

    async def update_mapping_queue_item(self, queue_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        updated: Optional[Dict[str, Any]] = None
        scalar_keys = (
            "target_name", "series_name", "volume_number", "status", "selected_provider",
            "selected_external_id", "selected_url", "confidence", "merge_mode", "error_message",
        )
        json_map = {
            "providers": "providers_json",
            "candidates": "candidates_json",
            "proposed_metadata": "proposed_metadata_json",
            "selected_fields": "selected_fields_json",
        }

        async def _op(db):
            nonlocal updated
            set_clauses: List[str] = []
            params: List[Any] = []
            for k in scalar_keys:
                if k in updates:
                    set_clauses.append(f"{k} = ?")
                    params.append(updates[k])
            for k, col in json_map.items():
                if k in updates:
                    val = updates[k]
                    set_clauses.append(f"{col} = ?")
                    params.append(json.dumps(val) if val is not None else None)
            if set_clauses:
                set_clauses.append("updated_at = CURRENT_TIMESTAMP")
                params.append(queue_id)
                await db.execute(
                    f"UPDATE metadata_mapping_queue SET {', '.join(set_clauses)} WHERE id = ?",
                    params,
                )
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM metadata_mapping_queue WHERE id = ?", (queue_id,))
            row = await cur.fetchone()
            updated = self._row_to_mapping_item(row) if row else None

        await self._execute_write_with_retry(_op, "update_mapping_queue_item")
        return updated

    async def delete_mapping_queue_item(self, queue_id: int) -> bool:
        deleted = False

        async def _op(db):
            nonlocal deleted
            cur = await db.execute("DELETE FROM metadata_mapping_queue WHERE id = ?", (queue_id,))
            deleted = (cur.rowcount or 0) > 0

        await self._execute_write_with_retry(_op, "delete_mapping_queue_item")
        return deleted

    async def clear_mapping_queue(self, status: Optional[str] = None) -> int:
        cleared = 0

        async def _op(db):
            nonlocal cleared
            if status == "pending_fetch":
                cur = await db.execute("DELETE FROM metadata_mapping_queue WHERE status IN ('pending_fetch', 'fetching')")
            elif status:
                cur = await db.execute("DELETE FROM metadata_mapping_queue WHERE status = ?", (status,))
            else:
                cur = await db.execute("DELETE FROM metadata_mapping_queue")
            cleared = cur.rowcount or 0

        await self._execute_write_with_retry(_op, "clear_mapping_queue")
        return cleared

    async def get_mapping_queue_items_by_status(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            if status == "pending_fetch":
                cur = await db.execute(
                    "SELECT * FROM metadata_mapping_queue WHERE status IN ('pending_fetch', 'fetching') ORDER BY id ASC"
                )
            elif status:
                cur = await db.execute(
                    "SELECT * FROM metadata_mapping_queue WHERE status = ? ORDER BY id ASC",
                    (status,),
                )
            else:
                cur = await db.execute("SELECT * FROM metadata_mapping_queue ORDER BY id ASC")
            rows = await cur.fetchall()
            return [self._row_to_mapping_item(r) for r in rows]

    async def requeue_mapping_items(self, queue_ids: List[int]) -> int:
        clean_ids = [int(qid) for qid in queue_ids if qid is not None]
        if not clean_ids:
            return 0
        updated = 0

        async def _op(db):
            nonlocal updated
            placeholders = ",".join("?" for _ in clean_ids)
            cur = await db.execute(
                f"""
                UPDATE metadata_mapping_queue
                SET status = 'pending_fetch', error_message = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({placeholders})
                """,
                clean_ids,
            )
            updated = cur.rowcount or 0

        await self._execute_write_with_retry(_op, "requeue_mapping_items")
        return updated

    async def reset_stale_fetching_mapping_items(self) -> int:
        reset_cnt = 0

        async def _op(db):
            nonlocal reset_cnt
            cur1 = await db.execute(
                "UPDATE metadata_mapping_queue SET status = 'pending_fetch', updated_at = CURRENT_TIMESTAMP WHERE status = 'fetching'"
            )
            cur2 = await db.execute(
                "UPDATE metadata_mapping_queue SET status = 'pending_review', updated_at = CURRENT_TIMESTAMP WHERE status = 'applying'"
            )
            reset_cnt = (cur1.rowcount or 0) + (cur2.rowcount or 0)

        await self._execute_write_with_retry(_op, "reset_stale_fetching_mapping_items")
        return reset_cnt

    async def get_catalog_for_manual_match(
        self,
        target_type: str = "book",
        library_id: Optional[int] = None,
        language: Optional[str] = None,
        publisher: Optional[str] = None,
        search: Optional[str] = None,
        missing_only: bool = False,
        unmapped_only: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> Tuple[List[Dict[str, Any]], int]:
        from app.services.mapper import (
            extract_authors_data,
            extract_genres,
            extract_language,
            extract_publisher,
            extract_summary,
            extract_tags,
            parse_raw_json,
        )

        is_series = target_type == "series"
        clauses: List[str] = []
        params: List[Any] = []
        lang_clean = language.strip() if isinstance(language, str) else ""
        pub_clean = publisher.strip() if isinstance(publisher, str) else ""

        if is_series:
            clauses.append("EXISTS (SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0)")
            if library_id is not None:
                clauses.append("s.library_id = ?")
                params.append(library_id)
            if lang_clean:
                if lang_clean == "__none__":
                    clauses.append(
                        "("
                        "COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.language')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.metadata.language')), ''), '') = '' "
                        "AND NOT EXISTS (SELECT 1 FROM books b2 JOIN book_languages bl ON bl.book_id = b2.id WHERE b2.series_id = s.id AND b2.deleted = 0)"
                        ")"
                    )
                else:
                    clauses.append(
                        "("
                        "EXISTS (SELECT 1 FROM books b2 JOIN book_languages bl ON bl.book_id = b2.id WHERE b2.series_id = s.id AND b2.deleted = 0 AND LOWER(bl.name) = LOWER(?)) "
                        "OR LOWER(COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.language')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.metadata.language')), ''), '')) = LOWER(?)"
                        ")"
                    )
                    params.extend([lang_clean, lang_clean])
            if pub_clean:
                if pub_clean == "__none__":
                    clauses.append(
                        "("
                        "COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.publisher')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.metadata.publisher')), ''), '') = '' "
                        "AND NOT EXISTS (SELECT 1 FROM books b2 JOIN book_publishers bp ON bp.book_id = b2.id WHERE b2.series_id = s.id AND b2.deleted = 0)"
                        ")"
                    )
                else:
                    clauses.append(
                        "("
                        "EXISTS (SELECT 1 FROM books b2 JOIN book_publishers bp ON bp.book_id = b2.id WHERE b2.series_id = s.id AND b2.deleted = 0 AND LOWER(bp.name) = LOWER(?)) "
                        "OR LOWER(COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.publisher')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(s.raw_json, '{}')) THEN s.raw_json ELSE '{}' END, '$.metadata.publisher')), ''), '')) = LOWER(?)"
                        ")"
                    )
                    params.extend([pub_clean, pub_clean])
            if search and search.strip():
                clauses.append("s.name LIKE ?")
                params.append(f"%{search.strip()}%")
            if unmapped_only:
                clauses.append(
                    "("
                    "(mq.status IS NULL OR mq.status NOT IN ('pending_review', 'applied')) "
                    "AND NOT EXISTS (SELECT 1 FROM target_provider_links tpl WHERE tpl.target_type = 'series' AND tpl.target_id = s.id)"
                    ")"
                )
            if missing_only:
                clauses.append(
                    "("
                    "NOT json_valid(COALESCE(s.raw_json, '{}')) OR "
                    "COALESCE("
                    "NULLIF(TRIM(json_extract(s.raw_json, '$.summary')), ''), "
                    "NULLIF(TRIM(json_extract(s.raw_json, '$.metadata.summary')), ''), "
                    "NULLIF(TRIM(json_extract(s.raw_json, '$.description')), ''), "
                    "''"
                    ") = '' OR "
                    "(COALESCE(json_array_length(s.raw_json, '$.tags'), 0) = 0 "
                    "AND COALESCE(json_array_length(s.raw_json, '$.genres'), 0) = 0)"
                    ")"
                )
            where_sql = f"WHERE {' AND '.join(clauses)}"
            from_sql = """
                FROM series s
                LEFT JOIN libraries l ON l.id = s.library_id
                LEFT JOIN metadata_mapping_queue mq
                    ON mq.target_type = 'series' AND mq.target_id = s.id
            """
            count_q = f"SELECT COUNT(*) {from_sql} {where_sql}"
            data_q = f"""
                SELECT
                    s.id AS target_id,
                    s.library_id AS library_id,
                    COALESCE(l.name, '') AS library_name,
                    s.name AS title,
                    s.id AS series_id,
                    s.name AS series_name,
                    NULL AS volume_number,
                    COALESCE(s.books_count, 0) AS books_count,
                    s.raw_json AS raw_json,
                    mq.id AS queue_id,
                    mq.status AS queue_status,
                    mq.selected_provider AS selected_provider,
                    mq.selected_url AS selected_url,
                    mq.confidence AS confidence,
                    mq.error_message AS error_message
                {from_sql}
                {where_sql}
                ORDER BY s.name COLLATE NOCASE ASC, s.id ASC
                LIMIT ? OFFSET ?
            """
        else:
            clauses.append("b.deleted = 0")
            if library_id is not None:
                clauses.append("b.library_id = ?")
                params.append(library_id)
            if lang_clean:
                if lang_clean == "__none__":
                    clauses.append(
                        "("
                        "COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.metadata.language')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.language')), ''), '') = '' "
                        "AND NOT EXISTS (SELECT 1 FROM book_languages bl WHERE bl.book_id = b.id)"
                        ")"
                    )
                else:
                    clauses.append(
                        "("
                        "EXISTS (SELECT 1 FROM book_languages bl WHERE bl.book_id = b.id AND LOWER(bl.name) = LOWER(?)) "
                        "OR LOWER(COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.metadata.language')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.language')), ''), '')) = LOWER(?)"
                        ")"
                    )
                    params.extend([lang_clean, lang_clean])
            if pub_clean:
                if pub_clean == "__none__":
                    clauses.append(
                        "("
                        "COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.metadata.publisher')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.publisher')), ''), '') = '' "
                        "AND NOT EXISTS (SELECT 1 FROM book_publishers bp WHERE bp.book_id = b.id)"
                        ")"
                    )
                else:
                    clauses.append(
                        "("
                        "EXISTS (SELECT 1 FROM book_publishers bp WHERE bp.book_id = b.id AND LOWER(bp.name) = LOWER(?)) "
                        "OR LOWER(COALESCE(NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.metadata.publisher')), ''), "
                        "NULLIF(TRIM(json_extract(CASE WHEN json_valid(COALESCE(b.raw_json, '{}')) THEN b.raw_json ELSE '{}' END, '$.publisher')), ''), '')) = LOWER(?)"
                        ")"
                    )
                    params.extend([pub_clean, pub_clean])
            if search and search.strip():
                like = f"%{search.strip()}%"
                clauses.append("(b.name LIKE ? OR COALESCE(s.name, '') LIKE ?)")
                params.extend([like, like])
            if unmapped_only:
                clauses.append(
                    "("
                    "(mq.status IS NULL OR mq.status NOT IN ('pending_review', 'applied')) "
                    "AND COALESCE(NULLIF(TRIM(bpm.url), ''), '') = '' "
                    "AND NOT EXISTS (SELECT 1 FROM target_provider_links tpl WHERE tpl.target_type = 'book' AND tpl.target_id = CAST(b.id AS TEXT))"
                    ")"
                )
            if missing_only:
                clauses.append(
                    "("
                    "NOT json_valid(COALESCE(b.raw_json, '{}')) OR "
                    "COALESCE("
                    "NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.description')), ''), "
                    "NULLIF(TRIM(json_extract(b.raw_json, '$.description')), ''), "
                    "''"
                    ") = '' OR "
                    "(NOT EXISTS (SELECT 1 FROM book_tags bt WHERE bt.book_id = b.id) "
                    "AND NOT EXISTS (SELECT 1 FROM book_genres bg WHERE bg.book_id = b.id))"
                    ")"
                )
            where_sql = f"WHERE {' AND '.join(clauses)}"
            from_sql = """
                FROM books b
                LEFT JOIN series s ON s.id = b.series_id
                LEFT JOIN libraries l ON l.id = b.library_id
                LEFT JOIN metadata_mapping_queue mq
                    ON mq.target_type = 'book' AND mq.target_id = CAST(b.id AS TEXT)
                LEFT JOIN book_provider_mappings bpm
                    ON bpm.book_id = b.id AND bpm.provider = 'bookwalker'
                LEFT JOIN metadata_mapping_queue smq
                    ON smq.target_type = 'series'
                   AND smq.target_id = b.series_id
                   AND smq.selected_provider = 'bookwalker'
                   AND smq.status IN ('applied', 'pending_review')
            """
            count_q = f"SELECT COUNT(*) {from_sql} {where_sql}"
            data_q = f"""
                SELECT
                    CAST(b.id AS TEXT) AS target_id,
                    b.library_id AS library_id,
                    COALESCE(l.name, '') AS library_name,
                    b.name AS title,
                    b.series_id AS series_id,
                    COALESCE(s.name, '') AS series_name,
                    b.number AS volume_number,
                    COALESCE(s.books_count, 0) AS books_count,
                    b.raw_json AS raw_json,
                    mq.id AS queue_id,
                    mq.status AS queue_status,
                    mq.selected_provider AS selected_provider,
                    mq.selected_url AS selected_url,
                    mq.confidence AS confidence,
                    mq.error_message AS error_message,
                    bpm.provider AS bpm_provider,
                    bpm.url AS bpm_url,
                    smq.id AS series_queue_id,
                    smq.status AS series_queue_status
                {from_sql}
                {where_sql}
                ORDER BY COALESCE(s.name, b.name) COLLATE NOCASE ASC, b.number ASC, b.id ASC
                LIMIT ? OFFSET ?
            """

        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            c_cur = await db.execute(count_q, params)
            c_row = await c_cur.fetchone()
            total = int(c_row[0]) if c_row else 0

            d_cur = await db.execute(data_q, params + [limit, offset])
            rows = await d_cur.fetchall()

        target_ids_page = [str(r["target_id"]) for r in rows]
        links_map = await self.get_target_provider_links_batch(
            "series" if is_series else "book",
            target_ids_page,
            include_metadata=False,
        )

        results: List[Dict[str, Any]] = []
        for r in rows:
            raw = parse_raw_json(r["raw_json"])
            author_names = [a["name"] for a in extract_authors_data(raw) if a.get("name")][:4]
            tags = extract_tags(raw)
            genres = extract_genres(raw)
            summary = extract_summary(raw)

            tid_str = str(r["target_id"])
            queue_id = r["queue_id"]
            queue_status = r["queue_status"]
            selected_provider = r["selected_provider"]
            selected_url = r["selected_url"]
            confidence = r["confidence"]
            error_message = r["error_message"]
            mapped_via_series = False

            linked_providers: List[Dict[str, Any]] = [
                {
                    "provider": lnk["provider"],
                    "url": lnk["url"],
                    "external_id": lnk.get("external_id"),
                    "confidence": float(lnk.get("confidence") or 1.0),
                    "match_source": lnk.get("match_source") or "manual",
                    "updated_at": lnk.get("updated_at"),
                }
                for lnk in links_map.get(tid_str, [])
            ]
            linked_prov_set = {lp["provider"] for lp in linked_providers}

            if not is_series:
                direct_wins = (
                    queue_id is not None
                    and (
                        bool(str(selected_url or "").strip())
                        or queue_status in ("fetching", "applying", "error", "rejected")
                    )
                )
                bpm_url = str(r["bpm_url"] or "").strip()
                bpm_prov = str(r["bpm_provider"] or "bookwalker").strip().lower()
                if bpm_url and bpm_prov not in linked_prov_set:
                    linked_providers.append(
                        {
                            "provider": bpm_prov,
                            "url": bpm_url,
                            "external_id": None,
                            "confidence": 1.0,
                            "match_source": "bookwalker_series",
                            "updated_at": None,
                        }
                    )
                    linked_prov_set.add(bpm_prov)
                if not direct_wins and bpm_url:
                    queue_id = r["series_queue_id"]
                    queue_status = r["series_queue_status"] or "applied"
                    selected_provider = r["bpm_provider"] or "bookwalker"
                    selected_url = bpm_url
                    confidence = 1.0
                    error_message = None
                    mapped_via_series = True

            if not selected_provider and linked_providers:
                selected_provider = linked_providers[0]["provider"]
                selected_url = linked_providers[0]["url"]
                if not queue_status:
                    queue_status = "applied"

            results.append({
                "target_type": "series" if is_series else "book",
                "target_id": tid_str,
                "library_id": int(r["library_id"] or 1),
                "library_name": r["library_name"] or "",
                "title": r["title"] or "",
                "series_id": str(r["series_id"] or ""),
                "series_name": r["series_name"] or "",
                "volume_number": r["volume_number"],
                "books_count": int(r["books_count"] or 0),
                "authors": author_names,
                "publisher": extract_publisher(raw),
                "language": extract_language(raw),
                "tags_count": len(tags),
                "genres_count": len(genres),
                "genres": genres[:8],
                "has_description": bool(summary),
                "queue_id": queue_id,
                "queue_status": queue_status,
                "selected_provider": selected_provider,
                "selected_url": selected_url,
                "confidence": confidence,
                "error_message": error_message,
                "mapped_via_series": mapped_via_series,
                "linked_providers": linked_providers,
            })
        return results, total

    async def upsert_manual_mapping_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        ttype = str(item["target_type"])
        tid = str(item["target_id"])
        prov_json = json.dumps(item.get("providers") or [])
        queue_id: Optional[int] = None

        async def _op(db):
            nonlocal queue_id
            cur = await db.execute(
                "SELECT id FROM metadata_mapping_queue WHERE target_type = ? AND target_id = ?",
                (ttype, tid),
            )
            existing = await cur.fetchone()
            if existing:
                queue_id = int(existing[0])
                await db.execute(
                    """
                    UPDATE metadata_mapping_queue
                    SET library_id = ?,
                        target_name = ?,
                        series_name = ?,
                        volume_number = ?,
                        status = 'pending_fetch',
                        providers_json = ?,
                        error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        int(item.get("library_id") or 1),
                        item["target_name"],
                        item.get("series_name"),
                        item.get("volume_number"),
                        prov_json,
                        queue_id,
                    ),
                )
            else:
                ins = await db.execute(
                    """
                    INSERT INTO metadata_mapping_queue (
                        target_type, target_id, library_id, target_name, series_name, volume_number,
                        status, providers_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'pending_fetch', ?)
                    """,
                    (
                        ttype,
                        tid,
                        int(item.get("library_id") or 1),
                        item["target_name"],
                        item.get("series_name"),
                        item.get("volume_number"),
                        prov_json,
                    ),
                )
                queue_id = int(ins.lastrowid)

        await self._execute_write_with_retry(_op, "upsert_manual_mapping_item")
        result = await self.get_mapping_queue_item(int(queue_id))
        if not result:
            raise RuntimeError("Failed to read manual mapping queue item after upsert")
        return result

    async def sync_missing_books_for_series(
        self,
        series_id: str,
        library_id: int,
        series_name: str,
        provider: str,
        series_url: str,
        missing_entries: List[Dict[str, Any]],
    ) -> int:
        sid = str(series_id)
        prov = str(provider or "bookwalker").strip().lower()
        active_count = 0

        async def _op(db):
            nonlocal active_count
            keep_ids: List[str] = []
            for entry in missing_entries:
                ext_id = str(entry.get("external_id") or "").strip()
                url = str(entry.get("url") or "").strip()
                if not ext_id or not url:
                    continue
                keep_ids.append(ext_id)
                kind = str(entry.get("kind") or "volume").strip().lower()
                if kind not in ("volume", "chapter"):
                    kind = "volume"
                await db.execute(
                    """
                    INSERT INTO missing_series_books (
                        series_id, library_id, series_name, provider, series_url,
                        external_id, kind, title, number, url, published_date, isbn
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(series_id, provider, external_id) DO UPDATE SET
                        library_id = excluded.library_id,
                        series_name = excluded.series_name,
                        series_url = excluded.series_url,
                        kind = excluded.kind,
                        title = excluded.title,
                        number = excluded.number,
                        url = excluded.url,
                        published_date = excluded.published_date,
                        isbn = excluded.isbn,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        sid,
                        int(library_id or 1),
                        str(series_name or sid),
                        prov,
                        str(series_url or ""),
                        ext_id,
                        kind,
                        str(entry.get("label") or entry.get("title") or ext_id),
                        entry.get("number"),
                        url,
                        str(entry.get("published_date") or "")[:10] or None,
                        str(entry.get("isbn") or "").strip() or None,
                    ),
                )

            if keep_ids:
                ph = ",".join("?" for _ in keep_ids)
                await db.execute(
                    f"""
                    DELETE FROM missing_series_books
                    WHERE series_id = ? AND provider = ? AND external_id NOT IN ({ph})
                    """,
                    [sid, prov, *keep_ids],
                )
            else:
                await db.execute(
                    "DELETE FROM missing_series_books WHERE series_id = ? AND provider = ?",
                    (sid, prov),
                )

            cur = await db.execute(
                """
                SELECT COUNT(*) FROM missing_series_books
                WHERE series_id = ? AND provider = ? AND dismissed = 0
                """,
                (sid, prov),
            )
            row = await cur.fetchone()
            active_count = int(row[0]) if row and row[0] else 0

        await self._execute_write_with_retry(_op, "sync_missing_books_for_series")
        return active_count

    async def get_missing_series_books_count(self) -> int:
        async with self.get_db() as db:
            cur = await db.execute(
                """
                SELECT COUNT(DISTINCT
                    COALESCE(
                        NULLIF(
                            LOWER(RTRIM(TRIM(
                                CASE
                                    WHEN INSTR(COALESCE(m.series_url, ''), '?') > 0
                                        THEN SUBSTR(m.series_url, 1, INSTR(m.series_url, '?') - 1)
                                    ELSE COALESCE(m.series_url, '')
                                END
                            ), '/')),
                            ''
                        ),
                        NULLIF('name:' || LOWER(TRIM(COALESCE(m.series_name, ''))), 'name:'),
                        'id:' || m.series_id
                    ) || '|' || m.provider || '|' || m.external_id
                )
                FROM missing_series_books m
                WHERE m.dismissed = 0
                  AND EXISTS (SELECT 1 FROM books b WHERE b.series_id = m.series_id AND b.deleted = 0)
                """
            )
            row = await cur.fetchone()
            return int(row[0]) if row and row[0] else 0

    async def get_missing_series_books_grouped(
        self,
        library_id: Optional[int] = None,
        search: Optional[str] = None,
        kind: Optional[str] = None,
        include_dismissed: bool = False,
        offset: int = 0,
        limit: int = 25,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int]:
        """
        Returns missing books grouped by series (merging local series that share the same
        normalized provider `series_url`, or normalized `series_name` when URL is absent)
        and deduplicated by `(provider, external_id)`.
        Paginates by series group so a series is never split across pages.
        Returns `(paged_groups, paged_items, total_items, total_series)`.
        """
        clauses: List[str] = [
            "EXISTS (SELECT 1 FROM books b WHERE b.series_id = m.series_id AND b.deleted = 0)"
        ]
        params: List[Any] = []
        if not include_dismissed:
            clauses.append("m.dismissed = 0")
        if library_id is not None:
            clauses.append("m.library_id = ?")
            params.append(int(library_id))
        if kind in ("volume", "chapter"):
            clauses.append("m.kind = ?")
            params.append(kind)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(m.series_name LIKE ? OR m.title LIKE ?)")
            params.extend([like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        query = f"""
            SELECT m.*, COALESCE(l.name, '') AS library_name
            FROM missing_series_books m
            LEFT JOIN libraries l ON l.id = m.library_id
            {where_sql}
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(query, params)).fetchall()

        groups_map: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            raw_surl = str(d.get("series_url") or "").strip()
            norm_surl = raw_surl.split("?")[0].rstrip("/").lower() if raw_surl else ""
            raw_sname = str(d.get("series_name") or "").strip()
            sid = str(d.get("series_id") or "")
            if norm_surl:
                gkey = norm_surl
            elif raw_sname:
                gkey = f"name:{raw_sname.lower()}"
            else:
                gkey = f"id:{sid}"

            grp = groups_map.get(gkey)
            if grp is None:
                grp = {
                    "group_key": gkey,
                    "series_name": raw_sname or sid,
                    "series_ids": [],
                    "_series_ids_set": set(),
                    "library_names": [],
                    "_library_names_set": set(),
                    "provider": str(d.get("provider") or "bookwalker"),
                    "series_url": raw_surl,
                    "_items_by_ext": {},
                }
                groups_map[gkey] = grp

            if sid and sid not in grp["_series_ids_set"]:
                grp["_series_ids_set"].add(sid)
                grp["series_ids"].append(sid)

            lib_name = str(d.get("library_name") or "").strip()
            if lib_name and lib_name not in grp["_library_names_set"]:
                grp["_library_names_set"].add(lib_name)
                grp["library_names"].append(lib_name)

            if not grp["series_url"] and raw_surl:
                grp["series_url"] = raw_surl
            if raw_sname and (not grp["series_name"] or grp["series_name"] == sid):
                grp["series_name"] = raw_sname

            prov = str(d.get("provider") or "bookwalker")
            ext_id = str(d.get("external_id") or "")
            item_key = (prov, ext_id)
            row_id = int(d["id"])
            row_dismissed = bool(d.get("dismissed"))

            existing = grp["_items_by_ext"].get(item_key)
            if existing is None:
                grp["_items_by_ext"][item_key] = {
                    **d,
                    "id": row_id,
                    "ids": [row_id],
                    "dismissed": row_dismissed,
                    "_library_names_set": {lib_name} if lib_name else set(),
                    "library_names": [lib_name] if lib_name else [],
                }
            else:
                if row_id not in existing["ids"]:
                    existing["ids"].append(row_id)
                existing["dismissed"] = existing["dismissed"] and row_dismissed
                if not existing.get("published_date") and d.get("published_date"):
                    existing["published_date"] = d["published_date"]
                if not existing.get("isbn") and d.get("isbn"):
                    existing["isbn"] = d["isbn"]
                if not existing.get("url") and d.get("url"):
                    existing["url"] = d["url"]
                if existing.get("number") is None and d.get("number") is not None:
                    existing["number"] = d["number"]
                if lib_name and lib_name not in existing["_library_names_set"]:
                    existing["_library_names_set"].add(lib_name)
                    existing["library_names"].append(lib_name)

        all_groups: List[Dict[str, Any]] = []
        for grp in groups_map.values():
            raw_items = list(grp["_items_by_ext"].values())
            for it in raw_items:
                it.pop("_library_names_set", None)
                it["ids"].sort()
                it["id"] = it["ids"][0]
            raw_items.sort(
                key=lambda it: (
                    0 if str(it.get("kind") or "volume").lower() == "volume" else 1,
                    float(it["number"]) if it.get("number") is not None else 999999.0,
                    str(it.get("title") or "").lower(),
                )
            )
            active_count = sum(1 for it in raw_items if not it["dismissed"])
            dismissed_count = len(raw_items) - active_count
            volume_count = sum(1 for it in raw_items if str(it.get("kind") or "volume").lower() == "volume")
            chapter_count = len(raw_items) - volume_count
            all_groups.append({
                "group_key": grp["group_key"],
                "series_name": grp["series_name"],
                "series_ids": grp["series_ids"],
                "library_names": sorted(grp["library_names"], key=str.lower),
                "provider": grp["provider"],
                "series_url": grp["series_url"],
                "missing_count": len(raw_items),
                "active_count": active_count,
                "dismissed_count": dismissed_count,
                "volume_count": volume_count,
                "chapter_count": chapter_count,
                "items": raw_items,
            })

        all_groups.sort(key=lambda g: (str(g["series_name"] or "").lower(), g["group_key"]))
        total_series = len(all_groups)
        total_items = sum(g["missing_count"] for g in all_groups)
        start = max(0, int(offset))
        end = start + max(1, int(limit))
        paged_groups = all_groups[start:end]
        paged_items = [item for g in paged_groups for item in g["items"]]
        return paged_groups, paged_items, total_items, total_series

    async def get_missing_series_books(
        self,
        library_id: Optional[int] = None,
        search: Optional[str] = None,
        kind: Optional[str] = None,
        include_dismissed: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> Tuple[List[Dict[str, Any]], int]:
        clauses: List[str] = [
            "EXISTS (SELECT 1 FROM books b WHERE b.series_id = m.series_id AND b.deleted = 0)"
        ]
        params: List[Any] = []
        if not include_dismissed:
            clauses.append("m.dismissed = 0")
        if library_id is not None:
            clauses.append("m.library_id = ?")
            params.append(int(library_id))
        if kind in ("volume", "chapter"):
            clauses.append("m.kind = ?")
            params.append(kind)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(m.series_name LIKE ? OR m.title LIKE ?)")
            params.extend([like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        from_sql = """
            FROM missing_series_books m
            LEFT JOIN libraries l ON l.id = m.library_id
        """
        count_q = f"SELECT COUNT(*) {from_sql} {where_sql}"
        data_q = f"""
            SELECT m.*, COALESCE(l.name, '') AS library_name
            {from_sql}
            {where_sql}
            ORDER BY
                m.series_name COLLATE NOCASE ASC,
                CASE WHEN m.kind = 'volume' THEN 0 ELSE 1 END,
                COALESCE(m.number, 999999.0) ASC,
                m.title COLLATE NOCASE ASC
            LIMIT ? OFFSET ?
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            c_row = await (await db.execute(count_q, params)).fetchone()
            total = int(c_row[0]) if c_row and c_row[0] else 0
            rows = await (await db.execute(data_q, params + [int(limit), int(offset)])).fetchall()
            items: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["dismissed"] = bool(d.get("dismissed"))
                items.append(d)
            return items, total

    async def set_missing_book_dismissed(self, missing_id: int, dismissed: bool) -> bool:
        updated = False

        async def _op(db):
            nonlocal updated
            cur = await db.execute(
                """
                UPDATE missing_series_books
                SET dismissed = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (1 if dismissed else 0, int(missing_id)),
            )
            updated = (cur.rowcount or 0) > 0

        await self._execute_write_with_retry(_op, "set_missing_book_dismissed")
        return updated

    async def set_missing_books_dismissed_bulk(self, missing_ids: List[int], dismissed: bool) -> int:
        clean_ids = sorted({int(mid) for mid in missing_ids if mid is not None})
        if not clean_ids:
            return 0
        updated = 0

        async def _op(db):
            nonlocal updated
            placeholders = ",".join("?" for _ in clean_ids)
            cur = await db.execute(
                f"""
                UPDATE missing_series_books
                SET dismissed = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id IN ({placeholders})
                """,
                [1 if dismissed else 0, *clean_ids],
            )
            updated = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, "set_missing_books_dismissed_bulk")
        return updated

    async def upsert_book_provider_mappings(self, rows: List[Tuple[int, str, str]]) -> None:
        """Persist manual per-book provider volume/chapter mappings: (book_id, provider, url)."""
        if not rows:
            return

        async def _op(db):
            await db.executemany(
                """
                INSERT INTO book_provider_mappings (book_id, provider, url) VALUES (?, ?, ?)
                ON CONFLICT(book_id, provider) DO UPDATE SET url = excluded.url, updated_at = CURRENT_TIMESTAMP
                """,
                rows,
            )

        await self._execute_write_with_retry(_op, "upsert_book_provider_mappings")

    async def delete_book_provider_mappings(self, book_ids: List[int], provider: str = "bookwalker") -> None:
        clean_ids = sorted({int(bid) for bid in book_ids if bid is not None})
        if not clean_ids:
            return
        prov = str(provider or "bookwalker").strip().lower()

        async def _op(db):
            for i in range(0, len(clean_ids), 500):
                chunk = clean_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"DELETE FROM book_provider_mappings WHERE provider = ? AND book_id IN ({placeholders})",
                    [prov, *chunk],
                )

        await self._execute_write_with_retry(_op, "delete_book_provider_mappings")

    async def get_book_provider_mappings_for_series(
        self,
        series_id: str,
        provider: str = "bookwalker",
    ) -> Dict[int, str]:
        async with self.get_db() as db:
            cur = await db.execute(
                """
                SELECT m.book_id, m.url FROM book_provider_mappings m
                JOIN books b ON b.id = m.book_id
                WHERE b.series_id = ? AND b.deleted = 0 AND m.provider = ?
                """,
                (str(series_id), provider),
            )
            return {int(r[0]): str(r[1]) for r in await cur.fetchall() if r[1]}

    async def get_bookwalker_series_needing_book_backfill(
        self,
        series_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        clauses = [
            "q.target_type = 'series'",
            "q.selected_provider = 'bookwalker'",
            "q.status = 'applied'",
            "LOWER(COALESCE(q.selected_url, '')) LIKE '%/series/%'",
            "EXISTS (SELECT 1 FROM books b WHERE b.series_id = q.target_id AND b.deleted = 0)",
            (
                "NOT EXISTS ("
                "SELECT 1 FROM books b "
                "JOIN book_provider_mappings bpm ON bpm.book_id = b.id AND bpm.provider = 'bookwalker' "
                "WHERE b.series_id = q.target_id AND b.deleted = 0"
                ")"
            ),
        ]
        params: List[Any] = []
        if series_ids is not None:
            clean_sids = [str(s) for s in series_ids if str(s or "").strip()]
            if not clean_sids:
                return []
            placeholders = ",".join("?" for _ in clean_sids)
            clauses.append(f"q.target_id IN ({placeholders})")
            params.extend(clean_sids)

        sql = f"""
            SELECT q.target_id AS series_id, q.selected_url, q.updated_at, q.proposed_metadata_json
            FROM metadata_mapping_queue q
            WHERE {' AND '.join(clauses)}
        """
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(sql, params)).fetchall()
            return [dict(r) for r in rows]

    async def get_active_books_for_series_ids(
        self,
        series_ids: List[str],
    ) -> Dict[str, List[Dict[str, Any]]]:
        clean_sids = sorted({str(s) for s in series_ids if str(s or "").strip()})
        if not clean_sids:
            return {}
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(clean_sids), 500):
                chunk = clean_sids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = await (
                    await db.execute(
                        f"""
                        SELECT id, series_id, name, number
                        FROM books
                        WHERE deleted = 0 AND series_id IN ({placeholders})
                        ORDER BY series_id ASC, number ASC, id ASC
                        """,
                        chunk,
                    )
                ).fetchall()
                for r in rows:
                    sid = str(r["series_id"])
                    grouped.setdefault(sid, []).append(dict(r))
        return grouped

    async def get_book_provider_mapping_urls(self, series_id: str, provider: str = "bookwalker") -> List[str]:
        async with self.get_db() as db:
            cur = await db.execute(
                """
                SELECT m.url FROM book_provider_mappings m
                JOIN books b ON b.id = m.book_id
                WHERE b.series_id = ? AND b.deleted = 0 AND m.provider = ?
                """,
                (str(series_id), provider),
            )
            return [r[0] for r in await cur.fetchall()]

    async def get_mapped_bookwalker_series(self) -> List[Dict[str, Any]]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT target_id, library_id, target_name, selected_url, status FROM (
                    SELECT
                        tpl.target_id AS target_id,
                        tpl.library_id AS library_id,
                        COALESCE(s.name, tpl.target_id) AS target_name,
                        tpl.url AS selected_url,
                        'applied' AS status
                    FROM target_provider_links tpl
                    LEFT JOIN series s ON s.id = tpl.target_id
                    WHERE tpl.target_type = 'series'
                      AND tpl.provider = 'bookwalker'
                      AND LOWER(COALESCE(tpl.url, '')) LIKE '%/series/%'
                      AND EXISTS (SELECT 1 FROM books b WHERE b.series_id = tpl.target_id AND b.deleted = 0)
                    UNION
                    SELECT
                        q.target_id AS target_id,
                        q.library_id AS library_id,
                        q.target_name AS target_name,
                        q.selected_url AS selected_url,
                        q.status AS status
                    FROM metadata_mapping_queue q
                    WHERE q.target_type = 'series'
                      AND q.selected_provider = 'bookwalker'
                      AND q.status IN ('applied', 'pending_review')
                      AND LOWER(COALESCE(q.selected_url, '')) LIKE '%/series/%'
                      AND EXISTS (SELECT 1 FROM books b WHERE b.series_id = q.target_id AND b.deleted = 0)
                      AND NOT EXISTS (
                          SELECT 1 FROM target_provider_links tpl2
                          WHERE tpl2.target_type = 'series' AND tpl2.target_id = q.target_id AND tpl2.provider = 'bookwalker'
                      )
                )
                ORDER BY target_name COLLATE NOCASE ASC
                """
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_applied_bookwalker_series_by_ids(
        self,
        series_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        clean_sids = sorted({str(s) for s in series_ids if str(s or "").strip()})
        if not clean_sids:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(clean_sids), 500):
                chunk = clean_sids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = await (
                    await db.execute(
                        f"""
                        SELECT
                            q.target_id, q.library_id, q.target_name, q.selected_url, q.proposed_metadata_json
                        FROM metadata_mapping_queue q
                        WHERE q.target_type = 'series'
                          AND q.selected_provider = 'bookwalker'
                          AND q.status = 'applied'
                          AND LOWER(COALESCE(q.selected_url, '')) LIKE '%/series/%'
                          AND q.target_id IN ({ph})
                        """,
                        chunk,
                    )
                ).fetchall()
                for r in rows:
                    out[str(r["target_id"])] = dict(r)
                tpl_rows = await (
                    await db.execute(
                        f"""
                        SELECT
                            tpl.target_id,
                            tpl.library_id,
                            COALESCE(s.name, tpl.target_id) AS target_name,
                            tpl.url AS selected_url,
                            tpl.proposed_metadata_json
                        FROM target_provider_links tpl
                        LEFT JOIN series s ON s.id = tpl.target_id
                        WHERE tpl.target_type = 'series'
                          AND tpl.provider = 'bookwalker'
                          AND LOWER(COALESCE(tpl.url, '')) LIKE '%/series/%'
                          AND tpl.target_id IN ({ph})
                        """,
                        chunk,
                    )
                ).fetchall()
                for r in tpl_rows:
                    out[str(r["target_id"])] = dict(r)
        return out

    async def get_books_by_ids_for_mapping(self, book_ids: List[int]) -> List[Dict[str, Any]]:
        clean_ids = sorted({int(bid) for bid in book_ids if bid is not None})
        if not clean_ids:
            return []
        out: List[Dict[str, Any]] = []
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            for i in range(0, len(clean_ids), 500):
                chunk = clean_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = await (
                    await db.execute(
                        f"""
                        SELECT b.id, b.series_id, b.library_id, b.name, b.number
                        FROM books b
                        WHERE b.deleted = 0
                          AND b.id IN ({ph})
                          AND NOT EXISTS (
                              SELECT 1 FROM metadata_mapping_queue mq
                              WHERE mq.target_type = 'book' AND mq.target_id = CAST(b.id AS TEXT)
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM book_provider_mappings bpm
                              WHERE bpm.book_id = b.id AND bpm.provider = 'bookwalker'
                          )
                        ORDER BY b.series_id ASC, b.number ASC, b.id ASC
                        """,
                        chunk,
                    )
                ).fetchall()
                out.extend(dict(r) for r in rows)
        return out

    async def get_active_missing_book_keys(self) -> Set[Tuple[str, str, str]]:
        async with self.get_db() as db:
            rows = await (
                await db.execute(
                    """
                    SELECT series_id, provider, external_id
                    FROM missing_series_books
                    WHERE dismissed = 0
                    """
                )
            ).fetchall()
            return {(str(r[0]), str(r[1]), str(r[2])) for r in rows}

    async def get_missing_books_by_keys(
        self,
        keys: List[Tuple[str, str, str]],
    ) -> List[Dict[str, Any]]:
        if not keys:
            return []
        wanted = set(keys)
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            rows = await (
                await db.execute(
                    """
                    SELECT series_id, series_name, provider, external_id, kind, title, number, url, published_date, isbn
                    FROM missing_series_books
                    WHERE dismissed = 0
                    ORDER BY series_name COLLATE NOCASE ASC, number ASC
                    """
                )
            ).fetchall()
            out: List[Dict[str, Any]] = []
            seen_ext: Set[Tuple[str, str]] = set()
            for r in rows:
                k = (str(r["series_id"]), str(r["provider"]), str(r["external_id"]))
                if k in wanted:
                    ext_key = (str(r["provider"]), str(r["external_id"]))
                    if ext_key in seen_ext:
                        continue
                    seen_ext.add(ext_key)
                    out.append(dict(r))
            return out

    async def get_catalog_audit(self, limit: int = 50) -> Dict[str, Any]:
        cap = max(1, min(int(limit or 50), 200))
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row

            # 1. Missing description
            r_desc = await (
                await db.execute(
                    """
                    SELECT COUNT(*) FROM books b
                    WHERE b.deleted = 0 AND (
                        NOT json_valid(COALESCE(b.raw_json, '{}'))
                        OR COALESCE(
                            NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.description')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.description')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.summary')), ''),
                            ''
                        ) = ''
                    )
                    """
                )
            ).fetchone()
            missing_desc = int(r_desc[0]) if r_desc else 0

            # 2. Missing taxonomy (no tags and no genres)
            r_tax = await (
                await db.execute(
                    """
                    SELECT COUNT(*) FROM books b
                    WHERE b.deleted = 0
                      AND NOT EXISTS (SELECT 1 FROM book_tags bt WHERE bt.book_id = b.id)
                      AND NOT EXISTS (SELECT 1 FROM book_genres bg WHERE bg.book_id = b.id)
                    """
                )
            ).fetchone()
            missing_tax = int(r_tax[0]) if r_tax else 0

            # 3. Missing ISBN
            r_isbn = await (
                await db.execute(
                    """
                    SELECT COUNT(*) FROM books b
                    WHERE b.deleted = 0 AND (
                        NOT json_valid(COALESCE(b.raw_json, '{}'))
                        OR COALESCE(
                            NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.isbn13')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.isbn10')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.isbn13')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.isbn10')), ''),
                            NULLIF(TRIM(json_extract(b.raw_json, '$.isbn')), ''),
                            ''
                        ) = ''
                    )
                    """
                )
            ).fetchone()
            missing_isbn = int(r_isbn[0]) if r_isbn else 0

            # 4. Mixed languages within a single series
            mixed_rows = await (
                await db.execute(
                    """
                    SELECT
                        s.id AS series_id,
                        s.name AS name,
                        COALESCE(l.name, '') AS library_name,
                        COUNT(DISTINCT LOWER(bl.name)) AS lang_count,
                        GROUP_CONCAT(DISTINCT LOWER(bl.name)) AS langs,
                        (SELECT COUNT(*) FROM books b2 WHERE b2.series_id = s.id AND b2.deleted = 0) AS books_count
                    FROM series s
                    JOIN books b ON b.series_id = s.id AND b.deleted = 0
                    JOIN book_languages bl ON bl.book_id = b.id
                    LEFT JOIN libraries l ON l.id = s.library_id
                    GROUP BY s.id
                    HAVING COUNT(DISTINCT LOWER(bl.name)) > 1
                    ORDER BY lang_count DESC, s.name COLLATE NOCASE ASC
                    """
                )
            ).fetchall()
            mixed_samples = [
                {
                    "series_id": str(r["series_id"]),
                    "name": r["name"],
                    "library_name": r["library_name"] or "",
                    "languages": sorted({x.strip() for x in str(r["langs"] or "").split(",") if x.strip()}),
                    "books_count": int(r["books_count"] or 0),
                }
                for r in mixed_rows[:cap]
            ]

            # 5. Duplicate series names across/within libraries
            dup_rows = await (
                await db.execute(
                    """
                    SELECT
                        LOWER(TRIM(s.name)) AS norm_name,
                        MIN(s.name) AS display_name,
                        COUNT(*) AS series_count,
                        GROUP_CONCAT(DISTINCT COALESCE(l.name, '')) AS libs,
                        GROUP_CONCAT(s.id, ',') AS sids
                    FROM series s
                    LEFT JOIN libraries l ON l.id = s.library_id
                    WHERE EXISTS (SELECT 1 FROM books b WHERE b.series_id = s.id AND b.deleted = 0)
                      AND TRIM(COALESCE(s.name, '')) != ''
                    GROUP BY LOWER(TRIM(s.name))
                    HAVING COUNT(*) > 1
                    ORDER BY series_count DESC, display_name COLLATE NOCASE ASC
                    """
                )
            ).fetchall()
            dup_samples = [
                {
                    "name": r["display_name"],
                    "series_count": int(r["series_count"] or 0),
                    "libraries": sorted({x.strip() for x in str(r["libs"] or "").split(",") if x.strip()}),
                    "series_ids": [x for x in str(r["sids"] or "").split(",") if x],
                }
                for r in dup_rows[:cap]
            ]

            # 6. Orphaned book_provider_mappings
            orphan_cnt_row = await (
                await db.execute(
                    """
                    SELECT COUNT(*) FROM book_provider_mappings m
                    WHERE NOT EXISTS (SELECT 1 FROM books b WHERE b.id = m.book_id AND b.deleted = 0)
                    """
                )
            ).fetchone()
            orphan_count = int(orphan_cnt_row[0]) if orphan_cnt_row else 0
            orphan_rows = await (
                await db.execute(
                    """
                    SELECT m.book_id, m.provider, m.url
                    FROM book_provider_mappings m
                    WHERE NOT EXISTS (SELECT 1 FROM books b WHERE b.id = m.book_id AND b.deleted = 0)
                    ORDER BY m.book_id ASC
                    LIMIT ?
                    """,
                    (cap,),
                )
            ).fetchall()
            orphan_samples = [dict(r) for r in orphan_rows]

            # 7. Top series missing description or taxonomy
            miss_ser_rows = await (
                await db.execute(
                    """
                    SELECT
                        s.id AS series_id,
                        s.name AS name,
                        COALESCE(l.name, '') AS library_name,
                        COUNT(b.id) AS total_books,
                        SUM(CASE WHEN (
                            NOT json_valid(COALESCE(b.raw_json, '{}'))
                            OR COALESCE(
                                NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.description')), ''),
                                NULLIF(TRIM(json_extract(b.raw_json, '$.description')), ''),
                                NULLIF(TRIM(json_extract(b.raw_json, '$.metadata.summary')), ''),
                                ''
                            ) = ''
                            OR (
                                NOT EXISTS (SELECT 1 FROM book_tags bt WHERE bt.book_id = b.id)
                                AND NOT EXISTS (SELECT 1 FROM book_genres bg WHERE bg.book_id = b.id)
                            )
                        ) THEN 1 ELSE 0 END) AS missing_books
                    FROM series s
                    JOIN books b ON b.series_id = s.id AND b.deleted = 0
                    LEFT JOIN libraries l ON l.id = s.library_id
                    GROUP BY s.id
                    HAVING missing_books > 0
                    ORDER BY missing_books DESC, s.name COLLATE NOCASE ASC
                    LIMIT ?
                    """,
                    (cap,),
                )
            ).fetchall()
            miss_ser_samples = [
                {
                    "series_id": str(r["series_id"]),
                    "name": r["name"],
                    "library_name": r["library_name"] or "",
                    "missing_books": int(r["missing_books"] or 0),
                    "total_books": int(r["total_books"] or 0),
                }
                for r in miss_ser_rows
            ]

        return {
            "summary": {
                "missing_description_books": missing_desc,
                "missing_taxonomy_books": missing_tax,
                "missing_isbn_books": missing_isbn,
                "mixed_language_series": len(mixed_rows),
                "duplicate_series_names": len(dup_rows),
                "orphaned_book_mappings": orphan_count,
            },
            "samples": {
                "mixed_language_series": mixed_samples,
                "duplicate_series_names": dup_samples,
                "missing_metadata_series": miss_ser_samples,
                "orphaned_book_mappings": orphan_samples,
            },
        }

    async def cleanup_orphaned_book_mappings(self) -> int:
        deleted = 0

        async def _op(db):
            nonlocal deleted
            cur = await db.execute(
                """
                DELETE FROM book_provider_mappings
                WHERE NOT EXISTS (
                    SELECT 1 FROM books b WHERE b.id = book_provider_mappings.book_id AND b.deleted = 0
                )
                """
            )
            deleted = int(cur.rowcount or 0)

        await self._execute_write_with_retry(_op, "cleanup_orphaned_book_mappings")
        return deleted

    async def has_mapping_backup_rows(self) -> bool:
        """Return True if any mapping backup table contains at least one row without loading payloads."""
        async with self.get_db() as db:
            row = await (
                await db.execute(
                    """
                    SELECT
                        EXISTS(SELECT 1 FROM metadata_mapping_queue LIMIT 1)
                        OR EXISTS(SELECT 1 FROM book_provider_mappings LIMIT 1)
                        OR EXISTS(SELECT 1 FROM target_provider_links LIMIT 1)
                    """
                )
            ).fetchone()
            return bool(row and row[0])

    async def export_mapping_backup(self) -> Dict[str, Any]:
        async with self.get_db() as db:
            db.row_factory = aiosqlite.Row
            q_rows = await (
                await db.execute(
                    """
                    SELECT
                        target_type, target_id, library_id, target_name, series_name, volume_number,
                        status, providers_json, candidates_json, selected_provider, selected_external_id,
                        selected_url, confidence, proposed_metadata_json, merge_mode, selected_fields_json,
                        error_message
                    FROM metadata_mapping_queue
                    ORDER BY id ASC
                    """
                )
            ).fetchall()
            m_rows = await (
                await db.execute(
                    """
                    SELECT book_id, provider, url
                    FROM book_provider_mappings
                    ORDER BY book_id ASC, provider ASC
                    """
                )
            ).fetchall()
            l_rows = await (
                await db.execute(
                    """
                    SELECT
                        target_type, target_id, provider, library_id, external_id,
                        url, proposed_metadata_json, confidence, match_source
                    FROM target_provider_links
                    ORDER BY target_type ASC, target_id ASC, provider ASC
                    """
                )
            ).fetchall()
            return {
                "mapping_queue": [dict(r) for r in q_rows],
                "book_provider_mappings": [dict(r) for r in m_rows],
                "target_provider_links": [dict(r) for r in l_rows],
            }

    async def import_mapping_backup(
        self,
        queue_items: List[Dict[str, Any]],
        book_mappings: List[Dict[str, Any]],
        mode: str = "merge",
        target_links: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, int]:
        imported_q = 0
        imported_m = 0
        imported_l = 0

        async def _op(db):
            nonlocal imported_q, imported_m, imported_l
            if mode == "replace":
                await db.execute("DELETE FROM metadata_mapping_queue")
                await db.execute("DELETE FROM book_provider_mappings")
                await db.execute("DELETE FROM target_provider_links")

            for it in queue_items:
                if not isinstance(it, dict):
                    continue
                ttype = str(it.get("target_type") or "").strip()
                tid = str(it.get("target_id") or "").strip()
                tname = str(it.get("target_name") or "").strip()
                if ttype not in ("series", "book") or not tid or not tname:
                    continue
                await db.execute(
                    """
                    INSERT INTO metadata_mapping_queue (
                        target_type, target_id, library_id, target_name, series_name, volume_number,
                        status, providers_json, candidates_json, selected_provider, selected_external_id,
                        selected_url, confidence, proposed_metadata_json, merge_mode, selected_fields_json,
                        error_message
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_type, target_id) DO UPDATE SET
                        library_id = excluded.library_id,
                        target_name = excluded.target_name,
                        series_name = excluded.series_name,
                        volume_number = excluded.volume_number,
                        status = excluded.status,
                        providers_json = excluded.providers_json,
                        candidates_json = excluded.candidates_json,
                        selected_provider = excluded.selected_provider,
                        selected_external_id = excluded.selected_external_id,
                        selected_url = excluded.selected_url,
                        confidence = excluded.confidence,
                        proposed_metadata_json = excluded.proposed_metadata_json,
                        merge_mode = excluded.merge_mode,
                        selected_fields_json = excluded.selected_fields_json,
                        error_message = excluded.error_message,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        ttype,
                        tid,
                        int(it.get("library_id") or 1),
                        tname,
                        it.get("series_name"),
                        it.get("volume_number"),
                        str(it.get("status") or "pending_review"),
                        it.get("providers_json"),
                        it.get("candidates_json"),
                        it.get("selected_provider"),
                        it.get("selected_external_id"),
                        it.get("selected_url"),
                        float(it.get("confidence") or 0.0),
                        it.get("proposed_metadata_json"),
                        str(it.get("merge_mode") or "fill_missing"),
                        it.get("selected_fields_json"),
                        it.get("error_message"),
                    ),
                )
                imported_q += 1

            for bm in book_mappings:
                if not isinstance(bm, dict):
                    continue
                if bm.get("book_id") is None or not bm.get("url"):
                    continue
                try:
                    bid = int(bm["book_id"])
                except (TypeError, ValueError):
                    continue
                prov = str(bm.get("provider") or "bookwalker").strip().lower()
                url = str(bm["url"]).strip()
                if not url:
                    continue
                await db.execute(
                    """
                    INSERT INTO book_provider_mappings (book_id, provider, url)
                    VALUES (?, ?, ?)
                    ON CONFLICT(book_id, provider) DO UPDATE SET
                        url = excluded.url,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (bid, prov, url),
                )
                imported_m += 1

            for lnk in (target_links or []):
                if not isinstance(lnk, dict):
                    continue
                ttype = str(lnk.get("target_type") or "").strip().lower()
                tid = str(lnk.get("target_id") or "").strip()
                prov = str(lnk.get("provider") or "").strip().lower()
                url = str(lnk.get("url") or "").strip()
                if ttype not in ("series", "book") or not tid or not prov or not url:
                    continue
                meta_val = lnk.get("proposed_metadata_json")
                if meta_val is None and isinstance(lnk.get("proposed_metadata"), dict):
                    meta_val = json.dumps(lnk["proposed_metadata"])
                await db.execute(
                    """
                    INSERT INTO target_provider_links (
                        target_type, target_id, provider, library_id, external_id,
                        url, proposed_metadata_json, confidence, match_source
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_type, target_id, provider) DO UPDATE SET
                        library_id = excluded.library_id,
                        external_id = COALESCE(excluded.external_id, target_provider_links.external_id),
                        url = excluded.url,
                        proposed_metadata_json = COALESCE(excluded.proposed_metadata_json, target_provider_links.proposed_metadata_json),
                        confidence = excluded.confidence,
                        match_source = excluded.match_source,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        ttype,
                        tid,
                        prov,
                        int(lnk.get("library_id") or 1),
                        lnk.get("external_id"),
                        url,
                        meta_val,
                        float(lnk.get("confidence") if lnk.get("confidence") is not None else 1.0),
                        str(lnk.get("match_source") or "manual"),
                    ),
                )
                imported_l += 1

            # Backfill links for imported applied queue rows when backup predates target_provider_links
            if target_links is None:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO target_provider_links (
                        target_type, target_id, provider, library_id, external_id,
                        url, proposed_metadata_json, confidence, match_source
                    )
                    SELECT
                        target_type, target_id, LOWER(TRIM(selected_provider)), COALESCE(library_id, 1),
                        selected_external_id, TRIM(selected_url), proposed_metadata_json,
                        COALESCE(confidence, 1.0), 'backup_queue'
                    FROM metadata_mapping_queue
                    WHERE status = 'applied'
                      AND selected_provider IS NOT NULL AND TRIM(selected_provider) != ''
                      AND selected_url IS NOT NULL AND TRIM(selected_url) != ''
                    """
                )

        await self._execute_write_with_retry(_op, "import_mapping_backup")
        return {
            "mapping_queue": imported_q,
            "book_provider_mappings": imported_m,
            "target_provider_links": imported_l,
        }

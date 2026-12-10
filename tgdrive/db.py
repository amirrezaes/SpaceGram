"""SQLite storage (aiosqlite, WAL) with forward-only migrations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

import aiosqlite

MIGRATIONS: list[str] = [
    # 1 — initial schema
    """
    CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    CREATE TABLE folders (
        id INTEGER PRIMARY KEY,            -- channel id; 0 = Saved Messages
        name TEXT NOT NULL,
        access_hash INTEGER,
        hidden INTEGER NOT NULL DEFAULT 0,
        position INTEGER NOT NULL DEFAULT 0,
        group_id INTEGER REFERENCES folder_groups(id) ON DELETE SET NULL,
        username TEXT,
        icon TEXT,
        color TEXT,
        last_scan_at INTEGER,
        scan_complete INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
    );

    CREATE TABLE folder_groups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        color TEXT,
        position INTEGER NOT NULL DEFAULT 0,
        collapsed INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE files (
        folder_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        caption TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        mime_type TEXT,
        kind TEXT NOT NULL,                -- document|photo|video|audio|image
        date INTEGER NOT NULL,
        edit_date INTEGER,
        media_id INTEGER,
        has_thumb INTEGER NOT NULL DEFAULT 0,
        encrypted INTEGER NOT NULL DEFAULT 0,
        width INTEGER, height INTEGER, duration REAL,
        title TEXT, performer TEXT,
        uploaded_name TEXT,
        PRIMARY KEY (folder_id, message_id)
    );
    CREATE INDEX files_by_date ON files(folder_id, date DESC);
    CREATE INDEX files_by_kind ON files(kind, date DESC);
    CREATE INDEX files_by_size ON files(size DESC);

    CREATE VIRTUAL TABLE files_fts USING fts5(name, caption, content='files', content_rowid='rowid',
                                              tokenize='unicode61 remove_diacritics 2');
    CREATE TRIGGER files_ai AFTER INSERT ON files BEGIN
        INSERT INTO files_fts(rowid, name, caption) VALUES (new.rowid, new.name, new.caption);
    END;
    CREATE TRIGGER files_ad AFTER DELETE ON files BEGIN
        INSERT INTO files_fts(files_fts, rowid, name, caption) VALUES ('delete', old.rowid, old.name, old.caption);
    END;
    CREATE TRIGGER files_au AFTER UPDATE ON files BEGIN
        INSERT INTO files_fts(files_fts, rowid, name, caption) VALUES ('delete', old.rowid, old.name, old.caption);
        INSERT INTO files_fts(rowid, name, caption) VALUES (new.rowid, new.name, new.caption);
    END;

    CREATE TABLE envelopes (
        folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        header BLOB NOT NULL,
        original_name TEXT, mime_type TEXT, plaintext_size INTEGER NOT NULL, sync_path TEXT,
        slot_kinds TEXT NOT NULL,
        PRIMARY KEY (folder_id, message_id)
    );

    CREATE TABLE trash (
        folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        name TEXT NOT NULL, size INTEGER NOT NULL,
        requested_at INTEGER NOT NULL, delete_after INTEGER NOT NULL,
        PRIMARY KEY (folder_id, message_id)
    );

    CREATE TABLE favorites (
        folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL, created_at INTEGER NOT NULL,
        PRIMARY KEY (folder_id, message_id)
    );

    CREATE TABLE playback (
        folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        position REAL NOT NULL, duration REAL, completed INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (folder_id, message_id)
    );

    CREATE TABLE recent (
        folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL, opened_at INTEGER NOT NULL,
        PRIMARY KEY (folder_id, message_id)
    );

    CREATE TABLE transfers (
        id TEXT PRIMARY KEY,
        direction TEXT NOT NULL CHECK (direction IN ('upload','download')),
        kind TEXT NOT NULL,                -- local_upload|url_upload|server_download
        status TEXT NOT NULL,
        queue_position INTEGER NOT NULL,
        name TEXT NOT NULL,
        folder_id INTEGER,
        message_id INTEGER,
        source TEXT,                       -- staging path or URL
        target TEXT,                       -- server path for downloads
        options TEXT NOT NULL DEFAULT '{}',
        total_bytes INTEGER NOT NULL DEFAULT 0,
        transferred_bytes INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        error_category TEXT,
        retries INTEGER NOT NULL DEFAULT 0,
        retry_at INTEGER,
        origin TEXT,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        finished_at INTEGER
    );
    CREATE INDEX transfers_queue ON transfers(direction, status, queue_position);

    CREATE TABLE shares (
        id TEXT PRIMARY KEY,
        folder_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        password_hash TEXT,
        expires_at INTEGER,
        max_downloads INTEGER,
        downloads INTEGER NOT NULL DEFAULT 0,
        revoked INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
    );

    CREATE TABLE api_keys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        prefix TEXT NOT NULL,
        key_hash TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL DEFAULT 'full',     -- full|read
        created_at INTEGER NOT NULL,
        last_used_at INTEGER
    );

    CREATE TABLE bandwidth (
        day TEXT PRIMARY KEY,               -- YYYY-MM-DD (UTC)
        up_bytes INTEGER NOT NULL DEFAULT 0,
        down_bytes INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        level TEXT NOT NULL,
        category TEXT NOT NULL,
        message TEXT NOT NULL,
        detail TEXT
    );

    CREATE TABLE sync_pairs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        local_path TEXT NOT NULL UNIQUE,
        channel_id INTEGER NOT NULL UNIQUE,
        label TEXT NOT NULL,
        direction TEXT NOT NULL DEFAULT 'upload_only',
        is_active INTEGER NOT NULL DEFAULT 0,
        preferences TEXT NOT NULL DEFAULT '{}',
        encryption TEXT NOT NULL DEFAULT 'inherit',
        created_at INTEGER NOT NULL
    );

    CREATE TABLE sync_state (
        pair_id INTEGER NOT NULL REFERENCES sync_pairs(id) ON DELETE CASCADE,
        relative_path TEXT NOT NULL,
        local_hash TEXT,
        remote_hash TEXT,
        file_size INTEGER NOT NULL DEFAULT 0,
        local_mtime INTEGER,
        remote_date INTEGER,
        message_id INTEGER,
        status TEXT NOT NULL DEFAULT 'synced',
        detail TEXT,
        PRIMARY KEY (pair_id, relative_path)
    );

    CREATE TABLE sync_cleanup (
        pair_id INTEGER NOT NULL REFERENCES sync_pairs(id) ON DELETE CASCADE,
        relative_path TEXT NOT NULL,
        old_message_id INTEGER NOT NULL,
        new_message_id INTEGER NOT NULL,
        old_remote_hash TEXT NOT NULL,
        PRIMARY KEY (pair_id, old_message_id)
    );

    CREATE TABLE sync_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pair_id INTEGER,
        action TEXT NOT NULL,
        relative_path TEXT,
        detail TEXT,
        created_at INTEGER NOT NULL
    );
    """,
]


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA synchronous=NORMAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.execute("PRAGMA busy_timeout=5000")
        await self._migrate()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    async def _migrate(self) -> None:
        (version,) = await (await self.conn.execute("PRAGMA user_version")).fetchone()
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            await self.conn.executescript(sql)
            await self.conn.execute(f"PRAGMA user_version={i}")
            await self.conn.commit()

    # ------------------------------------------------------------------ helpers
    async def execute(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Cursor:
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur

    async def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        await self.conn.executemany(sql, rows)
        await self.conn.commit()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        cur = await self.conn.execute(sql, tuple(params))
        return [dict(r) for r in await cur.fetchall()]

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        cur = await self.conn.execute(sql, tuple(params))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        cur = await self.conn.execute(sql, tuple(params))
        row = await cur.fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ key/value
    async def get(self, key: str, default: Any = None) -> Any:
        raw = await self.scalar("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(raw) if raw is not None else default

    async def set(self, key: str, value: Any) -> None:
        await self.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (key, json.dumps(value)))

    async def delete(self, key: str) -> None:
        await self.execute("DELETE FROM kv WHERE key=?", (key,))

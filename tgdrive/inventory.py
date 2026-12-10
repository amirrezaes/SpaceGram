"""File inventory: an SQLite/FTS5 index of every folder, kept fresh by Telegram updates.

Unlike the desktop app (which polls), an always-on service receives MTProto updates,
so new/edited/deleted messages are reflected immediately. Periodic incremental
catch-up and full audits repair anything missed while offline.
"""

from __future__ import annotations

import asyncio
import logging
import time

from telethon import TelegramClient, events

from .db import Database
from .events import bus
from .media import file_record
from .telegram.service import SAVED, TelegramService, flood_seconds

log = logging.getLogger(__name__)

MAX_FILES_PER_FOLDER = 200_000
INCREMENTAL_EVERY = 15 * 60
FULL_AUDIT_EVERY = 6 * 3600

FILE_COLUMNS = ("folder_id", "message_id", "name", "caption", "size", "mime_type", "kind", "date", "edit_date",
                "media_id", "has_thumb", "encrypted", "width", "height", "duration", "title", "performer",
                "uploaded_name")
UPSERT_SQL = (f"INSERT INTO files({','.join(FILE_COLUMNS)}) VALUES({','.join('?' * len(FILE_COLUMNS))}) "
              f"ON CONFLICT(folder_id, message_id) DO UPDATE SET "
              + ",".join(f"{c}=excluded.{c}" for c in FILE_COLUMNS[2:]))


class Inventory:
    def __init__(self, db: Database, tg: TelegramService):
        self.db = db
        self.tg = tg
        self._folder_locks: dict[int, asyncio.Lock] = {}
        self._task: asyncio.Task | None = None
        self.scanning: set[int] = set()
        self.on_change: list = []  # callbacks(folder_id) e.g. sync engine wake-ups
        tg.on_client(self._register_handlers)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        last_incremental = 0.0
        while True:
            try:
                if self.tg.ready:
                    now = time.time()
                    if not await self.db.scalar("SELECT 1 FROM folders WHERE id=0") or now - last_incremental > INCREMENTAL_EVERY:
                        await self.refresh_folders()
                        for f in await self.db.fetchall("SELECT id, last_scan_at, scan_complete FROM folders"):
                            full = not f["scan_complete"] or now - (f["last_scan_at"] or 0) > FULL_AUDIT_EVERY
                            await self.sync_folder(f["id"], full=full)
                        last_incremental = now
                await asyncio.sleep(20)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait = flood_seconds(exc) or 60
                log.warning("Inventory loop error (retry in %ss): %s", wait, exc)
                await asyncio.sleep(wait)

    # ------------------------------------------------------------------ live updates
    def _register_handlers(self, client: TelegramClient) -> None:
        client.add_event_handler(self._on_new, events.NewMessage())
        client.add_event_handler(self._on_new, events.MessageEdited())
        client.add_event_handler(self._on_deleted, events.MessageDeleted())

    async def _folder_of(self, chat_id: int | None) -> int | None:
        me = self.tg.me["id"] if self.tg.me else None
        fid = self.tg.folder_id_of(chat_id, me)
        if fid is None or fid == SAVED:
            return fid
        return fid if await self.db.scalar("SELECT 1 FROM folders WHERE id=?", (fid,)) else None

    async def _on_new(self, event) -> None:
        fid = await self._folder_of(event.chat_id)
        if fid is None:
            return
        rec = file_record(fid, event.message)
        if rec is None:
            # An edit may have removed media; drop any stale row.
            await self.db.execute("DELETE FROM files WHERE folder_id=? AND message_id=?", (fid, event.message.id))
        else:
            await self.db.execute(UPSERT_SQL, [rec[c] for c in FILE_COLUMNS])
        self._changed(fid)

    async def _on_deleted(self, event) -> None:
        ids = list(event.deleted_ids)
        if event.chat_id is None:
            fid = SAVED  # private-chat deletions carry no chat; ids are account-global
        else:
            fid = await self._folder_of(event.chat_id)
            if fid is None:
                return
        marks = ",".join("?" * len(ids))
        await self.db.execute(f"DELETE FROM files WHERE folder_id=? AND message_id IN ({marks})", [fid, *ids])
        await self.db.execute(f"DELETE FROM envelopes WHERE folder_id=? AND message_id IN ({marks})", [fid, *ids])
        self._changed(fid)

    def _changed(self, folder_id: int) -> None:
        bus.publish("files.changed", {"folder_id": folder_id})
        for cb in self.on_change:
            try:
                cb(folder_id)
            except Exception:
                log.exception("inventory change callback failed")

    # ------------------------------------------------------------------ folders
    async def refresh_folders(self) -> list[dict]:
        found = await self.tg.scan_folders()
        now = int(time.time())
        await self.db.execute("INSERT OR IGNORE INTO folders(id, name, position, created_at) VALUES(0, 'Saved Messages', -1, ?)",
                              (now,))
        existing = {r["id"]: r for r in await self.db.fetchall("SELECT id, position FROM folders WHERE id != 0")}
        next_pos = max([r["position"] for r in existing.values()] + [0]) + 1
        seen = set()
        for f in found:
            seen.add(f["id"])
            if f["id"] in existing:
                await self.db.execute("UPDATE folders SET name=?, access_hash=?, username=? WHERE id=?",
                                      (f["name"], f["access_hash"], f["username"], f["id"]))
            else:
                await self.db.execute(
                    "INSERT INTO folders(id, name, access_hash, username, position, created_at) VALUES(?,?,?,?,?,?)",
                    (f["id"], f["name"], f["access_hash"], f["username"], next_pos, now))
                next_pos += 1
        for gone in set(existing) - seen:
            log.info("Folder %s no longer on Telegram; removing from index", gone)
            await self.forget_folder(gone)
        bus.publish("folders.changed")
        return found

    async def add_folder(self, f: dict) -> None:
        pos = (await self.db.scalar("SELECT COALESCE(MAX(position),0)+1 FROM folders")) or 1
        await self.db.execute(
            "INSERT OR REPLACE INTO folders(id, name, access_hash, username, position, created_at) VALUES(?,?,?,?,?,?)",
            (f["id"], f["name"], f["access_hash"], f.get("username"), pos, int(time.time())))
        bus.publish("folders.changed")

    async def forget_folder(self, folder_id: int) -> None:
        for table in ("files", "envelopes", "favorites", "recent", "playback", "trash"):
            await self.db.execute(f"DELETE FROM {table} WHERE folder_id=?", (folder_id,))
        await self.db.execute("DELETE FROM folders WHERE id=?", (folder_id,))
        bus.publish("folders.changed")

    # ------------------------------------------------------------------ files
    def _lock(self, folder_id: int) -> asyncio.Lock:
        return self._folder_locks.setdefault(folder_id, asyncio.Lock())

    async def sync_folder(self, folder_id: int, *, full: bool = False) -> dict:
        """Incremental (new messages) or full (walk history, prune deleted) reconcile."""
        lock = self._lock(folder_id)
        if lock.locked():
            async with lock:  # someone else is scanning; just wait for it
                return {"folder_id": folder_id, "skipped": True}
        async with lock:
            self.scanning.add(folder_id)
            bus.publish("folder.scan", {"folder_id": folder_id, "state": "running", "full": full})
            try:
                peer = await self.tg.peer(folder_id)
                min_id = 0 if full else (await self.db.scalar(
                    "SELECT COALESCE(MAX(message_id),0) FROM files WHERE folder_id=?", (folder_id,)) or 0)
                batch, seen, count, complete = [], set(), 0, True
                async for msg in self.tg.iter_history(peer, min_id=min_id):
                    rec = file_record(folder_id, msg) if msg.media else None
                    if rec is None:
                        continue
                    seen.add(msg.id)
                    batch.append([rec[c] for c in FILE_COLUMNS])
                    count += 1
                    if len(batch) >= 500:
                        await self.db.executemany(UPSERT_SQL, batch)
                        batch.clear()
                        bus.publish("folder.scan", {"folder_id": folder_id, "state": "running", "count": count})
                    if count >= MAX_FILES_PER_FOLDER:
                        complete = False
                        break
                if batch:
                    await self.db.executemany(UPSERT_SQL, batch)
                removed = 0
                if full and complete:
                    known = {r["message_id"] for r in await self.db.fetchall(
                        "SELECT message_id FROM files WHERE folder_id=?", (folder_id,))}
                    stale = list(known - seen)
                    for i in range(0, len(stale), 500):
                        part = stale[i:i + 500]
                        marks = ",".join("?" * len(part))
                        await self.db.execute(f"DELETE FROM files WHERE folder_id=? AND message_id IN ({marks})",
                                              [folder_id, *part])
                    removed = len(stale)
                if full:
                    await self.db.execute("UPDATE folders SET last_scan_at=?, scan_complete=? WHERE id=?",
                                          (int(time.time()), int(complete), folder_id))
                if count or removed:
                    self._changed(folder_id)
                return {"folder_id": folder_id, "added_or_updated": count, "removed": removed, "complete": complete}
            finally:
                self.scanning.discard(folder_id)
                bus.publish("folder.scan", {"folder_id": folder_id, "state": "idle"})

    async def upsert_message(self, folder_id: int, msg) -> dict | None:
        rec = file_record(folder_id, msg)
        if rec:
            await self.db.execute(UPSERT_SQL, [rec[c] for c in FILE_COLUMNS])
            self._changed(folder_id)
        return rec

    async def remove(self, folder_id: int, ids: list[int]) -> None:
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        for table in ("files", "envelopes", "trash"):
            await self.db.execute(f"DELETE FROM {table} WHERE folder_id=? AND message_id IN ({marks})", [folder_id, *ids])
        self._changed(folder_id)

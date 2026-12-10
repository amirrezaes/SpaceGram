"""High-level file operations shared by the web UI, REST API, WebDAV, shares and sync."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from telethon import types

from .config import Settings
from .crypto import tdenc2
from .crypto.vault import Vault
from .db import Database
from .events import bus
from .inventory import Inventory
from .media import guess_mime, kind_for, pick_thumb, probe_video, render_display_jpeg, render_thumbnail, video_thumbnail
from .telegram.service import SAVED, TelegramService

log = logging.getLogger(__name__)

MAX_FILE_SIZE = tdenc2.TELEGRAM_MAX_FILE_SIZE
SORTS = {"name": "name COLLATE NOCASE", "size": "size", "date": "date", "created_at": "date", "kind": "kind"}


class EncryptedUnavailable(Exception):
    """Operation would expose plaintext (or lose the envelope) and is refused."""


class VaultLocked(Exception):
    pass


@dataclass
class OpenFile:
    name: str
    mime: str
    size: int
    encrypted: bool
    reader: Callable[[int, int], AsyncIterator[bytes]]  # (start, end_inclusive) -> chunks
    etag: str


class FileService:
    def __init__(self, settings: Settings, db: Database, tg: TelegramService, inv: Inventory, vault: Vault,
                 bandwidth: "Bandwidth"):
        self.s = settings
        self.db = db
        self.tg = tg
        self.inv = inv
        self.vault = vault
        self.bw = bandwidth
        self._names: dict[tuple[int, int], dict] = {}  # decrypted envelope metadata (memory only)
        self._thumb_locks: dict[tuple[int, int], asyncio.Lock] = {}

    # ------------------------------------------------------------------ queries
    def _decorate(self, row: dict) -> dict:
        row["id"] = row["message_id"]
        if row.get("encrypted"):
            meta = self._names.get((row["folder_id"], row["message_id"]))
            if meta:
                row["name"] = meta["name"]
                row["mime_type"] = meta["mime"]
                row["size"] = meta["size"]
                row["kind"] = kind_for(meta["mime"], meta["name"])
                row["unlocked"] = True
            else:
                row["unlocked"] = False
        return row

    async def list(self, folder_id: int | None, *, search: str | None = None, kind: str | None = None,
                   sort: str = "date", order: str = "desc", limit: int = 200, offset: int = 0,
                   mime: str | None = None, after: int | None = None, before: int | None = None,
                   size_min: int | None = None, size_max: int | None = None,
                   favorites: bool = False, max_id: int | None = None) -> tuple[list[dict], int]:
        where, params = ["NOT EXISTS (SELECT 1 FROM trash t WHERE t.folder_id=f.folder_id AND t.message_id=f.message_id)"], []
        if folder_id is not None:
            where.append("f.folder_id=?")
            params.append(folder_id)
        if search:
            terms = " ".join('"' + t.replace('"', '""') + '"*' for t in search.split() if t)
            if terms:
                where.append("f.rowid IN (SELECT rowid FROM files_fts WHERE files_fts MATCH ?)")
                params.append(terms)
        if kind:
            where.append("f.kind=?")
            params.append(kind)
        if mime:
            where.append("f.mime_type LIKE ?")
            params.append(f"%{mime}%")
        for clause, val in (("f.date>=?", after), ("f.date<=?", before), ("f.size>=?", size_min),
                            ("f.size<=?", size_max), ("f.message_id<?", max_id)):
            if val is not None:
                where.append(clause)
                params.append(val)
        if favorites:
            where.append("EXISTS (SELECT 1 FROM favorites v WHERE v.folder_id=f.folder_id AND v.message_id=f.message_id)")
        sql_where = " AND ".join(where)
        total = await self.db.scalar(f"SELECT COUNT(*) FROM files f WHERE {sql_where}", params)
        col = SORTS.get(sort, "date")
        direction = "ASC" if order.lower() == "asc" else "DESC"
        rows = await self.db.fetchall(
            f"""SELECT f.*, fo.name AS folder_name,
                   EXISTS(SELECT 1 FROM favorites v WHERE v.folder_id=f.folder_id AND v.message_id=f.message_id) AS favorite
                FROM files f LEFT JOIN folders fo ON fo.id=f.folder_id
                WHERE {sql_where} ORDER BY {col} {direction}, f.message_id DESC LIMIT ? OFFSET ?""",
            [*params, limit, offset])
        return [self._decorate(r) for r in rows], total

    async def get(self, folder_id: int, message_id: int) -> dict:
        row = await self.db.fetchone(
            """SELECT f.*, fo.name AS folder_name,
                 EXISTS(SELECT 1 FROM favorites v WHERE v.folder_id=f.folder_id AND v.message_id=f.message_id) AS favorite
               FROM files f LEFT JOIN folders fo ON fo.id=f.folder_id WHERE f.folder_id=? AND f.message_id=?""",
            (folder_id, message_id))
        if not row:
            msg = await self.tg.get_message(folder_id, message_id)
            rec = await self.inv.upsert_message(folder_id, msg)
            if not rec:
                raise FileNotFoundError("Not a file")
            return await self.get(folder_id, message_id)
        return self._decorate(row)

    async def find_message_folder(self, message_id: int) -> int | None:
        """REST compatibility: locate a message id when folder_id was omitted."""
        rows = await self.db.fetchall("SELECT folder_id FROM files WHERE message_id=?", (message_id,))
        if len(rows) == 1:
            return rows[0]["folder_id"]
        return SAVED if not rows or any(r["folder_id"] == SAVED for r in rows) else rows[0]["folder_id"]

    # ------------------------------------------------------------------ envelopes
    async def envelope(self, folder_id: int, message_id: int, msg: types.Message | None = None) -> tdenc2.Header:
        row = await self.db.fetchone("SELECT header FROM envelopes WHERE folder_id=? AND message_id=?",
                                     (folder_id, message_id))
        if row:
            return tdenc2.Header.parse(row["header"])
        msg = msg or await self.tg.get_message(folder_id, message_id)
        head = b"".join([c async for c in self.tg.iter_range(msg, 0, min(msg.file.size, tdenc2.MAX_HEADER_LENGTH) - 1)])
        length = tdenc2.Header.peek_length(head)
        header = tdenc2.Header.parse(head[:length])
        await self.db.execute(
            "INSERT OR REPLACE INTO envelopes(folder_id, message_id, header, plaintext_size, slot_kinds) VALUES(?,?,?,?,?)",
            (folder_id, message_id, header.raw, header.plaintext_length, json.dumps(sorted(header.kinds()))))
        return header

    def _open_header(self, header: tdenc2.Header, passphrase: str | None):
        vk = self.vault.master_key if self.vault.unlocked else None
        if vk is None and not passphrase:
            raise VaultLocked("Unlock the vault (or supply the file passphrase) to open this file")
        try:
            return tdenc2.open_header(header.raw, vault_key=vk, passphrase=passphrase.encode() if passphrase else None)
        except tdenc2.WrongKey:
            raise VaultLocked("The vault key or passphrase does not open this file")

    async def identify_encrypted(self, folder_id: int | None = None, budget_s: float = 60) -> int:
        """Fetch/cached headers of encrypted files and decrypt their names (vault must be unlocked)."""
        if not self.vault.unlocked:
            return 0
        deadline = time.monotonic() + budget_s
        sql = "SELECT folder_id, message_id FROM files WHERE encrypted=1"
        params: list = []
        if folder_id is not None:
            sql += " AND folder_id=?"
            params.append(folder_id)
        n = 0
        for r in await self.db.fetchall(sql, params):
            key = (r["folder_id"], r["message_id"])
            if key in self._names:
                continue
            if time.monotonic() > deadline:
                break
            try:
                header = await self.envelope(*key)
                _, _, meta = tdenc2.open_header(header.raw, vault_key=self.vault.master_key)
            except (tdenc2.EnvelopeError, FileNotFoundError) as exc:
                log.debug("Could not identify %s: %s", key, exc)
                continue
            except Exception as exc:
                log.info("Envelope fetch failed for %s: %s", key, exc)
                continue
            self._names[key] = {"name": meta.original_name if meta else f"protected-{key[1]}",
                                "mime": meta.mime_type if meta else "application/octet-stream",
                                "size": header.plaintext_length, "sync_path": meta.sync_path if meta else None}
            n += 1
        if n:
            bus.publish("files.changed", {"folder_id": folder_id})
        return n

    def forget_decrypted(self) -> None:
        self._names.clear()

    def decrypted_meta(self, folder_id: int, message_id: int) -> dict | None:
        return self._names.get((folder_id, message_id))

    # ------------------------------------------------------------------ reading
    async def open(self, folder_id: int, message_id: int, *, passphrase: str | None = None,
                   allow_encrypted: bool = True) -> OpenFile:
        msg = await self.tg.get_message(folder_id, message_id)
        row = await self.get(folder_id, message_id)
        etag = f'"td-{message_id}-{msg.file.size}-{int(msg.edit_date.timestamp()) if msg.edit_date else 0}"'
        if not row["encrypted"]:
            async def plain(start: int, end: int) -> AsyncIterator[bytes]:
                async for chunk in self.tg.iter_range(msg, start, end):
                    await self.bw.account(down=len(chunk))
                    yield chunk
            return OpenFile(row["name"], row["mime_type"] or guess_mime(row["name"]), msg.file.size, False, plain, etag)
        if not allow_encrypted:
            raise EncryptedUnavailable("This file is encrypted")
        header = await self.envelope(folder_id, message_id, msg)
        header, content_key, meta = self._open_header(header, passphrase)
        name = meta.original_name if meta else f"protected-{message_id}.bin"
        mime = meta.mime_type if meta else "application/octet-stream"

        async def decrypted(start: int, end: int) -> AsyncIterator[bytes]:
            first, last = start // header.chunk_size, end // header.chunk_size
            c_start, _ = tdenc2.record_span(header, first)
            l_start, l_len = tdenc2.record_span(header, last)
            index, buf, pos = first, bytearray(), first * header.chunk_size
            async for chunk in self.tg.iter_range(msg, c_start, l_start + l_len - 1):
                await self.bw.account(down=len(chunk))
                buf += chunk
                while index <= last:
                    rs, rl = tdenc2.record_span(header, index)
                    if len(buf) < rl:
                        break
                    plain = tdenc2.decrypt_record(header, content_key, index, bytes(buf[:rl]))
                    del buf[:rl]
                    lo, hi = max(start - pos, 0), min(end - pos + 1, len(plain))
                    pos += len(plain)
                    index += 1
                    if lo < hi:
                        yield plain[lo:hi]
        return OpenFile(name, mime, header.plaintext_length, True, decrypted, etag)

    async def read_all(self, folder_id: int, message_id: int, limit: int = 64 << 20, **kw) -> tuple[OpenFile, bytes]:
        f = await self.open(folder_id, message_id, **kw)
        if f.size > limit:
            raise ValueError("File is too large for this operation")
        data = b"".join([c async for c in f.reader(0, f.size - 1)]) if f.size else b""
        return f, data

    async def download_to(self, folder_id: int, message_id: int, dest: Path, *, passphrase: str | None = None,
                          progress: Callable[[int, int], Any] | None = None, verify_full: bool = True) -> int:
        """Download to ``dest`` atomically; encrypted files are fully verified before publishing."""
        msg = await self.tg.get_message(folder_id, message_id)
        row = await self.get(folder_id, message_id)
        tmp = dest.with_name(f".{dest.name}.tdpart")
        dest.parent.mkdir(parents=True, exist_ok=True)
        done = 0
        try:
            with open(tmp, "wb") as fh:
                if row["encrypted"]:
                    vk = self.vault.master_key if self.vault.unlocked else None
                    if vk is None and not passphrase:
                        raise VaultLocked("[VAULT_LOCKED] Unlock the vault to download this file")
                    dec = tdenc2.Decryptor(vault_key=vk, passphrase=passphrase.encode() if passphrase else None)
                    total = msg.file.size
                    async for chunk in self.tg.iter_range(msg, 0, total - 1):
                        await self.bw.account(down=len(chunk))
                        out = dec.update(chunk)
                        if out:
                            await asyncio.to_thread(fh.write, out)
                        done += len(chunk)
                        if progress:
                            await _maybe(progress(done, total))
                    dec.finalize()
                else:
                    total = msg.file.size
                    async for chunk in self.tg.iter_range(msg, 0, total - 1):
                        await self.bw.account(down=len(chunk))
                        await asyncio.to_thread(fh.write, chunk)
                        done += len(chunk)
                        if progress:
                            await _maybe(progress(done, total))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        return done

    # ------------------------------------------------------------------ uploading
    async def upload_path(self, path: Path, folder_id: int, *, name: str | None = None, mime: str | None = None,
                          protection: str = "standard", passphrase: str | None = None, caption: str | None = None,
                          video_mode: str = "media", sync_path: str | None = None,
                          progress: Callable[[int, int], Any] | None = None) -> dict:
        name = (name or path.name or "file")[:255]
        size = path.stat().st_size
        mime = mime or guess_mime(name)
        if size == 0 and protection == "standard":
            raise ValueError("Telegram does not accept empty files")
        encrypt = protection in ("vault", "passphrase", "vault_and_passphrase")
        thumb, attrs, as_media = None, [], False

        async def counted(done: int, total: int):
            await self.bw.account(up=0)  # throttle point
            if progress:
                await _maybe(progress(done, total))

        if encrypt:
            vk = None
            if protection in ("vault", "vault_and_passphrase"):
                if not self.vault.unlocked:
                    raise VaultLocked("[VAULT_LOCKED] Upload paused until the vault is unlocked")
                vk = self.vault.master_key
            pp = None
            if protection in ("passphrase", "vault_and_passphrase"):
                if not passphrase:
                    raise ValueError("[KEY_REQUIRED] A file passphrase is required")
                pp = passphrase.encode()
            meta = tdenc2.ProtectedMetadata(name, mime, sync_path)
            enc = await asyncio.to_thread(tdenc2.Encryptor, size, vault_key=vk, passphrase=pp, metadata=meta)
            if enc.ciphertext_length > MAX_FILE_SIZE:
                raise ValueError(f"Encrypted size exceeds Telegram's {MAX_FILE_SIZE} byte limit")
            reader = _EncryptingReader(path, enc)
            remote_name = f"tdrive_{_b64(enc.file_uuid)[:32]}.tdenc"
            input_file = await self.tg.upload_parts(reader.read, enc.ciphertext_length, remote_name,
                                                    self._bw_progress(counted))
            msg = await self.tg.send_uploaded(folder_id, input_file, name=remote_name, mime="application/octet-stream",
                                              caption=tdenc2.ENCRYPTED_CAPTION)
            await self.db.execute(
                "INSERT OR REPLACE INTO envelopes(folder_id, message_id, header, plaintext_size, slot_kinds) VALUES(?,?,?,?,?)",
                (folder_id, msg.id, enc.header_bytes(), size, json.dumps(sorted(enc.header.kinds()))))
            self._names[(folder_id, msg.id)] = {"name": name, "mime": mime, "size": size, "sync_path": sync_path}
        else:
            if size > MAX_FILE_SIZE:
                raise ValueError(f"File exceeds Telegram's {MAX_FILE_SIZE} byte limit")
            if mime.startswith("video/") and video_mode == "media":
                info = await probe_video(path)
                if info:
                    as_media = True
                    attrs.append(types.DocumentAttributeVideo(duration=info["duration"], w=info["width"],
                                                              h=info["height"], supports_streaming=info["streamable"]))
                    thumb = await video_thumbnail(path, min(1.0, info["duration"] / 2))
            elif mime.startswith("audio/"):
                as_media = video_mode == "media"
            fh = open(path, "rb")
            try:
                async def read(n: int) -> bytes:
                    return await asyncio.to_thread(fh.read, n)
                input_file = await self.tg.upload_parts(read, size, name, self._bw_progress(counted))
            finally:
                fh.close()
            msg = await self.tg.send_uploaded(folder_id, input_file, name=name, mime=mime,
                                              caption=caption if caption is not None else "",
                                              as_media=as_media, attributes=attrs, thumb=thumb)
        rec = await self.inv.upsert_message(folder_id, msg)
        return self._decorate(dict(rec, folder_id=folder_id)) if rec else {"message_id": msg.id, "folder_id": folder_id}

    def _bw_progress(self, inner: Callable):
        last = [0]

        async def cb(done: int, total: int):
            delta = done - last[0]
            last[0] = done
            await self.bw.account(up=delta)
            await inner(done, total)
        return cb

    # ------------------------------------------------------------------ mutations
    async def rename(self, folder_id: int, message_id: int, new_name: str) -> dict:
        row = await self.get(folder_id, message_id)
        if row["encrypted"]:
            raise EncryptedUnavailable("[ENCRYPTED_RENAME_UNAVAILABLE] Encrypted files keep their protected name")
        new_name = new_name.strip()
        if not new_name or len(new_name) > 1024 or "\n" in new_name:
            raise ValueError("Invalid file name")
        msg = await self.tg.edit_caption(folder_id, message_id, new_name)
        await self.inv.upsert_message(folder_id, msg)
        return await self.get(folder_id, message_id)

    async def copy(self, source: int, target: int, ids: list[int]) -> list[dict]:
        msgs = await self.tg.forward(source, target, ids)
        out = []
        for old_id, m in zip(ids, msgs):
            rec = await self.inv.upsert_message(target, m)
            env = await self.db.fetchone("SELECT * FROM envelopes WHERE folder_id=? AND message_id=?", (source, old_id))
            if env:
                await self.db.execute(
                    "INSERT OR REPLACE INTO envelopes(folder_id, message_id, header, plaintext_size, slot_kinds) VALUES(?,?,?,?,?)",
                    (target, m.id, env["header"], env["plaintext_size"], env["slot_kinds"]))
                if (source, old_id) in self._names:
                    self._names[(target, m.id)] = self._names[(source, old_id)]
            if rec:
                out.append(self._decorate(dict(rec)))
        return out

    async def move(self, source: int, target: int, ids: list[int]) -> list[dict]:
        if source == target:
            return []
        out = await self.copy(source, target, ids)
        await self.tg.delete_messages(source, ids)
        for old, new in zip(ids, out):
            for table in ("favorites", "playback", "recent"):
                await self.db.execute(f"UPDATE OR IGNORE {table} SET folder_id=?, message_id=? WHERE folder_id=? AND message_id=?",
                                      (target, new["message_id"], source, old))
        await self.inv.remove(source, ids)
        return out

    async def delete(self, folder_id: int, ids: list[int], *, permanent: bool = False) -> dict:
        grace_days = int(await self.db.get("settings.trash_days", 7))
        if permanent or grace_days <= 0:
            await self.tg.delete_messages(folder_id, ids)
            await self.inv.remove(folder_id, ids)
            for table in ("favorites", "playback", "recent"):
                marks = ",".join("?" * len(ids))
                await self.db.execute(f"DELETE FROM {table} WHERE folder_id=? AND message_id IN ({marks})", [folder_id, *ids])
            return {"deleted": len(ids), "trashed": 0}
        now = int(time.time())
        for mid in ids:
            row = await self.db.fetchone("SELECT name, size FROM files WHERE folder_id=? AND message_id=?", (folder_id, mid))
            await self.db.execute(
                "INSERT OR REPLACE INTO trash(folder_id, message_id, name, size, requested_at, delete_after) VALUES(?,?,?,?,?,?)",
                (folder_id, mid, row["name"] if row else str(mid), row["size"] if row else 0, now, now + grace_days * 86400))
        bus.publish("files.changed", {"folder_id": folder_id})
        return {"deleted": 0, "trashed": len(ids)}

    async def restore(self, items: list[tuple[int, int]]) -> None:
        for fid, mid in items:
            await self.db.execute("DELETE FROM trash WHERE folder_id=? AND message_id=?", (fid, mid))
        bus.publish("files.changed", {"folder_id": None})

    async def purge_due_trash(self, everything: bool = False) -> int:
        cond = "" if everything else "WHERE delete_after <= ?"
        rows = await self.db.fetchall(f"SELECT folder_id, message_id FROM trash {cond}", [] if everything else [int(time.time())])
        by_folder: dict[int, list[int]] = {}
        for r in rows:
            by_folder.setdefault(r["folder_id"], []).append(r["message_id"])
        for fid, ids in by_folder.items():
            try:
                await self.delete(fid, ids, permanent=True)
            except Exception as exc:
                log.warning("Trash purge failed for folder %s: %s", fid, exc)
        return len(rows)

    # ------------------------------------------------------------------ thumbnails / previews
    async def thumbnail(self, folder_id: int, message_id: int) -> bytes | None:
        row = await self.get(folder_id, message_id)
        if row["encrypted"]:
            return None
        path = self.s.thumb_dir / f"{folder_id}_{message_id}_{row['media_id']}.jpg"
        if path.exists():
            return path.read_bytes()
        neg = path.with_suffix(".none")
        if neg.exists():
            return None
        lock = self._thumb_locks.setdefault((folder_id, message_id), asyncio.Lock())
        async with lock:
            if path.exists():
                return path.read_bytes()
            data = None
            try:
                msg = await self.tg.get_message(folder_id, message_id)
                t = pick_thumb(msg)
                raw = await self.tg.download_thumb(msg, t) if t is not None else None
                if raw:
                    data = await asyncio.to_thread(render_thumbnail, raw)
                elif row["kind"] == "image" and row["size"] <= 16 << 20:
                    _, raw = await self.read_all(folder_id, message_id, limit=16 << 20)
                    data = await asyncio.to_thread(render_thumbnail, raw)
            except Exception as exc:
                log.debug("Thumbnail failed for %s/%s: %s", folder_id, message_id, exc)
            if data:
                path.write_bytes(data)
                self._trim_thumb_cache()
            else:
                neg.touch()
            return data

    def _trim_thumb_cache(self) -> None:
        limit = self.s.thumbnail_cache_mb << 20
        files = sorted(self.s.thumb_dir.glob("*.jpg"), key=lambda p: p.stat().st_atime)
        total = sum(p.stat().st_size for p in files)
        while files and total > limit:
            p = files.pop(0)
            total -= p.stat().st_size
            p.unlink(missing_ok=True)

    async def display_image(self, folder_id: int, message_id: int, passphrase: str | None = None) -> bytes:
        """JPEG rendition for formats browsers cannot show (HEIC/HEIF/TIFF)."""
        _, raw = await self.read_all(folder_id, message_id, limit=64 << 20, passphrase=passphrase)
        return await asyncio.to_thread(render_display_jpeg, raw)

    # ------------------------------------------------------------------ zip
    async def zip_stream(self, items: list[tuple[int, int]], max_bytes: int = 4 << 30) -> AsyncIterator[bytes]:
        """Stream a ZIP (stored, zip64) of plain files without buffering them all."""
        entries, total, names = [], 0, {}
        for fid, mid in items:
            row = await self.get(fid, mid)
            if row["encrypted"] and not self.vault.unlocked:
                raise EncryptedUnavailable("Unlock the vault to include encrypted files")
            name = row["name"]
            base, ext = os.path.splitext(name)
            n = names.get(name.lower(), 0)
            names[name.lower()] = n + 1
            if n:
                name = f"{base} ({n + 1}){ext}"
            entries.append((fid, mid, name))
            total += row["size"]
        if total > max_bytes:
            raise ValueError("Selection is too large for one archive")
        sink = _QueueSink()
        loop = asyncio.get_running_loop()

        async def produce():
            try:
                zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
                for fid, mid, name in entries:
                    f = await self.open(fid, mid)
                    zi = zipfile.ZipInfo(name, time.localtime()[:6])
                    with zf.open(zi, "w", force_zip64=True) as w:
                        if f.size:
                            async for chunk in f.reader(0, f.size - 1):
                                w.write(chunk)
                                await sink.drain()
                zf.close()
                await sink.finish()
            except BaseException as exc:
                sink.fail(exc)
                raise

        task = loop.create_task(produce())
        try:
            async for chunk in sink:
                yield chunk
            await task
        finally:
            task.cancel()

    # ------------------------------------------------------------------ workspace
    async def set_favorite(self, folder_id: int, message_id: int, on: bool) -> None:
        if on:
            await self.db.execute("INSERT OR IGNORE INTO favorites VALUES(?,?,?)", (folder_id, message_id, int(time.time())))
        else:
            await self.db.execute("DELETE FROM favorites WHERE folder_id=? AND message_id=?", (folder_id, message_id))

    async def touch_recent(self, folder_id: int, message_id: int) -> None:
        await self.db.execute("INSERT OR REPLACE INTO recent VALUES(?,?,?)", (folder_id, message_id, int(time.time())))
        await self.db.execute("DELETE FROM recent WHERE opened_at < (SELECT opened_at FROM recent ORDER BY opened_at DESC LIMIT 1 OFFSET 200)")

    async def storage_stats(self) -> dict:
        totals = await self.db.fetchone("SELECT COUNT(*) AS files, COALESCE(SUM(size),0) AS bytes FROM files")
        folders = await self.db.fetchall(
            """SELECT fo.id, fo.name, COUNT(f.message_id) AS file_count, COALESCE(SUM(f.size),0) AS size_bytes
               FROM folders fo LEFT JOIN files f ON f.folder_id=fo.id GROUP BY fo.id ORDER BY size_bytes DESC""")
        kinds = await self.db.fetchall(
            "SELECT kind, COUNT(*) AS file_count, COALESCE(SUM(size),0) AS size_bytes FROM files GROUP BY kind ORDER BY size_bytes DESC")
        mimes = await self.db.fetchall(
            """SELECT COALESCE(mime_type,'unknown') AS mime_type, COUNT(*) AS file_count, COALESCE(SUM(size),0) AS size_bytes
               FROM files GROUP BY mime_type ORDER BY size_bytes DESC LIMIT 25""")
        largest = await self.db.fetchall("SELECT * FROM files ORDER BY size DESC LIMIT 20")
        incomplete = await self.db.scalar("SELECT COUNT(*) FROM folders WHERE scan_complete=0")
        return {"total_storage_used_bytes": totals["bytes"], "total_file_count": totals["files"],
                "complete": not incomplete, "folders": folders, "kinds": kinds, "mime_types": mimes,
                "largest": [self._decorate(r) for r in largest]}

    async def duplicates(self) -> list[dict]:
        groups = await self.db.fetchall(
            """SELECT uploaded_name, size, COUNT(*) AS n FROM files WHERE encrypted=0
               GROUP BY uploaded_name, size HAVING n > 1 ORDER BY size * (n - 1) DESC LIMIT 500""")
        out = []
        for g in groups:
            files = await self.db.fetchall(
                "SELECT f.*, fo.name AS folder_name FROM files f LEFT JOIN folders fo ON fo.id=f.folder_id "
                "WHERE uploaded_name=? AND size=? ORDER BY date", (g["uploaded_name"], g["size"]))
            out.append({"name": g["uploaded_name"], "size": g["size"], "count": g["n"],
                        "wasted_bytes": g["size"] * (g["n"] - 1), "files": [self._decorate(f) for f in files]})
        return out

    async def empty_folders(self) -> list[dict]:
        return await self.db.fetchall(
            """SELECT fo.id, fo.name FROM folders fo WHERE fo.id != 0 AND fo.scan_complete=1
               AND NOT EXISTS (SELECT 1 FROM files f WHERE f.folder_id=fo.id)""")


async def _maybe(r):
    if asyncio.iscoroutine(r):
        await r


def _b64(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class _EncryptingReader:
    """Async ``read(n)`` over a plaintext file, emitting the TDENC2 ciphertext stream."""

    def __init__(self, path: Path, enc: tdenc2.Encryptor):
        self.fh = open(path, "rb")
        self.enc = enc
        self.buf = bytearray(enc.header_bytes())
        self.eof = False

    async def read(self, n: int) -> bytes:
        while len(self.buf) < n and not self.eof:
            block = await asyncio.to_thread(self.fh.read, max(n, tdenc2.DEFAULT_CHUNK_SIZE))
            if block:
                self.buf += self.enc.update(block)
            else:
                self.buf += self.enc.finalize()
                self.eof = True
                self.fh.close()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


class _QueueSink:
    """Write-only file object feeding an async iterator (for streaming zipfile output)."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue(maxsize=16)
        self.pending = bytearray()
        self.pos = 0
        self.error: BaseException | None = None

    def write(self, b) -> int:
        self.pending += b
        self.pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self.pos

    def flush(self) -> None:
        pass

    async def drain(self) -> None:
        if len(self.pending) >= 256 * 1024:
            await self.q.put(bytes(self.pending))
            self.pending.clear()

    async def finish(self) -> None:
        if self.pending:
            await self.q.put(bytes(self.pending))
            self.pending.clear()
        await self.q.put(None)

    def fail(self, exc: BaseException) -> None:
        self.error = exc
        try:
            self.q.put_nowait(None)
        except asyncio.QueueFull:
            pass

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        item = await self.q.get()
        if item is None:
            if self.error is not None:
                raise RuntimeError(f"Archive aborted: {self.error}")
            raise StopAsyncIteration
        return item

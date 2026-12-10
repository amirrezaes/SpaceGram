"""Folder Sync: map a directory under TGDRIVE_SYNC_ROOT to one Telegram folder.

The remote tree is read from the live inventory index (kept current by Telegram
updates) after an incremental catch-up, instead of re-walking channel history on
every cycle.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from pathlib import Path

from watchfiles import awatch

from ..config import Settings
from ..db import Database
from ..events import bus
from ..files import FileService
from ..inventory import Inventory
from ..telegram.service import TelegramService
from . import planner
from .planner import LocalEntry, MassDeletion, Op, Preferences, RemoteEntry, SyncedEntry

log = logging.getLogger(__name__)

TICK = 30
INCREMENTAL_REMOTE_EVERY = 300
FULL_REHASH_EVERY = 6 * 3600
DIRECTIONS = ("upload_only", "download_only", "bidirectional")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def remote_fingerprint(row: dict) -> str:
    raw = f"{row['size']}:{row['date']}:{row['edit_date']}:{row['message_id']}:{row['media_id']}"
    return "v2:" + hashlib.sha256(raw.encode()).hexdigest()


class SyncEngine:
    def __init__(self, settings: Settings, db: Database, tg: TelegramService, inv: Inventory, files: FileService):
        self.s = settings
        self.db = db
        self.tg = tg
        self.inv = inv
        self.files = files
        self._trigger = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._watch_stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self.pair_status: dict[int, dict] = {}
        self._last_remote: dict[int, float] = {}
        self._last_rehash: dict[int, float] = {}
        self._dirty_local: set[int] = set()
        inv.on_change.append(self._remote_changed)

    # ------------------------------------------------------------------ settings
    async def settings(self) -> dict:
        return {"enabled": bool(await self.db.get("sync.enabled", False)),
                "scanner": await self.db.get("sync.scanner", "full"),
                "debounce_ms": int(await self.db.get("sync.debounce_ms", 3000)),
                "sync_root": str(self.s.sync_root)}

    async def update_settings(self, enabled: bool | None = None, scanner: str | None = None,
                              debounce_ms: int | None = None) -> dict:
        if enabled is not None:
            await self.db.set("sync.enabled", bool(enabled))
        if scanner is not None:
            if scanner not in ("full", "incremental"):
                raise ValueError("scanner must be full or incremental")
            await self.db.set("sync.scanner", scanner)
        if debounce_ms is not None:
            await self.db.set("sync.debounce_ms", max(250, min(60_000, int(debounce_ms))))
        await self.restart_watcher()
        self.trigger()
        return await self.settings()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        self._watch_task = asyncio.create_task(self._watcher())

    async def stop(self) -> None:
        for t in (self._task, self._watch_task):
            if t:
                t.cancel()

    def trigger(self) -> None:
        self._trigger.set()

    def _remote_changed(self, folder_id: int) -> None:
        for pid, st in self.pair_status.items():
            if st.get("channel_id") == folder_id and st.get("phase") not in ("scanning", "syncing"):
                self._last_remote.pop(pid, None)
                self.trigger()

    async def restart_watcher(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
        self._watch_task = asyncio.create_task(self._watcher())

    async def _watcher(self) -> None:
        settings = await self.settings()
        if not settings["enabled"]:
            return
        pairs = await self.db.fetchall("SELECT id, local_path FROM sync_pairs WHERE is_active=1")
        roots = {p["local_path"]: p["id"] for p in pairs if Path(p["local_path"]).is_dir()}
        if not roots:
            return
        try:
            async for changes in awatch(*roots, debounce=settings["debounce_ms"], recursive=True):
                relevant = False
                for _, path in changes:
                    if path.endswith(planner.TEMP_SUFFIXES):
                        continue
                    for root, pid in roots.items():
                        if path.startswith(root):
                            self._dirty_local.add(pid)
                            relevant = True
                if relevant:
                    self.trigger()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Sync watcher stopped: %s", exc)

    async def _loop(self) -> None:
        self.trigger()
        while True:
            try:
                await asyncio.wait_for(self._trigger.wait(), TICK)
            except asyncio.TimeoutError:
                pass
            self._trigger.clear()
            try:
                if (await self.settings())["enabled"]:
                    await self.run_all()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Sync cycle failed")

    async def run_all(self) -> None:
        async with self._lock:
            for pair in await self.db.fetchall("SELECT * FROM sync_pairs WHERE is_active=1 ORDER BY id"):
                await self._run_pair(pair)

    def _status(self, pair: dict, **kw) -> None:
        st = self.pair_status.setdefault(pair["id"], {"pair_id": pair["id"], "channel_id": pair["channel_id"]})
        st.update(kw, last_checked_at=int(time.time()))
        bus.publish("sync.status", st)

    # ------------------------------------------------------------------ pairs CRUD
    def _validate_local(self, local_path: str) -> Path:
        root = self.s.sync_root.resolve()
        p = Path(local_path)
        p = (root / p).resolve() if not p.is_absolute() else p.resolve()
        if p == root or root not in p.parents:
            raise ValueError(f"Sync folders must be inside {root}")
        return p

    async def add_pair(self, local_path: str, channel_id: int, label: str | None, direction: str,
                       preferences: dict | None, encryption: str = "standard", active: bool = False) -> dict:
        if direction not in DIRECTIONS:
            raise ValueError("Invalid direction")
        if encryption not in ("standard", "vault"):
            raise ValueError("encryption must be standard or vault")
        p = self._validate_local(local_path)
        p.mkdir(parents=True, exist_ok=True)
        folder = await self.db.fetchone("SELECT name FROM folders WHERE id=?", (channel_id,))
        if not folder or channel_id == 0:
            raise ValueError("Choose a Telegram channel folder (Saved Messages cannot be synced)")
        for other in await self.db.fetchall("SELECT local_path, channel_id FROM sync_pairs"):
            o = Path(other["local_path"])
            if other["channel_id"] == channel_id:
                raise ValueError("That Telegram folder is already mapped")
            if o == p or o in p.parents or p in o.parents:
                raise ValueError("Mapped folders cannot overlap or be nested")
        prefs = Preferences.from_dict(preferences)
        cur = await self.db.execute(
            "INSERT INTO sync_pairs(local_path, channel_id, label, direction, is_active, preferences, encryption, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(p), channel_id, label or folder["name"], direction, int(active), json.dumps(prefs.to_dict()),
             encryption, int(time.time())))
        await self.restart_watcher()
        self.trigger()
        return await self.get_pair(cur.lastrowid)

    async def update_pair(self, pair_id: int, **fields) -> dict:
        allowed = {}
        if "direction" in fields and fields["direction"] is not None:
            if fields["direction"] not in DIRECTIONS:
                raise ValueError("Invalid direction")
            allowed["direction"] = fields["direction"]
        if fields.get("preferences") is not None:
            allowed["preferences"] = json.dumps(Preferences.from_dict(fields["preferences"]).to_dict())
        if fields.get("label") is not None:
            allowed["label"] = fields["label"]
        if fields.get("encryption") is not None:
            allowed["encryption"] = fields["encryption"]
        if fields.get("is_active") is not None:
            allowed["is_active"] = int(fields["is_active"])
        if allowed:
            sets = ",".join(f"{k}=?" for k in allowed)
            await self.db.execute(f"UPDATE sync_pairs SET {sets} WHERE id=?", [*allowed.values(), pair_id])
        await self.restart_watcher()
        self.trigger()
        return await self.get_pair(pair_id)

    async def remove_pair(self, pair_id: int) -> None:
        async with self._lock:
            await self.db.execute("DELETE FROM sync_pairs WHERE id=?", (pair_id,))
            self.pair_status.pop(pair_id, None)
        await self.restart_watcher()

    async def get_pair(self, pair_id: int) -> dict:
        row = await self.db.fetchone("SELECT * FROM sync_pairs WHERE id=?", (pair_id,))
        if not row:
            raise FileNotFoundError("Unknown sync pair")
        return self._pair_public(row)

    def _pair_public(self, row: dict) -> dict:
        row = dict(row)
        row["preferences"] = json.loads(row["preferences"])
        row["status"] = self.pair_status.get(row["id"], {"phase": "idle"})
        return row

    async def list_pairs(self) -> list[dict]:
        rows = await self.db.fetchall("SELECT * FROM sync_pairs ORDER BY id")
        out = []
        for r in rows:
            p = self._pair_public(r)
            p["conflicts"] = await self.db.scalar("SELECT COUNT(*) FROM sync_state WHERE pair_id=? AND status='conflict'", (r["id"],))
            p["synced_files"] = await self.db.scalar("SELECT COUNT(*) FROM sync_state WHERE pair_id=? AND status='synced'", (r["id"],))
            out.append(p)
        return out

    async def conflicts(self) -> list[dict]:
        return await self.db.fetchall(
            "SELECT s.pair_id, s.relative_path, s.detail, p.label, p.local_path FROM sync_state s "
            "JOIN sync_pairs p ON p.id=s.pair_id WHERE s.status='conflict' ORDER BY s.pair_id, s.relative_path")

    async def resolve(self, pair_id: int, path: str, resolution: str) -> None:
        if resolution not in ("keep_local", "keep_remote", "keep_both"):
            raise ValueError("Invalid resolution")
        await self.db.execute("UPDATE sync_state SET status=? WHERE pair_id=? AND relative_path=? AND status='conflict'",
                              (resolution, pair_id, path))
        await self._log(pair_id, "resolve_conflict", path, resolution)
        self.trigger()

    async def log_entries(self, limit: int = 100, pair_id: int | None = None) -> list[dict]:
        limit = max(1, min(500, limit))
        if pair_id:
            return await self.db.fetchall("SELECT * FROM sync_log WHERE pair_id=? ORDER BY id DESC LIMIT ?", (pair_id, limit))
        return await self.db.fetchall("SELECT * FROM sync_log ORDER BY id DESC LIMIT ?", (limit,))

    async def _log(self, pair_id: int | None, action: str, path: str | None, detail: str = "") -> None:
        cur = await self.db.execute("INSERT INTO sync_log(pair_id, action, relative_path, detail, created_at) VALUES(?,?,?,?,?)",
                                    (pair_id, action, path, detail[:2000], int(time.time())))
        if cur.lastrowid % 100 == 0:
            await self.db.execute("DELETE FROM sync_log WHERE id < ?", (cur.lastrowid - 10_000,))
        bus.publish("sync.operation", {"pair_id": pair_id, "action": action, "path": path, "detail": detail})

    # ------------------------------------------------------------------ trees
    async def _synced_tree(self, pair_id: int) -> dict[str, SyncedEntry]:
        rows = await self.db.fetchall("SELECT * FROM sync_state WHERE pair_id=?", (pair_id,))
        return {r["relative_path"]: SyncedEntry(r["relative_path"], r["local_hash"], r["remote_hash"], r["file_size"],
                                                r["message_id"], r["status"]) for r in rows}

    async def _local_tree(self, root: Path, prefs: Preferences, synced: dict[str, SyncedEntry],
                          reuse: bool) -> dict[str, LocalEntry]:
        records = {}
        if reuse:
            for r in await self.db.fetchall("SELECT relative_path, local_hash, file_size, local_mtime, status FROM sync_state "
                                            "WHERE pair_id=(SELECT id FROM sync_pairs WHERE local_path=?)", (str(root),)):
                records[r["relative_path"]] = r

        def walk() -> dict[str, LocalEntry]:
            out: dict[str, LocalEntry] = {}
            now = time.time()
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
                rel_dir = "" if rel_dir == "." else rel_dir
                dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))
                               and not planner.ignored_dir(f"{rel_dir}/{d}".lstrip("/"), prefs.ignore_patterns)]
                for name in filenames:
                    if name.endswith(planner.TEMP_SUFFIXES) or name.startswith(".") and name.endswith(".tdpart"):
                        continue
                    full = os.path.join(dirpath, name)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    rel = f"{rel_dir}/{name}" if rel_dir else name
                    if planner.ignored(rel, prefs.ignore_patterns):
                        continue
                    st = os.stat(full)
                    mtime = int(st.st_mtime)
                    rec = records.get(rel)
                    if (rec and rec["status"] == "synced" and rec["local_hash"] and rec["file_size"] == st.st_size
                            and rec["local_mtime"] == mtime and now - mtime >= 2):
                        digest = rec["local_hash"]
                    else:
                        digest = sha256_file(Path(full))
                    out[rel] = LocalEntry(rel, digest, st.st_size, mtime)
            return out

        return await asyncio.to_thread(walk)

    async def _remote_tree(self, pair: dict, prefs: Preferences, synced: dict[str, SyncedEntry]) -> dict[str, RemoteEntry]:
        fid = pair["channel_id"]
        await self.inv.sync_folder(fid, full=not await self.db.scalar(
            "SELECT scan_complete FROM folders WHERE id=?", (fid,)))
        if not await self.db.scalar("SELECT scan_complete FROM folders WHERE id=?", (fid,)):
            raise RuntimeError("Remote folder index is incomplete; sync paused rather than risk deletions")
        by_msg = {s.message_id: s.path for s in synced.values() if s.message_id}
        rows = await self.db.fetchall("SELECT * FROM files WHERE folder_id=?", (fid,))
        if any(r["encrypted"] for r in rows) and self.files.vault.unlocked:
            await self.files.identify_encrypted(fid)
        out: dict[str, RemoteEntry] = {}
        pending_protected = 0
        for r in rows:
            path = by_msg.get(r["message_id"])
            size = r["size"]
            if not path and r["encrypted"]:
                meta = self.files.decrypted_meta(fid, r["message_id"])
                if meta is None:
                    pending_protected += 1
                    continue
                path = meta.get("sync_path")
                size = meta["size"]
                if not path or not planner.safe_relative(path):
                    continue
            elif r["encrypted"]:
                meta = self.files.decrypted_meta(fid, r["message_id"])
                size = meta["size"] if meta else size
            if not path:
                cap = (r["caption"] or "").strip()
                path = cap if cap and "\n" not in cap and planner.safe_relative(cap) else (r["uploaded_name"] or "")
            if not planner.safe_relative(path) or planner.ignored(path, prefs.ignore_patterns):
                continue
            if path in out:
                raise RuntimeError(f"Multiple Telegram messages map to the same sync path '{path}' "
                                   f"(messages {out[path].message_id} and {r['message_id']}); rename or remove the duplicate")
            out[path] = RemoteEntry(path, remote_fingerprint(r), size, r["message_id"], r["edit_date"] or r["date"])
        if pending_protected and pair["encryption"] == "vault":
            if not self.files.vault.unlocked:
                raise RuntimeError("[VAULT_LOCKED] Unlock the vault so protected files in this folder can be identified")
        return out

    # ------------------------------------------------------------------ cycle
    async def build_plan(self, pair: dict, *, reuse_hashes: bool = False) -> tuple[list[Op], dict, dict, dict]:
        prefs = Preferences.from_dict(json.loads(pair["preferences"]) if isinstance(pair["preferences"], str) else pair["preferences"])
        root = Path(pair["local_path"])
        if not root.is_dir():
            raise RuntimeError(f"Local folder {root} is missing (is the volume mounted?)")
        synced = await self._synced_tree(pair["id"])
        local = await self._local_tree(root, prefs, synced, reuse_hashes)
        remote = await self._remote_tree(pair, prefs, synced)
        # Drop records that vanished from both sides.
        for path in [p for p in synced if p not in local and p not in remote]:
            await self.db.execute("DELETE FROM sync_state WHERE pair_id=? AND relative_path=?", (pair["id"], path))
        # Recover uploads journaled as 'syncing' that did land.
        for path, s in list(synced.items()):
            r, l = remote.get(path), local.get(path)
            if s.status == "syncing" and r and l and s.message_id == r.message_id and s.local_hash == l.hash:
                await self._record(pair["id"], path, l, r, "synced")
                synced[path] = SyncedEntry(path, l.hash, r.hash, l.size, r.message_id, "synced")
        if prefs.adopt_matching_files:
            for path in set(local) & set(remote):
                s = synced.get(path)
                if local[path].size == remote[path].size and (s is None or s.status == "conflict"):
                    await self._record(pair["id"], path, local[path], remote[path], "synced")
                    synced[path] = SyncedEntry(path, local[path].hash, remote[path].hash, local[path].size,
                                               remote[path].message_id, "synced")
        ops = planner.plan(local, remote, synced, pair["direction"], prefs)
        return ops, local, remote, synced

    async def preview(self, pair_id: int) -> dict:
        pair = await self.db.fetchone("SELECT * FROM sync_pairs WHERE id=?", (pair_id,))
        if not pair:
            raise FileNotFoundError("Unknown pair")
        warnings = []
        try:
            ops, local, remote, _ = await self.build_plan(pair)
        except MassDeletion as exc:
            return {"error": str(exc), "operations": [], "counts": {}}
        counts: dict[str, int] = {}
        for o in ops:
            counts[o.action] = counts.get(o.action, 0) + 1
        too_big = [o.path for o in ops if o.action == "upload" and o.local and o.local.size > planner.MAX_FILE_BYTES]
        if too_big:
            warnings.append(f"{len(too_big)} file(s) exceed Telegram's 2 GB limit and will be skipped")
        return {"local_files": len(local), "remote_files": len(remote), "counts": counts, "warnings": warnings,
                "operations": [{"action": o.action, "path": o.path, "detail": o.detail} for o in ops[:1000]]}

    async def _run_pair(self, pair: dict) -> None:
        pid = pair["id"]
        if not self.tg.ready:
            self._status(pair, phase="waiting", wait_reason="telegram")
            return
        settings = await self.settings()
        now = time.time()
        incremental = settings["scanner"] == "incremental"
        if incremental and pid not in self._dirty_local and now - self._last_remote.get(pid, 0) < INCREMENTAL_REMOTE_EVERY:
            return
        reuse = incremental and now - self._last_rehash.get(pid, 0) < FULL_REHASH_EVERY
        self._dirty_local.discard(pid)
        self._status(pair, phase="scanning", last_error=None)
        try:
            await self._process_cleanup(pair)
            ops, local, remote, synced = await self.build_plan(pair, reuse_hashes=reuse)
            self._last_remote[pid] = now
            if not reuse:
                self._last_rehash[pid] = now
        except MassDeletion as exc:
            await self._log(pid, "error", None, str(exc))
            bus.publish("toast", {"level": "error", "message": f"Sync '{pair['label']}': {exc}"})
            self._status(pair, phase="paused", last_error=str(exc))
            return
        except Exception as exc:
            log.warning("Sync pair %s: %s", pair["label"], exc)
            self._status(pair, phase="paused", last_error=str(exc))
            return

        prefs = Preferences.from_dict(json.loads(pair["preferences"]))
        conflicts = [o for o in ops if o.action == "conflict"]
        for o in conflicts:
            await self._record(pid, o.path, o.local, o.remote, "conflict", detail=o.detail)
        work = [o for o in ops if o.action not in ("conflict", "skip")]
        if conflicts and prefs.pause_on_conflicts:
            self._status(pair, phase="paused", conflicts=len(conflicts), pending_ops=len(work),
                         last_error="Paused because this mapping has conflicts; review them before continuing")
            return
        if any(o.action == "upload" for o in work) and pair["encryption"] == "vault" and not self.files.vault.unlocked:
            self._status(pair, phase="paused", pending_ops=len(work),
                         last_error="[VAULT_LOCKED] Sync upload paused until the vault is unlocked")
            return
        self._status(pair, phase="syncing", pending_ops=len(work), conflicts=len(conflicts))
        errors = 0
        for i, op in enumerate(work):
            if not self.tg.ready:
                self._status(pair, phase="waiting", wait_reason="telegram")
                return
            try:
                await self._execute(pair, op)
            except Exception as exc:
                errors += 1
                msg = str(exc)
                status = "paused_vault" if "VAULT_LOCKED" in msg else (
                    "skipped" if "size limit" in msg else "error")
                await self._record(pid, op.path, op.local, op.remote, status, detail=msg)
                await self._log(pid, "skip" if status == "skipped" else "error", op.path, msg)
            self._status(pair, phase="syncing", pending_ops=len(work) - i - 1)
        await self._process_cleanup(pair)
        self._status(pair, phase="ready", pending_ops=0, conflicts=len(conflicts),
                     last_error=f"{errors} operation(s) failed; see the sync log" if errors else None)

    # ------------------------------------------------------------------ executor
    async def _record(self, pair_id: int, path: str, local: LocalEntry | None, remote: RemoteEntry | None,
                      status: str, detail: str | None = None, message_id: int | None = None) -> None:
        settled = local and time.time() - local.mtime >= 2
        await self.db.execute(
            """INSERT INTO sync_state(pair_id, relative_path, local_hash, remote_hash, file_size, local_mtime, remote_date,
               message_id, status, detail) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(pair_id, relative_path) DO UPDATE SET local_hash=excluded.local_hash,
               remote_hash=excluded.remote_hash, file_size=excluded.file_size, local_mtime=excluded.local_mtime,
               remote_date=excluded.remote_date, message_id=excluded.message_id, status=excluded.status, detail=excluded.detail""",
            (pair_id, path, local.hash if local else None, remote.hash if remote else None,
             (local.size if local else remote.size if remote else 0), local.mtime if settled else None,
             remote.modified_at if remote else None, message_id or (remote.message_id if remote else None), status, detail))

    async def _execute(self, pair: dict, op: Op) -> None:
        pid = pair["id"]
        root = Path(pair["local_path"])
        if op.action == "upload":
            await self._upload(pair, op)
        elif op.action == "download":
            target_path = op.path
            if op.keep_both:
                target_path = planner.conflict_copy_name(op.path, uuid.uuid4().hex[:8])
            digest = await self._download(root, target_path, op.remote, op.expected_local_hash if not op.keep_both else None,
                                          pair["channel_id"])
            if op.keep_both:
                await self._record(pid, op.path, op.local, op.remote, "synced")
                await self._log(pid, "keep_both", target_path, f"remote copy saved as {target_path}")
            else:
                st = (root / op.path).stat()
                local = LocalEntry(op.path, digest, st.st_size, int(st.st_mtime))
                await self._record(pid, op.path, local, op.remote, "synced")
                await self._log(pid, "download", op.path)
        elif op.action == "delete_local":
            full = self._safe_join(root, op.path)
            current = await asyncio.to_thread(sha256_file, full)
            if current != op.expected_local_hash:
                raise RuntimeError("Local file changed after sync planning; deletion was cancelled")
            full.unlink()
            await self.db.execute("DELETE FROM sync_state WHERE pair_id=? AND relative_path=?", (pid, op.path))
            await self._log(pid, "delete_local", op.path)
        elif op.action == "delete_remote":
            row = await self.db.fetchone("SELECT * FROM files WHERE folder_id=? AND message_id=?",
                                         (pair["channel_id"], op.remote.message_id))
            if not row:
                raise RuntimeError("The remote file disappeared after planning; deletion was cancelled")
            if remote_fingerprint(row) != op.remote.hash:
                raise RuntimeError("The remote file changed after planning; deletion was cancelled")
            await self.files.delete(pair["channel_id"], [op.remote.message_id], permanent=True)
            await self.db.execute("DELETE FROM sync_state WHERE pair_id=? AND relative_path=?", (pid, op.path))
            await self._log(pid, "delete_remote", op.path)

    def _safe_join(self, root: Path, rel: str) -> Path:
        if not planner.safe_relative(rel):
            raise RuntimeError(f"Unsafe path: {rel}")
        full = (root / rel)
        resolved = full.parent.resolve()
        if resolved != root.resolve() and root.resolve() not in resolved.parents:
            raise RuntimeError(f"Path escapes the sync folder: {rel}")
        return full

    async def _upload(self, pair: dict, op: Op) -> None:
        pid, root, fid = pair["id"], Path(pair["local_path"]), pair["channel_id"]
        full = self._safe_join(root, op.path)
        if not full.is_file() or full.is_symlink():
            raise RuntimeError("Local file disappeared before upload")
        size = full.stat().st_size
        if size > planner.MAX_FILE_BYTES:
            raise RuntimeError(f"Skipped: file is {size} bytes; Telegram size limit is {planner.MAX_FILE_BYTES} bytes")
        if size == 0:
            raise RuntimeError("Skipped: Telegram does not accept empty files (size limit)")
        protection = "vault" if pair["encryption"] == "vault" else "standard"
        rec = await self.files.upload_path(full, fid, name=full.name, protection=protection,
                                           caption=op.path, sync_path=op.path, video_mode="file")
        new_id = rec["message_id"]
        after = await asyncio.to_thread(sha256_file, full)
        if after != op.local.hash:
            await self.files.delete(fid, [new_id], permanent=True)
            raise RuntimeError("Local file changed during upload; uploaded attempt was discarded and will be retried")
        row = await self.db.fetchone("SELECT * FROM files WHERE folder_id=? AND message_id=?", (fid, new_id))
        remote = RemoteEntry(op.path, remote_fingerprint(row), op.local.size, new_id, row["date"]) if row else None
        await self._record(pid, op.path, op.local, remote, "synced" if remote else "syncing", message_id=new_id)
        if op.remote and op.remote.message_id != new_id:
            await self.db.execute(
                "INSERT OR REPLACE INTO sync_cleanup(pair_id, relative_path, old_message_id, new_message_id, old_remote_hash) "
                "VALUES(?,?,?,?,?)", (pid, op.path, op.remote.message_id, new_id, op.remote.hash))
        await self._log(pid, "upload", op.path, "replaced remote copy" if op.remote else "")

    async def _process_cleanup(self, pair: dict) -> None:
        fid = pair["channel_id"]
        for c in await self.db.fetchall("SELECT * FROM sync_cleanup WHERE pair_id=?", (pair["id"],)):
            old = await self.db.fetchone("SELECT * FROM files WHERE folder_id=? AND message_id=?", (fid, c["old_message_id"]))
            new = await self.db.scalar("SELECT 1 FROM files WHERE folder_id=? AND message_id=?", (fid, c["new_message_id"]))
            if old and new and remote_fingerprint(old) == c["old_remote_hash"]:
                await self.files.delete(fid, [c["old_message_id"]], permanent=True)
            elif old and new:
                await self._record(pair["id"], c["relative_path"], None, None, "conflict",
                                   detail="Old remote copy changed before it could be replaced")
            await self.db.execute("DELETE FROM sync_cleanup WHERE pair_id=? AND old_message_id=?",
                                  (pair["id"], c["old_message_id"]))

    async def _download(self, root: Path, rel: str, remote: RemoteEntry, expected: str | None, folder_id: int) -> str:
        if not planner.portable(rel):
            raise RuntimeError(f"Telegram path cannot be represented portably on Windows, macOS, and Linux: {rel}")
        dest = self._safe_join(root, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".td-sync-tmp")
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            raise RuntimeError(f"Temporary download already exists and was preserved: {tmp}")
        try:
            await self.files.download_to(folder_id, remote.message_id, tmp)
            digest = await asyncio.to_thread(sha256_file, tmp)
            if expected is not None:
                if not dest.exists() or await asyncio.to_thread(sha256_file, dest) != expected:
                    raise RuntimeError("Local file changed after sync planning; destructive operation was cancelled")
            elif dest.exists():
                raise RuntimeError("A local file appeared after sync planning; overwrite was cancelled")
            os.replace(tmp, dest)
            return digest
        finally:
            tmp.unlink(missing_ok=True)

    async def status(self) -> dict:
        s = await self.settings()
        pairs = await self.db.fetchall("SELECT id FROM sync_pairs WHERE is_active=1")
        conflicts = await self.db.scalar("SELECT COUNT(*) FROM sync_state WHERE status='conflict'")
        return {**s, "active_pairs": len(pairs), "conflicts": conflicts, "pairs": list(self.pair_status.values())}

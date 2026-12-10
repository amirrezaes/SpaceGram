"""Durable transfer queue (SQLite-backed), surviving container restarts.

Upload sources:   browser (chunked, resumable) · URL · file already on the server
Download targets: a directory on the server (inside TGDRIVE_SYNC_ROOT)
Browser downloads are streamed directly and do not go through this queue.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx
from telethon import errors

from .config import Settings
from .db import Database
from .events import bus
from .bandwidth import QuotaExceeded
from .files import FileService, VaultLocked
from .telegram.service import NotReady, TelegramService, flood_seconds

log = logging.getLogger(__name__)

ACTIVE = {"running"}
TERMINAL = {"completed", "failed", "cancelled"}
NETWORK_BACKOFF = [5, 15, 45, 120, 300]
URL_MAX_BYTES = 2_147_483_648
MAX_REDIRECTS = 10
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home")


def classify(err: str) -> str:
    e = err.lower()
    if "vault_locked" in e or "key_required" in e:
        return "unlock"
    if "flood_wait" in e or "cooling down" in e:
        return "rate_limit"
    if "cancelled" in e:
        return "cancelled"
    if "no such file" in e or "not found" in e:
        return "source_missing"
    if "no space" in e or "disk full" in e or "permission denied" in e:
        return "storage"
    if "integrity" in e or "authentication failed" in e or "digest mismatch" in e:
        return "integrity"
    if any(k in e for k in ("network", "connection", "timed out", "timeout", "broken pipe", "reset by peer",
                            "unexpected eof", "temporarily unavailable", "not connected")):
        return "network"
    return "other"


class TransferManager:
    def __init__(self, settings: Settings, db: Database, tg: TelegramService, files: FileService):
        self.s = settings
        self.db = db
        self.tg = tg
        self.files = files
        self._running: dict[str, asyncio.Task] = {}
        self._secrets: dict[str, str] = {}  # per-job file passphrases, memory only
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        self._last_emit: dict[str, float] = {}
        self._last_save: dict[str, float] = {}
        self.limits = {"upload": settings.max_concurrent_uploads, "download": settings.max_concurrent_downloads,
                       "strict_order": False}

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        saved = await self.db.get("settings.transfers")
        if saved:
            self.limits.update(saved)
        await self.db.execute("UPDATE transfers SET status='pending', error='Resumed after restart' WHERE status='running'")
        self._loop_task = asyncio.create_task(self._scheduler())

    async def stop(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()
        for t in list(self._running.values()):
            t.cancel()
        if self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)
        await self.db.execute("UPDATE transfers SET status='pending' WHERE status='running'")

    def wake(self) -> None:
        self._wake.set()

    async def set_limits(self, uploads: int, downloads: int, strict_order: bool) -> dict:
        self.limits = {"upload": max(1, min(32, uploads)), "download": max(1, min(32, downloads)),
                       "strict_order": bool(strict_order)}
        await self.db.set("settings.transfers", self.limits)
        self.wake()
        return self.limits

    # ------------------------------------------------------------------ persistence helpers
    async def get(self, job_id: str) -> dict | None:
        row = await self.db.fetchone("SELECT * FROM transfers WHERE id=?", (job_id,))
        return self._public(row) if row else None

    def _public(self, row: dict) -> dict:
        row = dict(row)
        row["options"] = json.loads(row.get("options") or "{}")
        row["options"].pop("passphrase", None)
        total = row["total_bytes"] or 0
        row["progress"] = round(100 * row["transferred_bytes"] / total, 1) if total else (100 if row["status"] == "completed" else 0)
        return row

    async def _update(self, job_id: str, emit: bool = True, **fields) -> None:
        fields["updated_at"] = int(time.time())
        sets = ",".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE transfers SET {sets} WHERE id=?", [*fields.values(), job_id])
        if emit:
            job = await self.get(job_id)
            if job:
                bus.publish("transfer", job)

    async def list(self, *, active_only: bool = False, limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM transfers"
        if active_only:
            sql += " WHERE status NOT IN ('completed','failed','cancelled')"
        sql += " ORDER BY CASE WHEN status IN ('completed','failed','cancelled') THEN 1 ELSE 0 END, queue_position LIMIT ?"
        return [self._public(r) for r in await self.db.fetchall(sql, (limit,))]

    async def _create(self, direction: str, kind: str, name: str, *, folder_id: int | None = None,
                      message_id: int | None = None, source: str | None = None, target: str | None = None,
                      total: int = 0, options: dict | None = None, status: str = "pending",
                      origin: str | None = None) -> dict:
        job_id = uuid.uuid4().hex
        now = int(time.time())
        options = dict(options or {})
        if options.get("passphrase"):
            self._secrets[job_id] = options.pop("passphrase")
        pos = (await self.db.scalar("SELECT COALESCE(MAX(queue_position),0)+1 FROM transfers")) or 1
        await self.db.execute(
            """INSERT INTO transfers(id, direction, kind, status, queue_position, name, folder_id, message_id, source,
               target, options, total_bytes, origin, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, direction, kind, status, pos, name[:255], folder_id, message_id, source, target,
             json.dumps(options), total, origin, now, now))
        job = await self.get(job_id)
        bus.publish("transfer", job)
        self.wake()
        return job

    # ------------------------------------------------------------------ enqueue API
    async def begin_browser_upload(self, name: str, size: int, folder_id: int, options: dict) -> dict:
        if size < 0 or size > URL_MAX_BYTES:
            raise ValueError("File is larger than Telegram's 2 GB limit")
        name = Path(name.replace("\\", "/")).name or "file"
        self.check_space(size)
        job = await self._create("upload", "browser_upload", name, folder_id=folder_id, total=size,
                                 options=options, status="receiving")
        path = self.s.staging_dir / f"upload-{job['id']}"
        path.touch(mode=0o600)
        await self.db.execute("UPDATE transfers SET source=? WHERE id=?", (str(path), job["id"]))
        if size == 0:
            await self._update(job["id"], status="failed", error="Telegram does not accept empty files")
        return await self.get(job["id"])

    async def receive_chunk(self, job_id: str, offset: int, chunks) -> dict:
        row = await self.db.fetchone("SELECT * FROM transfers WHERE id=?", (job_id,))
        if not row or row["kind"] != "browser_upload":
            raise FileNotFoundError("Unknown upload")
        if row["status"] != "receiving":
            raise ValueError(f"Upload is {row['status']}")
        path = Path(row["source"])
        have = path.stat().st_size
        if offset != have:
            raise ValueError(f"offset mismatch: server has {have} bytes")
        with open(path, "ab") as fh:
            async for chunk in chunks:
                if have + len(chunk) > row["total_bytes"]:
                    raise ValueError("More data than declared")
                await asyncio.to_thread(fh.write, chunk)
                have += len(chunk)
        if have == row["total_bytes"]:
            await self._update(job_id, status="pending", transferred_bytes=0)
            self.wake()
        else:
            await self._update(job_id, emit=False, transferred_bytes=have)
            now = time.monotonic()
            if now - self._last_emit.get(job_id, 0) > 0.5:
                self._last_emit[job_id] = now
                bus.publish("transfer", await self.get(job_id))
        return {"id": job_id, "received": have, "size": row["total_bytes"]}

    def check_space(self, need: int) -> None:
        """Refuse to stage ``need`` more bytes if that would leave less than the configured floor on /data."""
        free = shutil.disk_usage(self.s.staging_dir).free
        floor = self.s.staging_min_free_mb * 1024 * 1024
        if free - need < floor:
            raise QuotaExceeded(f"Not enough free space on the server: {free // (1 << 20)} MiB free, "
                                f"{(need + floor) // (1 << 20)} MiB needed")

    async def enqueue_url(self, url: str, folder_id: int, options: dict, name: str | None = None) -> dict:
        _validate_url_syntax(url)
        guess = name or Path(unquote(urlparse(url).path)).name or "download"
        return await self._create("upload", "url_upload", guess, folder_id=folder_id, source=url, options=options)

    async def enqueue_server_path(self, path: Path, folder_id: int, options: dict, origin: str | None = None) -> dict:
        path = self._inside_root(path)
        if not path.is_file():
            raise FileNotFoundError(f"{path} is not a file")
        return await self._create("upload", "server_upload", path.name, folder_id=folder_id, source=str(path),
                                  total=path.stat().st_size, options=options, origin=origin)

    async def enqueue_download(self, folder_id: int, message_id: int, target_dir: Path, options: dict | None = None) -> dict:
        target_dir = self._inside_root(target_dir)
        row = await self.files.get(folder_id, message_id)
        return await self._create("download", "server_download", row["name"], folder_id=folder_id,
                                  message_id=message_id, target=str(target_dir), total=row["size"], options=options)

    def _inside_root(self, path: Path) -> Path:
        root = self.s.sync_root.resolve()
        p = (root / path).resolve() if not path.is_absolute() else path.resolve()
        if p != root and root not in p.parents:
            raise PermissionError(f"Path must be inside {root}")
        return p

    # ------------------------------------------------------------------ controls
    async def pause(self, job_id: str) -> None:
        await self._interrupt(job_id, "paused")

    async def cancel(self, job_id: str) -> None:
        await self._interrupt(job_id, "cancelled", error="Transfer cancelled")
        row = await self.db.fetchone("SELECT kind, source FROM transfers WHERE id=?", (job_id,))
        if row and row["kind"] in ("browser_upload", "url_upload") and row["source"] and row["source"].startswith(str(self.s.staging_dir)):
            Path(row["source"]).unlink(missing_ok=True)
        self._secrets.pop(job_id, None)

    async def _interrupt(self, job_id: str, status: str, error: str | None = None) -> None:
        row = await self.db.fetchone("SELECT status FROM transfers WHERE id=?", (job_id,))
        if not row or row["status"] in TERMINAL:
            return
        task = self._running.pop(job_id, None)
        if task:
            task.cancel()
        await self._update(job_id, status=status, error=error, error_category="cancelled" if status == "cancelled" else None)
        self.wake()

    async def resume(self, job_id: str, passphrase: str | None = None) -> None:
        if passphrase:
            self._secrets[job_id] = passphrase
        row = await self.db.fetchone("SELECT status, kind, source, total_bytes FROM transfers WHERE id=?", (job_id,))
        if not row or row["status"] in ("running", "completed", "receiving"):
            return
        await self._update(job_id, status="pending", error=None, error_category=None, retries=0, retry_at=None,
                           transferred_bytes=0)
        self.wake()

    async def bulk(self, action: str, direction: str | None = None) -> int:
        where = "WHERE 1=1" + (" AND direction=?" if direction else "")
        params = [direction] if direction else []
        rows = await self.db.fetchall(f"SELECT id, status FROM transfers {where}", params)
        n = 0
        for r in rows:
            if action == "pause" and r["status"] not in TERMINAL | {"paused", "receiving"}:
                await self.pause(r["id"]); n += 1
            elif action == "resume" and r["status"] in ("paused", "failed", "cooldown", "waiting_for_network", "waiting_for_unlock"):
                await self.resume(r["id"]); n += 1
            elif action == "cancel" and r["status"] not in TERMINAL:
                await self.cancel(r["id"]); n += 1
        if action == "clear":
            cur = await self.db.execute(f"DELETE FROM transfers {where} AND status IN ('completed','failed','cancelled')", params)
            n = cur.rowcount
            bus.publish("transfers.cleared")
        return n

    # ------------------------------------------------------------------ scheduler
    async def _scheduler(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Transfer scheduler tick failed")

    async def _tick(self) -> None:
        now = int(time.time())
        # Vault-gated jobs resume automatically after unlock.
        if self.files.vault.unlocked:
            await self.db.execute("UPDATE transfers SET status='pending', error=NULL WHERE status='waiting_for_unlock' "
                                  "AND (error IS NULL OR error NOT LIKE '%KEY_REQUIRED%')")
        if not self.tg.ready:
            return
        for direction in ("upload", "download"):
            running = [j for j, t in self._running.items() if not t.done()]
            active = await self.db.scalar("SELECT COUNT(*) FROM transfers WHERE direction=? AND status='running'", (direction,))
            slots = self.limits[direction] - active
            if direction == "upload" and self.limits["strict_order"]:
                head = await self.db.fetchone(
                    "SELECT * FROM transfers WHERE direction='upload' AND status NOT IN ('completed','cancelled') "
                    "ORDER BY queue_position LIMIT 1")
                candidates = [head] if head and active == 0 and self._ready(head, now) else []
            else:
                if slots <= 0:
                    continue
                rows = await self.db.fetchall(
                    "SELECT * FROM transfers WHERE direction=? AND status IN ('pending','cooldown','waiting_for_network') "
                    "ORDER BY queue_position LIMIT ?", (direction, slots * 4))
                candidates = [r for r in rows if self._ready(r, now)][:slots]
            for job in candidates:
                if job["id"] in running:
                    continue
                await self._update(job["id"], status="running", error=None)
                self._running[job["id"]] = asyncio.create_task(self._run(job))

    @staticmethod
    def _ready(job: dict, now: int) -> bool:
        if job["status"] == "pending":
            return True
        if job["status"] in ("cooldown", "waiting_for_network"):
            return (job["retry_at"] or 0) <= now
        return False

    async def _progress(self, job_id: str, done: int, total: int) -> None:
        now = time.monotonic()
        if now - self._last_save.get(job_id, 0) >= 1.0 or done >= total:
            self._last_save[job_id] = now
            await self.db.execute("UPDATE transfers SET transferred_bytes=?, total_bytes=? WHERE id=?", (done, total, job_id))
        if now - self._last_emit.get(job_id, 0) >= 0.4 or done >= total:
            self._last_emit[job_id] = now
            bus.publish("transfer.progress", {"id": job_id, "transferred_bytes": done, "total_bytes": total})

    async def _run(self, job: dict) -> None:
        job_id = job["id"]
        opts = json.loads(job["options"] or "{}")
        passphrase = self._secrets.get(job_id)
        if job["direction"] == "upload" and "passphrase" in opts.get("protection", "") and not passphrase:
            await self._update(job_id, status="waiting_for_unlock",
                               error="Enter the file passphrase to continue (it is never stored on disk)")
            return
        try:
            if job["kind"] == "url_upload":
                source = await self._fetch_url(job, opts)
            else:
                source = Path(job["source"])
            if job["direction"] == "upload":
                if not source.exists():
                    raise FileNotFoundError("Source file not found")
                rec = await self.files.upload_path(
                    source, job["folder_id"] or 0, name=opts.get("name") or job["name"],
                    protection=opts.get("protection", "standard"), passphrase=passphrase,
                    caption=opts.get("caption"), video_mode=opts.get("video_mode", "media"),
                    sync_path=opts.get("sync_path"),
                    progress=lambda d, t: self._progress(job_id, d, t))
                await self._update(job_id, status="completed", message_id=rec.get("message_id"),
                                   transferred_bytes=job["total_bytes"] or source.stat().st_size,
                                   finished_at=int(time.time()), error=None, error_category=None)
                if job["kind"] in ("browser_upload", "url_upload") or opts.get("delete_source"):
                    source.unlink(missing_ok=True)
            else:
                target = Path(job["target"]) / opts.get("name", job["name"]).replace("/", "_")
                if target.exists() and opts.get("collision", "rename") == "rename":
                    target = _unique(target)
                await self.files.download_to(job["folder_id"], job["message_id"], target, passphrase=passphrase,
                                             progress=lambda d, t: self._progress(job_id, d, t))
                await self._update(job_id, status="completed", finished_at=int(time.time()), source=str(target))
            self._secrets.pop(job_id, None)
            bus.publish("toast", {"level": "success", "message": f"{'Uploaded' if job['direction'] == 'upload' else 'Downloaded'} {job['name']}"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._fail(job, exc)
        finally:
            self._running.pop(job_id, None)
            self.wake()

    async def _fail(self, job: dict, exc: Exception) -> None:
        msg = str(exc) or type(exc).__name__
        if isinstance(exc, VaultLocked) or "VAULT_LOCKED" in msg or "KEY_REQUIRED" in msg:
            await self._update(job["id"], status="waiting_for_unlock", error=msg, error_category="unlock")
            return
        wait = flood_seconds(exc)
        if wait is not None:
            wait = max(1, min(wait, 300))
            await self._update(job["id"], status="cooldown", retry_at=int(time.time()) + wait,
                               error=f"Telegram cooling down ({wait}s)", error_category="rate_limit")
            return
        if isinstance(exc, NotReady):
            await self._update(job["id"], status="waiting_for_network", retry_at=int(time.time()) + 10,
                               error=msg, error_category="network")
            return
        category = "network" if isinstance(exc, (ConnectionError, asyncio.TimeoutError, httpx.TransportError,
                                                  errors.ServerError)) else classify(msg)
        retries = (job.get("retries") or 0)
        if category == "network" and retries < len(NETWORK_BACKOFF):
            await self._update(job["id"], status="cooldown", retries=retries + 1,
                               retry_at=int(time.time()) + NETWORK_BACKOFF[retries], error=msg, error_category=category)
            return
        log.warning("Transfer %s failed: %s", job["name"], msg)
        await self._update(job["id"], status="failed", error=msg, error_category=category, finished_at=int(time.time()))
        bus.publish("toast", {"level": "error", "message": f"{job['name']}: {msg}"})

    # ------------------------------------------------------------------ URL fetch
    async def _fetch_url(self, job: dict, opts: dict) -> Path:
        allow_private = bool(await self.db.get("settings.url_allow_private", False))
        staging = self.s.staging_dir / f"url-{job['id']}"
        proxy = None
        p = await self.tg.proxy_settings()
        if p.get("enabled") and p.get("type") in ("socks5", "http") and p.get("host"):
            auth = f"{p['username']}:{p['password']}@" if p.get("username") else ""
            proxy = f"{p['type']}://{auth}{p['host']}:{p['port']}"
        async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30, read=120), proxy=proxy) as http:
            url = job["source"]
            for _ in range(MAX_REDIRECTS + 1):
                await _validate_url_target(url, allow_private)
                have = staging.stat().st_size if staging.exists() else 0
                headers = {"Range": f"bytes={have}-"} if have else {}
                async with http.stream("GET", url, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        url = urljoin(url, resp.headers.get("location", ""))
                        continue
                    if resp.status_code == 416 and have:
                        return staging
                    if resp.status_code not in (200, 206):
                        raise RuntimeError(f"Remote server answered HTTP {resp.status_code}")
                    ctype = resp.headers.get("content-type", "")
                    if ctype.startswith("text/html"):
                        raise RuntimeError("URL points to a web page, not a file")
                    if resp.status_code == 200:
                        have = 0
                    length = resp.headers.get("content-length")
                    total = have + int(length) if length else 0
                    if total > URL_MAX_BYTES:
                        raise RuntimeError("Remote file exceeds the 2 GB limit")
                    self.check_space(total - have)
                    name = opts.get("name") or _content_disposition_name(resp.headers.get("content-disposition")) \
                        or Path(unquote(urlparse(str(resp.url)).path)).name or job["name"]
                    await self.db.execute("UPDATE transfers SET name=?, total_bytes=? WHERE id=?", (name[:255], total, job["id"]))
                    job["name"] = name
                    mode = "ab" if have else "wb"
                    with open(staging, mode) as fh:
                        async for chunk in resp.aiter_bytes(256 * 1024):
                            have += len(chunk)
                            if have > URL_MAX_BYTES or (total and have > total):
                                raise RuntimeError("Remote file is larger than declared")
                            await asyncio.to_thread(fh.write, chunk)
                            await self._progress(job["id"], have, total or have)
                    if total and have != total:
                        raise ConnectionError("Download ended early")
                    if have == 0:
                        raise RuntimeError("Remote file is empty")
                    opts["name"] = name
                    await self.db.execute("UPDATE transfers SET options=?, total_bytes=?, transferred_bytes=0 WHERE id=?",
                                          (json.dumps(opts), have, job["id"]))
                    job["total_bytes"] = have
                    return staging
            raise RuntimeError("Too many redirects")


def _validate_url_syntax(url: str) -> None:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Only http(s) URLs are supported")
    if u.username or u.password:
        raise ValueError("URLs with embedded credentials are not allowed")


async def _validate_url_target(url: str, allow_private: bool) -> None:
    _validate_url_syntax(url)
    host = urlparse(url).hostname.lower()
    if allow_private:
        return
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        raise ValueError("Local network addresses are not allowed")
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise ValueError("URL resolves to a non-public address")


def _content_disposition_name(value: str | None) -> str | None:
    if not value:
        return None
    m = re.search(r"filename\*\s*=\s*[^']*''([^;]+)", value, re.I)
    if m:
        return Path(unquote(m.group(1).strip('"'))).name
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', value, re.I)
    return Path(m.group(1)).name if m else None


def _unique(path: Path) -> Path:
    stem, suffix = path.stem, path.suffix
    for i in range(2, 10_000):
        cand = path.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
    raise FileExistsError(path)

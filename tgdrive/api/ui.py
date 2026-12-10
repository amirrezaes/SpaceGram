"""JSON API used by the browser UI (cookie session + CSRF header)."""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..core import Core
from ..events import bus
from ..security import CSRF_HEADER, SESSION_COOKIE, client_ip
from .common import content_disposition, stream_file


def core_of(request: Request) -> Core:
    return request.app.state.core


async def require_ui(request: Request) -> None:
    await core_of(request).auth.require_ui(request)


public = APIRouter(prefix="/api")
api = APIRouter(prefix="/api", dependencies=[Depends(require_ui)])


# =========================================================================== session

class PasswordBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordBody(BaseModel):
    current: str
    new: str = Field(min_length=8, max_length=256)


def _set_session(resp: Response, core: Core, token: str) -> None:
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", secure=core.settings.secure_cookies,
                    max_age=core.settings.session_ttl_hours * 3600, path="/")


@public.get("/session")
async def session(request: Request):
    core = core_of(request)
    authed = await core.auth.valid_session(request.cookies.get(SESSION_COOKIE))
    return {"configured": await core.auth.is_configured(), "authenticated": authed,
            "telegram": core.tg.status() if authed else None, "version": request.app.version}


@public.post("/session/setup")
async def setup(body: PasswordBody, request: Request, response: Response):
    core = core_of(request)
    if await core.auth.is_configured():
        raise HTTPException(409, "Already configured")
    await core.auth.set_password(body.password)
    _set_session(response, core, await core.auth.issue())
    await core.activity("security", "Administrator password created")
    return {"ok": True}


@public.post("/session/login")
async def login(body: PasswordBody, request: Request, response: Response):
    core = core_of(request)
    ip = client_ip(request, core.settings.trust_proxy_headers)
    wait = core.auth.limiter.check(ip)
    if wait:
        raise HTTPException(429, f"Too many attempts; try again in {wait}s", headers={"Retry-After": str(wait)})
    if not await core.auth.check_password(body.password):
        core.auth.limiter.fail(ip)
        await core.activity("security", f"Failed sign-in from {ip}", "warning")
        raise HTTPException(401, "Incorrect password")
    core.auth.limiter.reset(ip)
    _set_session(response, core, await core.auth.issue())
    return {"ok": True}


@public.post("/session/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@api.post("/session/password")
async def change_password(body: ChangePasswordBody, request: Request, response: Response):
    core = core_of(request)
    if core.settings.admin_password:
        raise HTTPException(400, "Password is set by TGDRIVE_ADMIN_PASSWORD")
    if not await core.auth.check_password(body.current):
        raise HTTPException(401, "Current password is incorrect")
    await core.auth.set_password(body.new)
    _set_session(response, core, await core.auth.issue())
    await core.activity("security", "Administrator password changed (other sessions signed out)")
    return {"ok": True}


# =========================================================================== telegram auth

class CredentialsBody(BaseModel):
    api_id: int = Field(gt=0)
    api_hash: str


class PhoneBody(BaseModel):
    phone: str


class CodeBody(BaseModel):
    code: str


@api.get("/telegram/status")
async def tg_status(request: Request):
    core = core_of(request)
    s = core.tg.status()
    s["has_credentials"] = bool(await core.tg.credentials())
    s["credentials_from_env"] = bool(core.settings.api_id and core.settings.api_hash)
    return s


@api.post("/telegram/credentials")
async def tg_credentials(body: CredentialsBody, request: Request):
    await core_of(request).tg.set_credentials(body.api_id, body.api_hash)
    return core_of(request).tg.status()


@api.post("/telegram/code")
async def tg_code(body: PhoneBody, request: Request):
    return await core_of(request).tg.request_code(body.phone)


@api.post("/telegram/resend")
async def tg_resend(request: Request):
    return await core_of(request).tg.resend_code()


@api.post("/telegram/sign-in")
async def tg_sign_in(body: CodeBody, request: Request):
    return await core_of(request).tg.sign_in(body.code)


@api.post("/telegram/password")
async def tg_password(body: PasswordBody, request: Request):
    return await core_of(request).tg.check_password(body.password)


@api.post("/telegram/qr")
async def tg_qr(request: Request):
    return await core_of(request).tg.start_qr()


@api.post("/telegram/cancel")
async def tg_cancel(request: Request):
    return await core_of(request).tg.cancel_login()


@api.post("/telegram/logout")
async def tg_logout(request: Request):
    core = core_of(request)
    await core.tg.logout()
    await core.activity("telegram", "Signed out of Telegram")
    return core.tg.status()


# =========================================================================== folders & groups

class FolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class FolderPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    hidden: bool | None = None
    group_id: int | None = None
    clear_group: bool = False
    icon: str | None = Field(None, max_length=8)
    color: str | None = Field(None, max_length=16)


class OrderBody(BaseModel):
    ids: list[int]


class PublicBody(BaseModel):
    public: bool
    username: str | None = None


class GroupBody(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    color: str | None = Field(None, max_length=16)
    collapsed: bool | None = None


@api.get("/folders")
async def folders(request: Request):
    core = core_of(request)
    rows = await core.db.fetchall(
        """SELECT fo.id, fo.name, fo.hidden, fo.position, fo.group_id, fo.icon, fo.color, fo.username,
                  fo.last_scan_at, fo.scan_complete,
                  (SELECT COUNT(*) FROM files f WHERE f.folder_id=fo.id) AS file_count,
                  (SELECT COALESCE(SUM(size),0) FROM files f WHERE f.folder_id=fo.id) AS size_bytes
           FROM folders fo ORDER BY fo.position, fo.name""")
    groups = await core.db.fetchall("SELECT * FROM folder_groups ORDER BY position, id")
    for r in rows:
        r["scanning"] = r["id"] in core.inventory.scanning
    return {"folders": rows, "groups": groups}


@api.post("/folders")
async def create_folder(body: FolderCreate, request: Request):
    core = core_of(request)
    f = await core.tg.create_folder(body.name)
    await core.inventory.add_folder(f)
    await core.db.execute("UPDATE folders SET scan_complete=1, last_scan_at=? WHERE id=?", (int(time.time()), f["id"]))
    await core.activity("folders", f"Created folder {body.name}")
    return f


@api.patch("/folders/{folder_id}")
async def patch_folder(folder_id: int, body: FolderPatch, request: Request):
    core = core_of(request)
    if body.name is not None:
        await core.tg.rename_folder(folder_id, body.name)
        await core.db.execute("UPDATE folders SET name=? WHERE id=?", (body.name.strip(), folder_id))
    for col in ("hidden", "icon", "color"):
        val = getattr(body, col)
        if val is not None:
            await core.db.execute(f"UPDATE folders SET {col}=? WHERE id=?", (val, folder_id))
    if body.group_id is not None or body.clear_group:
        await core.db.execute("UPDATE folders SET group_id=? WHERE id=?", (None if body.clear_group else body.group_id, folder_id))
    bus.publish("folders.changed")
    return {"ok": True}


@api.delete("/folders/{folder_id}")
async def delete_folder(folder_id: int, request: Request, keep_channel: bool = False):
    core = core_of(request)
    if await core.db.scalar("SELECT 1 FROM sync_pairs WHERE channel_id=?", (folder_id,)):
        raise HTTPException(409, "Remove the Folder Sync mapping for this folder first")
    if not keep_channel:
        await core.tg.delete_folder(folder_id)
    await core.inventory.forget_folder(folder_id)
    await core.activity("folders", f"{'Removed' if keep_channel else 'Deleted'} folder {folder_id}")
    return {"ok": True}


@api.post("/folders/order")
async def order_folders(body: OrderBody, request: Request):
    core = core_of(request)
    for i, fid in enumerate(body.ids):
        await core.db.execute("UPDATE folders SET position=? WHERE id=?", (i, fid))
    bus.publish("folders.changed")
    return {"ok": True}


@api.post("/folders/refresh")
async def refresh_folders(request: Request):
    core = core_of(request)
    await core.inventory.refresh_folders()
    return await folders(request)


@api.post("/folders/{folder_id}/rescan")
async def rescan(folder_id: int, request: Request, full: bool = True):
    core = core_of(request)
    asyncio.create_task(core.inventory.sync_folder(folder_id, full=full))
    return {"ok": True}


@api.get("/folders/candidates")
async def candidates(request: Request):
    core = core_of(request)
    known = {r["id"] for r in await core.db.fetchall("SELECT id FROM folders")}
    return [c for c in await core.tg.list_channel_candidates() if c["id"] not in known]


@api.post("/folders/adopt/{channel_id}")
async def adopt(channel_id: int, request: Request):
    core = core_of(request)
    match = next((c for c in await core.tg.list_channel_candidates() if c["id"] == channel_id), None)
    if not match:
        raise HTTPException(404, "Channel not found or you are not an admin")
    await core.inventory.add_folder({"id": match["id"], "name": match["title"], "access_hash": match["access_hash"],
                                     "username": match["username"]})
    asyncio.create_task(core.inventory.sync_folder(channel_id, full=True))
    return {"ok": True}


@api.post("/folders/{folder_id}/public")
async def set_public(folder_id: int, body: PublicBody, request: Request):
    core = core_of(request)
    username = await core.tg.set_folder_public(folder_id, body.public, body.username)
    await core.db.execute("UPDATE folders SET username=? WHERE id=?", (username, folder_id))
    bus.publish("folders.changed")
    return {"username": username}


@api.get("/folders/{folder_id}/invite")
async def invite(folder_id: int, request: Request):
    return {"link": await core_of(request).tg.export_invite(folder_id)}


@api.post("/groups")
async def create_group(body: GroupBody, request: Request):
    core = core_of(request)
    pos = await core.db.scalar("SELECT COALESCE(MAX(position),0)+1 FROM folder_groups")
    cur = await core.db.execute("INSERT INTO folder_groups(name, color, position) VALUES(?,?,?)",
                                (body.name or "Group", body.color or "#3B82F6", pos))
    bus.publish("folders.changed")
    return {"id": cur.lastrowid}


@api.patch("/groups/{group_id}")
async def patch_group(group_id: int, body: GroupBody, request: Request):
    core = core_of(request)
    for col in ("name", "color", "collapsed"):
        val = getattr(body, col)
        if val is not None:
            await core.db.execute(f"UPDATE folder_groups SET {col}=? WHERE id=?", (val, group_id))
    bus.publish("folders.changed")
    return {"ok": True}


@api.delete("/groups/{group_id}")
async def delete_group(group_id: int, request: Request):
    core = core_of(request)
    await core.db.execute("UPDATE folders SET group_id=NULL WHERE group_id=?", (group_id,))
    await core.db.execute("DELETE FROM folder_groups WHERE id=?", (group_id,))
    bus.publish("folders.changed")
    return {"ok": True}


@api.post("/groups/order")
async def order_groups(body: OrderBody, request: Request):
    core = core_of(request)
    for i, gid in enumerate(body.ids):
        await core.db.execute("UPDATE folder_groups SET position=? WHERE id=?", (i, gid))
    bus.publish("folders.changed")
    return {"ok": True}


# =========================================================================== files

class FileRef(BaseModel):
    folder_id: int
    message_id: int


class ActionBody(BaseModel):
    action: Literal["move", "copy", "delete", "restore", "favorite", "unfavorite"]
    items: list[FileRef] = Field(min_length=1, max_length=1000)
    target_folder_id: int | None = None
    permanent: bool = False


class RenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=1024)


class PlaybackBody(BaseModel):
    position: float = Field(ge=0)
    duration: float | None = None


@api.get("/files")
async def list_files(request: Request, folder_id: int | None = None, search: str | None = None,
                     kind: str | None = None, sort: str = "date", order: str = "desc", limit: int = 200,
                     offset: int = 0, favorites: bool = False):
    core = core_of(request)
    rows, total = await core.files.list(folder_id, search=search, kind=kind, sort=sort, order=order,
                                        limit=max(1, min(limit, 1000)), offset=max(0, offset), favorites=favorites)
    return {"items": rows, "total": total}


@api.get("/files/{folder_id}/{message_id}")
async def file_info(folder_id: int, message_id: int, request: Request):
    return await core_of(request).files.get(folder_id, message_id)


@api.api_route("/files/{folder_id}/{message_id}/content", methods=["GET", "HEAD"])
async def file_content(folder_id: int, message_id: int, request: Request, download: bool = False,
                       passphrase: str | None = None):
    core = core_of(request)
    f = await core.files.open(folder_id, message_id, passphrase=passphrase)
    return stream_file(request, f, inline=not download,
                       on_start=lambda: asyncio.create_task(core.files.touch_recent(folder_id, message_id)))


@api.get("/files/{folder_id}/{message_id}/thumb")
async def file_thumb(folder_id: int, message_id: int, request: Request):
    data = await core_of(request).files.thumbnail(folder_id, message_id)
    if not data:
        return Response(status_code=204)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@api.get("/files/{folder_id}/{message_id}/display")
async def file_display(folder_id: int, message_id: int, request: Request, passphrase: str | None = None):
    data = await core_of(request).files.display_image(folder_id, message_id, passphrase)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@api.patch("/files/{folder_id}/{message_id}")
async def rename_file(folder_id: int, message_id: int, body: RenameBody, request: Request):
    return await core_of(request).files.rename(folder_id, message_id, body.name)


@api.post("/files/action")
async def file_action(body: ActionBody, request: Request):
    core = core_of(request)
    by_folder: dict[int, list[int]] = {}
    for it in body.items:
        by_folder.setdefault(it.folder_id, []).append(it.message_id)
    result: dict = {"ok": True, "count": len(body.items)}
    for fid, ids in by_folder.items():
        if body.action in ("move", "copy"):
            if body.target_folder_id is None:
                raise HTTPException(400, "target_folder_id is required")
            fn = core.files.move if body.action == "move" else core.files.copy
            await fn(fid, body.target_folder_id, ids)
        elif body.action == "delete":
            r = await core.files.delete(fid, ids, permanent=body.permanent)
            result.update(r)
        elif body.action == "restore":
            await core.files.restore([(fid, i) for i in ids])
        else:
            for i in ids:
                await core.files.set_favorite(fid, i, body.action == "favorite")
    bus.publish("files.changed", {"folder_id": None})
    return result


_zip_tickets: dict[str, tuple[float, list[tuple[int, int]], str]] = {}


class ZipBody(BaseModel):
    items: list[FileRef] = Field(min_length=1, max_length=5000)
    name: str = "Telegram Drive.zip"


@api.post("/zip")
async def zip_ticket(body: ZipBody):
    now = time.time()
    for k in [k for k, v in _zip_tickets.items() if v[0] < now]:
        _zip_tickets.pop(k, None)
    ticket = secrets.token_urlsafe(16)
    _zip_tickets[ticket] = (now + 300, [(i.folder_id, i.message_id) for i in body.items], body.name)
    return {"url": f"/api/zip/{ticket}"}


@api.get("/zip/{ticket}")
async def zip_download(ticket: str, request: Request):
    entry = _zip_tickets.pop(ticket, None)
    if not entry or entry[0] < time.time():
        raise HTTPException(404, "Download link expired")
    gen = core_of(request).files.zip_stream(entry[1])
    first = await gen.__anext__()  # surface selection errors before headers are sent

    async def body():
        yield first
        async for chunk in gen:
            yield chunk
    name = entry[2] if entry[2].endswith(".zip") else entry[2] + ".zip"
    return StreamingResponse(body(), media_type="application/zip",
                             headers={"Content-Disposition": content_disposition(name, False)})


@api.get("/files/{folder_id}/{message_id}/archive")
async def archive_list(folder_id: int, message_id: int, request: Request):
    return await core_of(request).archives.list(folder_id, message_id)


@api.get("/files/{folder_id}/{message_id}/archive/entry")
async def archive_entry(folder_id: int, message_id: int, path: str, request: Request):
    data = await core_of(request).archives.extract(folder_id, message_id, path)
    from ..media import guess_mime
    return Response(data, media_type=guess_mime(path),
                    headers={"Content-Disposition": content_disposition(Path(path).name, False)})


class ServerDownloadBody(BaseModel):
    items: list[FileRef] = Field(min_length=1, max_length=5000)
    target_dir: str = "downloads"


@api.post("/files/download-to-server")
async def download_to_server(body: ServerDownloadBody, request: Request):
    core = core_of(request)
    jobs = []
    for it in body.items:
        jobs.append(await core.transfers.enqueue_download(it.folder_id, it.message_id, Path(body.target_dir)))
    return {"jobs": jobs}


@api.get("/recent")
async def recent(request: Request, limit: int = 50):
    core = core_of(request)
    rows = await core.db.fetchall(
        """SELECT f.*, fo.name AS folder_name, r.opened_at FROM recent r
           JOIN files f ON f.folder_id=r.folder_id AND f.message_id=r.message_id
           LEFT JOIN folders fo ON fo.id=f.folder_id ORDER BY r.opened_at DESC LIMIT ?""", (min(limit, 200),))
    return [core.files._decorate(r) for r in rows]


@api.get("/continue")
async def continue_watching(request: Request):
    core = core_of(request)
    rows = await core.db.fetchall(
        """SELECT f.*, fo.name AS folder_name, p.position, p.duration AS play_duration, p.updated_at
           FROM playback p JOIN files f ON f.folder_id=p.folder_id AND f.message_id=p.message_id
           LEFT JOIN folders fo ON fo.id=f.folder_id WHERE p.completed=0 ORDER BY p.updated_at DESC LIMIT 30""")
    return [core.files._decorate(r) for r in rows]


@api.get("/playback/{folder_id}/{message_id}")
async def get_playback(folder_id: int, message_id: int, request: Request):
    return await core_of(request).db.fetchone("SELECT * FROM playback WHERE folder_id=? AND message_id=?",
                                              (folder_id, message_id)) or {}


@api.put("/playback/{folder_id}/{message_id}")
async def put_playback(folder_id: int, message_id: int, body: PlaybackBody, request: Request):
    completed = int(bool(body.duration and body.position >= body.duration * 0.95))
    await core_of(request).db.execute(
        "INSERT OR REPLACE INTO playback(folder_id, message_id, position, duration, completed, updated_at) VALUES(?,?,?,?,?,?)",
        (folder_id, message_id, body.position, body.duration, completed, int(time.time())))
    return {"ok": True}


@api.get("/trash")
async def trash(request: Request):
    return await core_of(request).db.fetchall(
        "SELECT t.*, fo.name AS folder_name FROM trash t LEFT JOIN folders fo ON fo.id=t.folder_id ORDER BY requested_at DESC")


@api.post("/trash/empty")
async def empty_trash(request: Request):
    n = await core_of(request).files.purge_due_trash(everything=True)
    return {"deleted": n}


# =========================================================================== uploads & transfers

class UploadOptions(BaseModel):
    protection: Literal["standard", "vault", "passphrase", "vault_and_passphrase"] = "standard"
    passphrase: str | None = Field(None, max_length=1024)
    caption: str | None = Field(None, max_length=1024)
    video_mode: Literal["media", "file"] = "media"


class UploadInit(BaseModel):
    name: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=0)
    folder_id: int = 0
    options: UploadOptions = UploadOptions()


class UrlUpload(BaseModel):
    url: str = Field(min_length=8, max_length=4096)
    folder_id: int = 0
    name: str | None = None
    options: UploadOptions = UploadOptions()


class ServerUpload(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=10000)
    folder_id: int = 0
    delete_source: bool = False
    options: UploadOptions = UploadOptions()


@api.post("/uploads")
async def upload_init(body: UploadInit, request: Request):
    return await core_of(request).transfers.begin_browser_upload(body.name, body.size, body.folder_id,
                                                                body.options.model_dump())


@api.put("/uploads/{job_id}")
async def upload_chunk(job_id: str, request: Request, offset: int = 0):
    return await core_of(request).transfers.receive_chunk(job_id, offset, request.stream())


@api.get("/uploads/{job_id}")
async def upload_status(job_id: str, request: Request):
    job = await core_of(request).transfers.get(job_id)
    if not job:
        raise HTTPException(404, "Unknown upload")
    if job["status"] == "receiving":
        job["received"] = Path(job["source"]).stat().st_size if job.get("source") and Path(job["source"]).exists() else 0
    return job


@api.post("/uploads/url")
async def upload_url(body: UrlUpload, request: Request):
    return await core_of(request).transfers.enqueue_url(body.url, body.folder_id, body.options.model_dump(), body.name)


@api.post("/uploads/server")
async def upload_server(body: ServerUpload, request: Request):
    core = core_of(request)
    jobs = []
    opts = body.options.model_dump() | {"delete_source": body.delete_source}
    for p in body.paths:
        path = Path(p)
        full = core.transfers._inside_root(path)
        if full.is_dir():
            for f in sorted(full.rglob("*")):
                if f.is_file() and not f.name.startswith("."):
                    jobs.append(await core.transfers.enqueue_server_path(f, body.folder_id, opts))
        else:
            jobs.append(await core.transfers.enqueue_server_path(full, body.folder_id, opts))
    return {"jobs": jobs}


@api.get("/server-files")
async def server_files(request: Request, path: str = ""):
    core = core_of(request)
    root = core.settings.sync_root.resolve()
    target = core.transfers._inside_root(Path(path)) if path else root
    if not target.exists():
        return {"root": str(root), "path": str(target), "entries": [], "exists": False}
    entries = []
    for e in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:2000]:
        if e.name.startswith(".") or e.is_symlink():
            continue
        st = e.stat()
        entries.append({"name": e.name, "path": str(e.relative_to(root)), "is_dir": e.is_dir(),
                        "size": st.st_size if e.is_file() else None, "mtime": int(st.st_mtime)})
    return {"root": str(root), "path": str(target.relative_to(root)) if target != root else "", "entries": entries,
            "exists": True}


@api.get("/transfers")
async def transfers(request: Request, active: bool = False):
    core = core_of(request)
    return {"items": await core.transfers.list(active_only=active), "limits": core.transfers.limits}


class ResumeBody(BaseModel):
    passphrase: str | None = None


@api.post("/transfers/{job_id}/{action}")
async def transfer_action(job_id: str, action: Literal["pause", "resume", "cancel"], request: Request,
                          body: ResumeBody | None = None):
    tm = core_of(request).transfers
    if action == "pause":
        await tm.pause(job_id)
    elif action == "resume":
        await tm.resume(job_id, body.passphrase if body else None)
    else:
        await tm.cancel(job_id)
    return await tm.get(job_id)


class BulkBody(BaseModel):
    action: Literal["pause", "resume", "cancel", "clear"]
    direction: Literal["upload", "download"] | None = None


@api.post("/transfers-bulk")
async def transfers_bulk(body: BulkBody, request: Request):
    return {"count": await core_of(request).transfers.bulk(body.action, body.direction)}


class LimitsBody(BaseModel):
    upload: int = Field(ge=1, le=32)
    download: int = Field(ge=1, le=32)
    strict_order: bool = False


@api.put("/transfers-limits")
async def transfers_limits(body: LimitsBody, request: Request):
    return await core_of(request).transfers.set_limits(body.upload, body.download, body.strict_order)


# =========================================================================== shares

class ShareBody(BaseModel):
    folder_id: int
    message_id: int
    password: str | None = Field(None, max_length=128)
    expires_hours: float | None = Field(None, gt=0, le=24 * 365)
    max_downloads: int | None = Field(None, gt=0)


def _share_url(request: Request, token: str) -> str:
    base = core_of(request).settings.public_url or str(request.base_url).rstrip("/")
    return f"{base.rstrip('/')}/s/{token}"


@api.get("/shares")
async def list_shares(request: Request):
    rows = await core_of(request).shares.list()
    for r in rows:
        r["url"] = _share_url(request, r["id"])
    return rows


@api.post("/shares")
async def create_share(body: ShareBody, request: Request):
    core = core_of(request)
    share = await core.shares.create(body.folder_id, body.message_id, password=body.password or None,
                                     expires_hours=body.expires_hours, max_downloads=body.max_downloads)
    share["url"] = _share_url(request, share["id"])
    await core.activity("shares", f"Shared {share['file_name']}")
    return share


@api.delete("/shares/{token}")
async def revoke_share(token: str, request: Request):
    await core_of(request).shares.revoke(token)
    return {"ok": True}


# =========================================================================== vault

class VaultPass(BaseModel):
    passphrase: str = Field(min_length=1, max_length=1024)


class VaultChange(BaseModel):
    current: str
    new: str = Field(min_length=8, max_length=1024)


@api.get("/vault")
async def vault_status(request: Request):
    core = core_of(request)
    st = core.vault.status()
    st["encrypted_files"] = await core.db.scalar("SELECT COUNT(*) FROM files WHERE encrypted=1")
    return st


@api.post("/vault/create")
async def vault_create(body: VaultPass, request: Request):
    core = core_of(request)
    await core.vault.create(body.passphrase)
    await core.activity("vault", "Vault created")
    await core.on_vault_unlocked()
    return core.vault.status()


@api.post("/vault/unlock")
async def vault_unlock(body: VaultPass, request: Request):
    core = core_of(request)
    ip = client_ip(request, core.settings.trust_proxy_headers)
    if wait := core.auth.limiter.check("vault:" + ip):
        raise HTTPException(429, f"Too many attempts; try again in {wait}s")
    try:
        await core.vault.unlock(body.passphrase)
    except Exception:
        core.auth.limiter.fail("vault:" + ip)
        raise HTTPException(401, "Wrong vault passphrase")
    await core.activity("vault", "Vault unlocked")
    await core.on_vault_unlocked()
    return core.vault.status()


@api.post("/vault/lock")
async def vault_lock(request: Request):
    core = core_of(request)
    core.vault.lock()
    core.on_vault_locked()
    return core.vault.status()


@api.post("/vault/change")
async def vault_change(body: VaultChange, request: Request):
    core = core_of(request)
    try:
        await core.vault.change_passphrase(body.current, body.new)
    except Exception as exc:
        raise HTTPException(400, f"Could not change passphrase: {exc}")
    await core.activity("vault", "Vault passphrase changed")
    return core.vault.status()


@api.post("/vault/export")
async def vault_export(body: VaultPass, request: Request):
    blob = await core_of(request).vault.export_recovery(body.passphrase)
    return Response(blob, media_type="application/octet-stream",
                    headers={"Content-Disposition": content_disposition("telegram-drive-recovery.tdrec", False)})


@api.post("/vault/import")
async def vault_import(request: Request, file: UploadFile = File(...), recovery_passphrase: str = Form(...),
                       new_passphrase: str = Form(...)):
    core = core_of(request)
    blob = await file.read(2 << 20)
    try:
        await core.vault.import_recovery(blob, recovery_passphrase, new_passphrase)
    except Exception as exc:
        raise HTTPException(400, f"Recovery import failed: {exc}")
    await core.activity("vault", "Vault restored from recovery bundle")
    await core.on_vault_unlocked()
    return core.vault.status()


# =========================================================================== sync

class SyncSettingsBody(BaseModel):
    enabled: bool | None = None
    scanner: Literal["full", "incremental"] | None = None
    debounce_ms: int | None = None


class SyncPairBody(BaseModel):
    local_path: str
    channel_id: int
    label: str | None = None
    direction: Literal["upload_only", "download_only", "bidirectional"] = "upload_only"
    encryption: Literal["standard", "vault"] = "standard"
    preferences: dict | None = None
    is_active: bool = False


class SyncPairPatch(BaseModel):
    label: str | None = None
    direction: Literal["upload_only", "download_only", "bidirectional"] | None = None
    encryption: Literal["standard", "vault"] | None = None
    preferences: dict | None = None
    is_active: bool | None = None


class ResolveBody(BaseModel):
    pair_id: int
    path: str
    resolution: Literal["keep_local", "keep_remote", "keep_both"]


@api.get("/sync")
async def sync_overview(request: Request):
    s = core_of(request).sync
    return {"status": await s.status(), "pairs": await s.list_pairs()}


@api.put("/sync/settings")
async def sync_settings(body: SyncSettingsBody, request: Request):
    return await core_of(request).sync.update_settings(body.enabled, body.scanner, body.debounce_ms)


@api.post("/sync/pairs")
async def sync_add(body: SyncPairBody, request: Request):
    return await core_of(request).sync.add_pair(body.local_path, body.channel_id, body.label, body.direction,
                                               body.preferences, body.encryption, body.is_active)


@api.patch("/sync/pairs/{pair_id}")
async def sync_patch(pair_id: int, body: SyncPairPatch, request: Request):
    return await core_of(request).sync.update_pair(pair_id, **body.model_dump())


@api.delete("/sync/pairs/{pair_id}")
async def sync_remove(pair_id: int, request: Request):
    await core_of(request).sync.remove_pair(pair_id)
    return {"ok": True}


@api.get("/sync/pairs/{pair_id}/preview")
async def sync_preview(pair_id: int, request: Request):
    return await core_of(request).sync.preview(pair_id)


@api.get("/sync/conflicts")
async def sync_conflicts(request: Request):
    return await core_of(request).sync.conflicts()


@api.post("/sync/conflicts/resolve")
async def sync_resolve(body: ResolveBody, request: Request):
    await core_of(request).sync.resolve(body.pair_id, body.path, body.resolution)
    return {"ok": True}


@api.get("/sync/log")
async def sync_log(request: Request, limit: int = 100, pair_id: int | None = None):
    return await core_of(request).sync.log_entries(limit, pair_id)


@api.post("/sync/run")
async def sync_run(request: Request):
    s = core_of(request).sync
    s._last_remote.clear()
    s.trigger()
    return {"ok": True}


# =========================================================================== settings

class PrefsBody(BaseModel):
    trash_days: int | None = Field(None, ge=0, le=90)
    default_protection: Literal["standard", "vault"] | None = None
    video_mode: Literal["media", "file"] | None = None
    url_allow_private: bool | None = None
    auto_lock_minutes: int | None = Field(None, ge=0, le=24 * 60)


class ProxyBody(BaseModel):
    enabled: bool = False
    type: Literal["socks5", "socks4", "http", "mtproxy"] = "socks5"
    host: str = ""
    port: int = Field(1080, ge=1, le=65535)
    username: str = ""
    password: str | None = None  # None keeps the stored password
    secret: str | None = None


class BandwidthBody(BaseModel):
    up_kbs: int = Field(0, ge=0)
    down_kbs: int = Field(0, ge=0)
    weekly_limit_gb: int = Field(0, ge=0)


class ApiKeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scope: Literal["full", "read"] = "full"


class WebDavBody(BaseModel):
    enabled: bool
    write_enabled: bool = False
    username: str = Field("tgdrive", min_length=1, max_length=64)


@api.get("/settings")
async def get_settings(request: Request):
    core = core_of(request)
    proxy = await core.tg.proxy_settings()
    proxy = {k: v for k, v in proxy.items() if k not in ("password", "secret")} | {
        "has_password": bool(proxy.get("password")), "has_secret": bool(proxy.get("secret"))}
    webdav = await core.auth.webdav_settings()
    base = core.settings.public_url or str(request.base_url).rstrip("/")
    return {
        "prefs": await core.prefs(),
        "proxy": proxy,
        "bandwidth": (await core.bandwidth.stats(1))["config"],
        "transfers": core.transfers.limits,
        "webdav": {"enabled": webdav["enabled"], "write_enabled": webdav["write_enabled"],
                   "username": webdav.get("username", "tgdrive"), "has_token": bool(webdav.get("token_hash")),
                   "url": f"{base.rstrip('/')}/dav/"},
        "api": {"base_url": f"{base.rstrip('/')}/api/v1", "docs_url": f"{base.rstrip('/')}/api/v1/docs"},
        "server": {"data_dir": str(core.settings.data_dir), "sync_root": str(core.settings.sync_root),
                   "admin_from_env": bool(core.settings.admin_password), "version": request.app.version,
                   "uptime_s": int(time.time() - core.started_at), "ffmpeg": bool(__import__("shutil").which("ffmpeg"))},
    }


@api.put("/settings/prefs")
async def put_prefs(body: PrefsBody, request: Request):
    return await core_of(request).set_prefs(body.model_dump(exclude_none=True))


@api.put("/settings/proxy")
async def put_proxy(body: ProxyBody, request: Request):
    core = core_of(request)
    current = await core.tg.proxy_settings()
    data = body.model_dump()
    if data["password"] is None:
        data["password"] = current.get("password", "")
    if data["secret"] is None:
        data["secret"] = current.get("secret", "")
    await core.db.set("network.proxy", data)
    asyncio.create_task(core.tg.start())  # reconnect through the new route
    return {"ok": True}


@api.put("/settings/bandwidth")
async def put_bandwidth(body: BandwidthBody, request: Request):
    core = core_of(request)
    await core.bandwidth.configure(body.up_kbs, body.down_kbs, body.weekly_limit_gb)
    return await core.bandwidth.stats()


@api.get("/api-keys")
async def api_keys(request: Request):
    return await core_of(request).auth.list_api_keys()


@api.post("/api-keys")
async def create_api_key(body: ApiKeyBody, request: Request):
    core = core_of(request)
    key = await core.auth.create_api_key(body.name, body.scope)
    await core.activity("security", f"API key '{body.name}' created")
    return key


@api.delete("/api-keys/{key_id}")
async def delete_api_key(key_id: int, request: Request):
    await core_of(request).auth.delete_api_key(key_id)
    return {"ok": True}


@api.put("/settings/webdav")
async def put_webdav(body: WebDavBody, request: Request):
    core = core_of(request)
    cfg = await core.auth.webdav_settings()
    token = None
    if body.enabled and not cfg.get("token_hash"):
        token = await core.auth.regenerate_webdav_token()
        cfg = await core.auth.webdav_settings()
    cfg.update(enabled=body.enabled, write_enabled=body.write_enabled, username=body.username)
    await core.db.set("webdav", cfg)
    return {"ok": True, "token": token}


@api.post("/settings/webdav/token")
async def regen_webdav(request: Request):
    core = core_of(request)
    token = await core.auth.regenerate_webdav_token()
    await core.activity("security", "WebDAV password regenerated")
    return {"token": token}


# =========================================================================== stats & activity

@api.get("/storage/stats")
async def storage_stats(request: Request):
    return await core_of(request).files.storage_stats()


@api.get("/storage/duplicates")
async def storage_duplicates(request: Request):
    return await core_of(request).files.duplicates()


@api.get("/storage/empty-folders")
async def storage_empty(request: Request):
    return await core_of(request).files.empty_folders()


@api.get("/bandwidth")
async def bandwidth(request: Request, days: int = 30):
    return await core_of(request).bandwidth.stats(days)


@api.get("/activity")
async def activity(request: Request, limit: int = 200):
    return await core_of(request).db.fetchall("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (min(limit, 1000),))


@api.get("/system")
async def system(request: Request):
    core = core_of(request)
    usage = os.statvfs(core.settings.data_dir)
    return {"data_free_bytes": usage.f_bavail * usage.f_frsize, "data_total_bytes": usage.f_blocks * usage.f_frsize,
            "telegram": core.tg.status(), "vault": core.vault.status(),
            "index": await core.db.fetchone("SELECT COUNT(*) AS files, COALESCE(SUM(size),0) AS bytes FROM files")}


# =========================================================================== websocket

async def websocket_endpoint(ws: WebSocket):
    core: Core = ws.app.state.core
    if not await core.auth.valid_session(ws.cookies.get(SESSION_COOKIE)):
        await ws.close(code=4401)
        return
    await ws.accept()
    q = bus.subscribe()
    await ws.send_json({"type": "hello", "data": {"telegram": core.tg.status(), "vault": core.vault.status()}})
    try:
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), 25)
                await ws.send_json(msg)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "ping"})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unsubscribe(q)


__all__ = ["api", "public", "websocket_endpoint", "CSRF_HEADER"]

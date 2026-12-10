"""REST API v1 — route-compatible with the Telegram Drive desktop REST API.

Authentication: ``X-API-Key`` header (keys created in Settings → API). Keys with
``read`` scope may only use GET routes. OpenAPI: /api/v1/openapi.json, docs: /api/v1/docs.
"""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..files import EncryptedUnavailable
from ..telegram.service import SAVED
from .common import content_disposition, error_response, stream_file

HOME_ALIASES = {"", "null", "none", "None", "home", "saved"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


class CopyBody(BaseModel):
    folder_id: int | None = None
    source_folder_id: int | None = None

class PatchBody(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=1024)
    folder_id: int | None = None
    source_folder_id: int | None = None

class BulkBody(BaseModel):
    action: Literal["delete", "move", "archive"]
    file_ids: list[int] = Field(min_length=1, max_length=1000)
    folder_id: int | None = None
    payload: dict | None = None

class FolderBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)


def create_rest_app(version: str) -> FastAPI:
    app = FastAPI(title="Telegram Drive REST API", version=version, docs_url="/docs", redoc_url=None,
                  openapi_url="/openapi.json",
                  description="Programmatic access to files and folders. Send `X-API-Key` with every request.")

    @app.middleware("http")
    async def auth(request: Request, call_next):
        path = request.url.path
        if path.endswith(("/health", "/openapi.json", "/docs")):
            return await call_next(request)
        core = request.app.state.core
        key = await core.auth.check_api_key(request.headers.get("x-api-key"))
        if not key:
            code = "UNAUTHORIZED" if await core.auth.list_api_keys() else "NO_KEY_CONFIGURED"
            return JSONResponse({"error": {"code": code, "message": "Invalid or missing API key"}}, status_code=401)
        if key["scope"] == "read" and request.method not in ("GET", "HEAD"):
            return JSONResponse({"error": {"code": "FORBIDDEN", "message": "This API key is read-only"}}, status_code=403)
        if not core.tg.ready and not path.endswith("/health"):
            return JSONResponse({"error": {"code": "NOT_CONNECTED", "message": "Telegram is not connected"}}, status_code=503)
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def _api_error(_, exc: ApiError):
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_, exc: RequestValidationError):
        return JSONResponse({"error": {"code": "INVALID_QUERY", "message": str(exc.errors()[:3])}}, status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_, exc: StarletteHTTPException):
        return JSONResponse({"error": {"code": "NOT_FOUND" if exc.status_code == 404 else "ERROR",
                                       "message": str(exc.detail)}}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _domain(_, exc: Exception):
        return error_response(exc, rest_style=True)

    def core(request: Request):
        return request.app.state.core

    def folder_param(value: str | None) -> int | None:
        if value is None:
            return None
        if value in HOME_ALIASES:
            return SAVED
        try:
            return int(value)
        except ValueError:
            raise ApiError(400, "INVALID_FOLDER_ID", f"Invalid folder_id: {value}")

    def file_id(value: int) -> int:
        if not 0 < value < 2**31:
            raise ApiError(400, "INVALID_FILE_ID", "File identifiers are positive 32-bit integers")
        return value

    def timestamp(value: str | None) -> int | None:
        if not value:
            return None
        try:
            if value.isdigit():
                return int(value)
            if len(value) == 10:
                return int(dt.datetime.fromisoformat(value).replace(tzinfo=dt.timezone.utc).timestamp())
            return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            raise ApiError(400, "INVALID_TIMESTAMP", f"Invalid timestamp: {value}")

    def present(r: dict, fields: list[str] | None = None) -> dict:
        out = {"id": r["message_id"], "folder_id": None if r["folder_id"] == SAVED else r["folder_id"],
               "name": r["name"], "size": r["size"], "mime_type": r["mime_type"],
               "created_at": dt.datetime.fromtimestamp(r["date"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "encrypted": bool(r["encrypted"])}
        return {k: v for k, v in out.items() if k in fields} if fields else out

    async def resolve_folder(request: Request, message_id: int, folder: str | None) -> int:
        fid = folder_param(folder)
        return fid if fid is not None else await core(request).files.find_message_folder(message_id)

    async def plain_only(request: Request, fid: int, mid: int) -> dict:
        row = await core(request).files.get(fid, mid)
        if row["encrypted"]:
            raise ApiError(409, "ENCRYPTED_ROUTE_UNAVAILABLE", "This operation is unavailable for encrypted files")
        return row

    # ------------------------------------------------------------------ health
    @app.get("/health")
    async def health(request: Request):
        return {"status": "ok", "version": version, "telegram": core(request).tg.auth.status}

    # ------------------------------------------------------------------ files
    @app.get("/files")
    async def list_files(request: Request, response: Response, page: int = Query(1, ge=1),
                         limit: int = Query(20, ge=1, le=100), folder_id: str | None = None, search: str | None = None,
                         offset_id: int | None = None, sort: Literal["name", "size", "created_at"] = "created_at",
                         order: Literal["asc", "desc"] = "asc", mime_type: str | None = None,
                         created_after: str | None = None, created_before: str | None = None,
                         size_min: int | None = None, size_max: int | None = None, fields: str | None = None,
                         refresh: bool = False):
        c = core(request)
        fid = folder_param(folder_id)
        if refresh and fid is not None:
            await c.inventory.sync_folder(fid)
        rows, total = await c.files.list(fid, search=search, sort=sort, order=order, limit=limit,
                                         offset=(page - 1) * limit, mime=mime_type, after=timestamp(created_after),
                                         before=timestamp(created_before), size_min=size_min, size_max=size_max,
                                         max_id=offset_id)
        complete = not await c.db.scalar("SELECT COUNT(*) FROM folders WHERE scan_complete=0")
        response.headers["X-Inventory-Complete"] = str(complete).lower()
        flist = [f.strip() for f in fields.split(",")] if fields else None
        data = [present(r, flist) for r in rows]
        pages = max(1, -(-total // limit))
        return {"data": data, "files": data, "page": page, "limit": limit, "total": total, "complete": complete,
                "pagination": {"page": page, "limit": limit, "total": total, "total_pages": pages,
                               "has_next": page < pages, "has_prev": page > 1}}

    @app.get("/files/search")
    async def search(request: Request, response: Response, q: str, folder_id: str | None = None, refresh: bool = False):
        c = core(request)
        fid = folder_param(folder_id)
        if refresh and fid is not None:
            await c.inventory.sync_folder(fid)
        rows, _ = await c.files.list(fid, search=q, limit=1000)
        response.headers["X-Inventory-Complete"] = str(not await c.db.scalar("SELECT COUNT(*) FROM folders WHERE scan_complete=0")).lower()
        return [present(r) for r in rows]

    @app.get("/files/{message_id}")
    async def get_file(request: Request, message_id: int, folder_id: str | None = None):
        mid = file_id(message_id)
        return present(await core(request).files.get(await resolve_folder(request, mid, folder_id), mid))

    @app.api_route("/files/{message_id}/download", methods=["GET", "HEAD"])
    async def download(request: Request, message_id: int, folder_id: str | None = None):
        mid = file_id(message_id)
        fid = await resolve_folder(request, mid, folder_id)
        await plain_only(request, fid, mid)
        return stream_file(request, await core(request).files.open(fid, mid), inline=False)

    @app.get("/files/{message_id}/thumbnail")
    async def thumbnail(request: Request, message_id: int, folder_id: str | None = None):
        mid = file_id(message_id)
        fid = await resolve_folder(request, mid, folder_id)
        await plain_only(request, fid, mid)
        data = await core(request).files.thumbnail(fid, mid)
        if not data:
            raise ApiError(404, "NOT_FOUND", "No thumbnail for this file")
        return Response(data, media_type="image/jpeg")

    @app.get("/files/{message_id}/media-info")
    async def media_info(request: Request, message_id: int, folder_id: str | None = None):
        mid = file_id(message_id)
        fid = await resolve_folder(request, mid, folder_id)
        r = await plain_only(request, fid, mid)
        return {"id": mid, "kind": r["kind"], "duration": r["duration"], "width": r["width"], "height": r["height"],
                "title": r["title"], "performer": r["performer"], "mime_type": r["mime_type"]}

    @app.post("/files")
    async def upload(request: Request, file: UploadFile = File(...), folder_id: str | None = Form(None)):
        c = core(request)
        fid = folder_param(folder_id) or SAVED
        name = Path((file.filename or "file").replace("\\", "/")).name[:255] or "file"
        with tempfile.NamedTemporaryFile(dir=c.settings.staging_dir, prefix="api-", delete=False) as tmp:
            size = 0
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > 2_000_000_000:
                    Path(tmp.name).unlink(missing_ok=True)
                    raise ApiError(413, "FILE_TOO_LARGE", "File exceeds 2,000,000,000 bytes")
                tmp.write(chunk)
        try:
            rec = await c.files.upload_path(Path(tmp.name), fid, name=name, mime=file.content_type
                                            if file.content_type and file.content_type != "application/octet-stream" else None)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return present(await c.files.get(fid, rec["message_id"]))

    @app.delete("/files/{message_id}")
    async def delete(request: Request, message_id: int, folder_id: str | None = None):
        mid = file_id(message_id)
        fid = await resolve_folder(request, mid, folder_id)
        await core(request).files.delete(fid, [mid], permanent=True)
        return {"success": True, "id": mid}


    @app.post("/files/{message_id}/copy")
    async def copy(request: Request, message_id: int, body: CopyBody):
        mid = file_id(message_id)
        src = body.source_folder_id if body.source_folder_id is not None else await core(request).files.find_message_folder(mid)
        out = await core(request).files.copy(src, body.folder_id or SAVED, [mid])
        if not out:
            raise ApiError(502, "MOVE_COPY_INCOMPLETE", "Telegram did not return the copy")
        return present(out[0])


    @app.patch("/files/{message_id}")
    async def patch(request: Request, message_id: int, body: PatchBody):
        c = core(request)
        mid = file_id(message_id)
        src = body.source_folder_id if body.source_folder_id is not None else await c.files.find_message_folder(mid)
        await plain_only(request, src, mid)
        fid = src
        if body.folder_id is not None and body.folder_id != src:
            moved = await c.files.move(src, body.folder_id, [mid])
            fid, mid = body.folder_id, moved[0]["message_id"]
        if body.name:
            await c.files.rename(fid, mid, body.name)
        return present(await c.files.get(fid, mid))


    @app.post("/files/bulk")
    async def bulk(request: Request, body: BulkBody):
        c = core(request)
        ids = [file_id(i) for i in body.file_ids]
        src = body.folder_id if body.folder_id is not None else SAVED
        if body.action == "delete":
            await c.files.delete(src, ids, permanent=True)
            return {"success": True, "deleted": len(ids)}
        for i in ids:
            await plain_only(request, src, i)
        if body.action == "move":
            target = (body.payload or {}).get("folder_id")
            moved = await c.files.move(src, target if target is not None else SAVED, ids)
            return {"success": True, "moved": [present(m) for m in moved]}
        gen = c.files.zip_stream([(src, i) for i in ids], max_bytes=256 << 20)
        try:
            first = await gen.__anext__()
        except EncryptedUnavailable:
            raise ApiError(409, "ENCRYPTED_BULK_ACTION_UNAVAILABLE", "Encrypted files cannot be archived")
        except ValueError as exc:
            raise ApiError(413, "ARCHIVE_TOO_LARGE", str(exc))

        async def body_iter():
            yield first
            async for chunk in gen:
                yield chunk
        return StreamingResponse(body_iter(), media_type="application/zip",
                                 headers={"Content-Disposition": content_disposition("files.zip", False)})

    # ------------------------------------------------------------------ folders

    @app.get("/folders")
    async def folders(request: Request):
        rows = await core(request).db.fetchall(
            """SELECT fo.id, fo.name, (SELECT COUNT(*) FROM files f WHERE f.folder_id=fo.id) AS file_count,
               (SELECT COALESCE(SUM(size),0) FROM files f WHERE f.folder_id=fo.id) AS size_bytes
               FROM folders fo WHERE fo.id != 0 ORDER BY fo.position""")
        return rows

    @app.post("/folders")
    async def create_folder(request: Request, body: FolderBody):
        c = core(request)
        f = await c.tg.create_folder(body.name)
        await c.inventory.add_folder(f)
        return {"id": f["id"], "name": f["name"]}

    @app.patch("/folders/{folder_id}")
    async def rename_folder(request: Request, folder_id: int, body: FolderBody):
        c = core(request)
        await c.tg.rename_folder(folder_id, body.name)
        await c.db.execute("UPDATE folders SET name=? WHERE id=?", (body.name, folder_id))
        return {"id": folder_id, "name": body.name}

    @app.delete("/folders/{folder_id}")
    async def delete_folder(request: Request, folder_id: int):
        c = core(request)
        await c.tg.delete_folder(folder_id)
        await c.inventory.forget_folder(folder_id)
        return {"success": True}

    @app.get("/folders/empty")
    async def empty(request: Request, response: Response):
        c = core(request)
        response.headers["X-Inventory-Complete"] = str(not await c.db.scalar("SELECT COUNT(*) FROM folders WHERE scan_complete=0")).lower()
        return await c.files.empty_folders()

    # ------------------------------------------------------------------ storage
    @app.get("/storage/stats")
    async def stats(request: Request):
        s = await core(request).files.storage_stats()
        return {k: s[k] for k in ("total_storage_used_bytes", "total_file_count", "complete", "folders", "mime_types")}

    @app.get("/storage/duplicates")
    async def duplicates(request: Request, response: Response):
        c = core(request)
        response.headers["X-Inventory-Complete"] = str(not await c.db.scalar("SELECT COUNT(*) FROM folders WHERE scan_complete=0")).lower()
        return [{"name": g["name"], "size": g["size"], "files": [present(f) for f in g["files"]]}
                for g in await c.files.duplicates()]

    return app


_ = shutil  # keep import for future use (disk checks)

"""HTTP helpers: byte ranges, content disposition, error mapping."""

from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from telethon import errors as tl_errors

from ..bandwidth import QuotaExceeded
from ..crypto.tdenc2 import EnvelopeError
from ..files import EncryptedUnavailable, OpenFile, VaultLocked
from ..telegram.service import FolderNotFound, NotReady, flood_seconds

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def content_disposition(name: str, inline: bool) -> str:
    kind = "inline" if inline else "attachment"
    ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name) or "file"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"


def parse_range(header: str | None, size: int) -> tuple[int, int] | None | str:
    """Return (start, end), None for full content, or 'invalid' for 416."""
    if not header or size == 0:
        return None
    m = RANGE_RE.match(header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None  # malformed / multi-range: serve everything
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:
        start = max(0, size - int(m.group(2)))
        end = size - 1
    if start >= size or start > end:
        return "invalid"
    return start, min(end, size - 1)


def stream_file(request: Request, f: OpenFile, *, inline: bool = True, on_start=None,
                extra_headers: dict | None = None) -> Response:
    headers = {"Accept-Ranges": "bytes", "ETag": f.etag, "Cache-Control": "private, max-age=300",
               "Content-Disposition": content_disposition(f.name, inline), "X-Content-Type-Options": "nosniff"}
    headers.update(extra_headers or {})
    mime = f.mime
    if inline and (mime in ("text/html", "image/svg+xml", "application/xhtml+xml") or "javascript" in mime):
        mime = "text/plain; charset=utf-8"  # never render stored HTML/SVG on our origin
    if request.headers.get("if-none-match") == f.etag:
        return Response(status_code=304, headers=headers)
    rng = parse_range(request.headers.get("range"), f.size)
    if rng == "invalid":
        return Response(status_code=416, headers={"Content-Range": f"bytes */{f.size}"})
    start, end = rng if rng else (0, f.size - 1)
    headers["Content-Length"] = str(max(0, end - start + 1))
    status = 200
    if rng:
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{f.size}"
    if request.method == "HEAD" or f.size == 0:
        return Response(status_code=status, headers=headers, media_type=mime)
    if on_start and start == 0:
        on_start()
    return StreamingResponse(f.reader(start, end), status_code=status, headers=headers, media_type=mime)


def map_exception(exc: Exception) -> tuple[int, str, str]:
    """(status, code, message) for domain exceptions."""
    if isinstance(exc, NotReady):
        return 503, "NOT_CONNECTED", str(exc)
    if isinstance(exc, VaultLocked):
        return 423, "VAULT_LOCKED", str(exc)
    if isinstance(exc, EncryptedUnavailable):
        return 409, "ENCRYPTED_ROUTE_UNAVAILABLE", str(exc)
    if isinstance(exc, (FileNotFoundError, FolderNotFound)):
        return 404, "NOT_FOUND", str(exc) or "Not found"
    if isinstance(exc, PermissionError):
        return 403, "FORBIDDEN", str(exc)
    if isinstance(exc, QuotaExceeded):
        return 429, "QUOTA_EXCEEDED", str(exc)
    if isinstance(exc, EnvelopeError):
        return 422, "ENVELOPE_ERROR", str(exc)
    secs = flood_seconds(exc)
    if secs is not None:
        return 429, "FLOOD_WAIT", f"Telegram asks to wait {secs}s"
    if isinstance(exc, tl_errors.RPCError):
        return 502, "TELEGRAM_ERROR", f"{exc.__class__.__name__}: {exc}"
    if isinstance(exc, ValueError):
        return 400, "INVALID_REQUEST", str(exc)
    return 500, "INTERNAL", "Internal server error"


def error_response(exc: Exception, rest_style: bool = False) -> JSONResponse:
    status, code, message = map_exception(exc)
    headers = {}
    if status == 429 and code == "FLOOD_WAIT":
        headers["Retry-After"] = str(flood_seconds(exc))
    body = {"error": {"code": code, "message": message}} if rest_style else {"detail": message, "code": code}
    return JSONResponse(body, status_code=status, headers=headers)

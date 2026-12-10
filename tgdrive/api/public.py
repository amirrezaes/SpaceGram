"""Public share-link pages: /s/{token}."""

from __future__ import annotations

import html

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..security import client_ip
from .common import stream_file

router = APIRouter()

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store", "Cross-Origin-Opener-Policy": "same-origin",
}

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{title}</title><style>
:root{{color-scheme:light dark;--bg:#f6f7fb;--card:#fff;--fg:#111827;--muted:#6b7280;--accent:#2563eb;--border:#e5e7eb}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0b0f17;--card:#121826;--fg:#e5e7eb;--muted:#9ca3af;--border:#1f2937}}}}
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:24px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:28px;width:min(560px,100%);box-shadow:0 10px 30px rgba(0,0,0,.06)}}
h1{{font-size:18px;margin:0 0 4px;word-break:break-word}}.muted{{color:var(--muted);font-size:13px}}
.btn{{display:inline-flex;align-items:center;gap:8px;background:var(--accent);color:#fff;border:0;border-radius:10px;padding:11px 18px;
font-weight:600;text-decoration:none;cursor:pointer;font-size:15px}}input{{width:100%;padding:11px 12px;border-radius:10px;border:1px solid var(--border);
background:transparent;color:inherit;font-size:15px;margin:12px 0}}.err{{color:#dc2626;font-size:13px}}
.preview{{margin:18px 0;border-radius:12px;overflow:hidden;background:#000}}.preview img,.preview video{{display:block;width:100%;max-height:60vh;object-fit:contain}}
audio{{width:100%;margin:16px 0}}.brand{{margin-top:22px;font-size:12px;color:var(--muted)}}
</style></head><body><main class="card">{body}<div class="brand">Shared with Telegram Drive</div></main></body></html>"""


def _fmt(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=html.escape(title), body=body), status_code=status, headers=SECURITY_HEADERS)


def _message(title: str, text: str, status: int) -> HTMLResponse:
    return _page(title, f"<h1>{html.escape(title)}</h1><p class='muted'>{html.escape(text)}</p>", status)


@router.get("/s/{token}")
async def share_page(token: str, request: Request):
    core = request.app.state.core
    row, status = await core.shares.resolve(token)
    if status == 404:
        return _message("Link not found", "This link does not exist or was revoked.", 404)
    if status == 410:
        return _message("Link expired", "This share link is no longer available.", 410)
    if not core.shares.cookie_ok(row, request.cookies.get(core.shares.cookie_name(token))):
        return _password_form(token, row)
    name = html.escape(row["file_name"])
    from ..media import guess_mime
    mime = guess_mime(row["file_name"])
    raw = f"/s/{token}/raw"
    preview = ""
    if mime.startswith("image/") and not mime.endswith(("heic", "heif")):
        preview = f"<div class='preview'><img src='{raw}' alt=''></div>"
    elif mime.startswith("video/"):
        preview = f"<div class='preview'><video src='{raw}' controls preload='metadata'></video></div>"
    elif mime.startswith("audio/"):
        preview = f"<audio src='{raw}' controls preload='metadata'></audio>"
    expires = ""
    if row["expires_at"]:
        import datetime as dt
        expires = " · expires " + dt.datetime.fromtimestamp(row["expires_at"], dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    body = (f"<h1>{name}</h1><div class='muted'>{_fmt(row['file_size'])}{expires}</div>{preview}"
            f"<p><a class='btn' href='{raw}?download=1'>Download</a></p>")
    return _page(row["file_name"], body)


def _password_form(token: str, row: dict, error: str = "", status: int = 200) -> HTMLResponse:
    err = f"<p class='err'>{html.escape(error)}</p>" if error else ""
    body = (f"<h1>{html.escape(row['file_name'])}</h1><p class='muted'>This file is password protected.</p>{err}"
            f"<form method='post' action='/s/{token}/verify'><input type='password' name='password' "
            f"autocomplete='current-password' placeholder='Password' required autofocus>"
            f"<button class='btn' type='submit'>Unlock</button></form>")
    return _page("Protected file", body, status)


@router.post("/s/{token}/verify")
async def share_verify(token: str, request: Request, password: str = Form("", max_length=512)):
    core = request.app.state.core
    row, status = await core.shares.resolve(token)
    if status != 200:
        return _message("Link not available", "This link does not exist or has expired.", status)
    if not row["password_hash"]:
        return RedirectResponse(f"/s/{token}", status_code=302)
    key = f"{token}:{client_ip(request, core.settings.trust_proxy_headers)}"
    wait = core.shares.limiter.check(key)
    if wait:
        resp = _password_form(token, row, f"Too many attempts. Try again in {wait} seconds.", 429)
        resp.headers["Retry-After"] = str(wait)
        return resp
    if not core.shares.verify(row, password):
        core.shares.limiter.fail(key)
        return _password_form(token, row, "Incorrect password.", 401)
    core.shares.limiter.reset(key)
    resp = RedirectResponse(f"/s/{token}", status_code=302)
    resp.set_cookie(core.shares.cookie_name(token), core.shares.cookie_value(row), max_age=1800, httponly=True,
                    samesite="strict", path=f"/s/{token}", secure=core.settings.secure_cookies)
    return resp


@router.api_route("/s/{token}/raw", methods=["GET", "HEAD"])
async def share_raw(token: str, request: Request, download: bool = False):
    core = request.app.state.core
    row, status = await core.shares.resolve(token)
    if status != 200:
        return Response(status_code=status, headers=SECURITY_HEADERS)
    if not core.shares.cookie_ok(row, request.cookies.get(core.shares.cookie_name(token))):
        return Response(status_code=403, headers=SECURITY_HEADERS)
    if not core.tg.ready:
        return Response("Temporarily unavailable", status_code=503, headers=SECURITY_HEADERS)
    f = await core.files.open(row["folder_id"], row["message_id"], allow_encrypted=False)
    f.name = row["file_name"]

    def counted():
        import asyncio
        if download or not request.headers.get("range"):
            asyncio.create_task(core.shares.count_download(token))
    headers = {k: v for k, v in SECURITY_HEADERS.items() if k != "Cache-Control"}
    return stream_file(request, f, inline=not download, on_start=counted, extra_headers=headers)

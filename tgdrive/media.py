"""File metadata extraction, thumbnails (Pillow + pillow-heif) and video probing (ffmpeg)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import mimetypes
import shutil
from pathlib import Path

from PIL import Image, ImageOps
from telethon import types

from .crypto.tdenc2 import ENCRYPTED_CAPTION

log = logging.getLogger(__name__)

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - optional
    pass

Image.MAX_IMAGE_PIXELS = 8192 * 8192
THUMB_BOX = (480, 360)
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("text/markdown", ".md")


def guess_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def kind_for(mime: str | None, name: str) -> str:
    m = (mime or guess_mime(name)).lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    if m == "application/pdf":
        return "pdf"
    if m.startswith("text/") or m in ("application/json", "application/xml", "application/javascript"):
        return "text"
    if any(name.lower().endswith(e) for e in (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2")):
        return "archive"
    return "document"


def is_encrypted_message(caption: str, doc_name: str | None) -> bool:
    return caption == ENCRYPTED_CAPTION or bool(doc_name and doc_name.lower().endswith(".tdenc"))


def file_record(folder_id: int, msg: types.Message) -> dict | None:
    """Convert a Telegram message into a files-table row (None if not a file)."""
    media = msg.media
    caption = (msg.message or "").strip()
    if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        doc = media.document
        doc_name = None
        width = height = duration = title = performer = None
        is_video = is_audio = False
        for a in doc.attributes:
            if isinstance(a, types.DocumentAttributeFilename):
                doc_name = a.file_name
            elif isinstance(a, types.DocumentAttributeVideo):
                width, height, duration, is_video = a.w, a.h, a.duration, True
            elif isinstance(a, types.DocumentAttributeAudio):
                duration, title, performer, is_audio = a.duration, a.title, a.performer, True
            elif isinstance(a, types.DocumentAttributeSticker):
                return None
        encrypted = is_encrypted_message(caption, doc_name)
        mime = doc.mime_type or None
        if not doc_name:
            ext = mimetypes.guess_extension(mime or "") or ""
            doc_name = f"{'Video' if is_video else 'Audio' if is_audio else 'File'}-{msg.id}{ext}"
        # Desktop semantics: the caption (first line) is the display name when present.
        name = doc_name if encrypted or not caption else caption.splitlines()[0][:255]
        if encrypted:
            name, mime = "Protected file", "application/octet-stream"
        kind = "video" if is_video and not encrypted else kind_for(mime, name)
        return {
            "folder_id": folder_id, "message_id": msg.id, "name": name, "caption": caption,
            "size": doc.size, "mime_type": mime or guess_mime(name), "kind": "encrypted" if encrypted else kind,
            "date": int(msg.date.timestamp()), "edit_date": int(msg.edit_date.timestamp()) if msg.edit_date else None,
            "media_id": doc.id, "has_thumb": int(bool(doc.thumbs)), "encrypted": int(encrypted),
            "width": width, "height": height, "duration": duration, "title": title, "performer": performer,
            "uploaded_name": doc_name,
        }
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        photo = media.photo
        sizes = [s for s in photo.sizes if isinstance(s, (types.PhotoSize, types.PhotoSizeProgressive))]
        best = max(sizes, key=lambda s: s.w * s.h, default=None)
        size = 0
        if best is not None:
            size = best.size if isinstance(best, types.PhotoSize) else max(best.sizes)
        name = caption.splitlines()[0][:255] if caption else f"Photo-{msg.id}.jpg"
        return {
            "folder_id": folder_id, "message_id": msg.id, "name": name, "caption": caption, "size": size,
            "mime_type": "image/jpeg", "kind": "image", "date": int(msg.date.timestamp()),
            "edit_date": int(msg.edit_date.timestamp()) if msg.edit_date else None, "media_id": photo.id,
            "has_thumb": 1, "encrypted": 0, "width": best.w if best else None, "height": best.h if best else None,
            "duration": None, "title": None, "performer": None, "uploaded_name": f"Photo-{msg.id}.jpg",
        }
    return None


def pick_thumb(msg: types.Message):
    """Choose the Telegram thumbnail closest to ~60 KB (desktop heuristic)."""
    thumbs = []
    if msg.photo:
        thumbs = msg.photo.sizes
    elif msg.document and msg.document.thumbs:
        thumbs = msg.document.thumbs
    best, best_d = None, None
    for t in thumbs or []:
        size = getattr(t, "size", None)
        if isinstance(t, types.PhotoSizeProgressive):
            size = max(t.sizes)
        if not size or size > 16 << 20:
            continue
        d = abs(size - 60_000)
        if best_d is None or d < best_d:
            best, best_d = t, d
    return best


def render_thumbnail(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail(THUMB_BOX)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=82, optimize=True)
        return out.getvalue()


def render_display_jpeg(data: bytes, max_side: int = 2560) -> bytes:
    """Browser-displayable JPEG rendition (e.g. for HEIC originals)."""
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((max_side, max_side))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return out.getvalue()


async def _run(*args: str, timeout: float = 60) -> bytes:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"{args[0]} exited with {proc.returncode}")
    return out


async def probe_video(path: Path) -> dict | None:
    """Return {duration, width, height, streamable} via ffprobe, or None."""
    if not FFPROBE:
        return None
    try:
        raw = await _run(FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path))
        info = json.loads(raw)
    except Exception as exc:
        log.info("ffprobe failed for %s: %s", path.name, exc)
        return None
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        return None
    duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
    return {"duration": duration, "width": int(video.get("width") or 0), "height": int(video.get("height") or 0),
            "streamable": _moov_first(path)}


def _moov_first(path: Path) -> bool:
    """MP4 'faststart': moov atom precedes mdat, so players can stream immediately."""
    try:
        with open(path, "rb") as f:
            pos = 0
            for _ in range(64):
                f.seek(pos)
                head = f.read(16)
                if len(head) < 8:
                    return False
                size = int.from_bytes(head[:4], "big")
                atom = head[4:8]
                if atom == b"moov":
                    return True
                if atom == b"mdat":
                    return False
                if size == 1:
                    size = int.from_bytes(head[8:16], "big")
                if size < 8:
                    return False
                pos += size
    except OSError:
        pass
    return False


async def video_thumbnail(path: Path, at: float = 1.0) -> bytes | None:
    if not FFMPEG:
        return None
    try:
        raw = await _run(FFMPEG, "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1",
                         "-vf", "scale=320:320:force_original_aspect_ratio=decrease", "-f", "image2", "-c:v",
                         "mjpeg", "-q:v", "5", "pipe:1", timeout=60)
        return raw if 0 < len(raw) < 200 * 1024 else None
    except Exception:
        return None

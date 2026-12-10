"""WebDAV access (WsgiDAV) mounted at /dav, bridged to the async Telegram layer.

Layout: ``/<Folder name>/<file name>`` (two levels). Saved Messages appears as
"Saved Messages". Authentication: HTTP Basic, username + generated token.
Mutations require write mode. Encrypted files are listed read-only and are
decrypted on read only while the vault is unlocked.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import tempfile
import time
from pathlib import Path

from wsgidav import util
from wsgidav.dav_error import HTTP_FORBIDDEN, HTTP_NOT_FOUND, DAVError
from wsgidav.dav_provider import DAVCollection, DAVNonCollection, DAVProvider
from wsgidav.dc.base_dc import BaseDomainController
from wsgidav.wsgidav_app import WsgiDAVApp

from .files import FileService, VaultLocked
from .inventory import Inventory
from .security import Auth
from .telegram.service import SAVED, TelegramService

log = logging.getLogger(__name__)

SAVED_NAME = "Saved Messages"
INDEX_TTL = 30
SYSTEM_FILES = re.compile(r"^(\._.*|\.DS_Store|desktop\.ini|Thumbs\.db)$", re.I)
RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$", re.I)


def sanitize(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = "Untitled"
    if RESERVED.match(name):
        name = "_" + name
    return name[:240]


class Bridge:
    """Runs coroutines on the main event loop from WSGI worker threads."""

    def __init__(self, loop: asyncio.AbstractEventLoop, tg: TelegramService, inv: Inventory, files: FileService,
                 auth: Auth, staging: Path):
        self.loop, self.tg, self.inv, self.files, self.auth, self.staging = loop, tg, inv, files, auth, staging
        self._index: dict[int, tuple[float, dict[str, dict]]] = {}
        self._folders: tuple[float, dict[str, int]] | None = None
        self.pending: dict[tuple[int, str], float] = {}  # zero-byte placeholders

    def run(self, coro, timeout: float = 600):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    @property
    def writable(self) -> bool:
        return bool(self.run(self.auth.webdav_settings()).get("write_enabled"))

    def folders(self) -> dict[str, int]:
        if self._folders and time.time() - self._folders[0] < INDEX_TTL:
            return self._folders[1]
        rows = self.run(self.files.db.fetchall("SELECT id, name FROM folders ORDER BY position"))
        out: dict[str, int] = {SAVED_NAME: SAVED}
        for r in rows:
            if r["id"] == SAVED:
                continue
            name = sanitize(r["name"])
            if name.lower() in {k.lower() for k in out}:
                name = f"{name} ({r['id']})"
            out[name] = r["id"]
        self._folders = (time.time(), out)
        return out

    def listing(self, folder_id: int) -> dict[str, dict]:
        cached = self._index.get(folder_id)
        if cached and time.time() - cached[0] < INDEX_TTL:
            return cached[1]
        rows, _ = self.run(self.files.list(folder_id, limit=50_000, sort="date", order="asc"))
        out: dict[str, dict] = {}
        lower: set[str] = set()
        for r in rows:
            name = sanitize(r["name"])
            if name.lower() in lower:
                stem, ext = os.path.splitext(name)
                name = f"{stem} ({r['message_id']}){ext}"
            lower.add(name.lower())
            out[name] = r
        self._index[folder_id] = (time.time(), out)
        return out

    def invalidate(self, folder_id: int | None = None) -> None:
        if folder_id is None:
            self._index.clear()
            self._folders = None
        else:
            self._index.pop(folder_id, None)


def _require_write(bridge: Bridge) -> None:
    if not bridge.writable:
        raise DAVError(HTTP_FORBIDDEN, "WebDAV is read-only (enable write mode in Settings)")


class RootCollection(DAVCollection):
    def __init__(self, path, environ, bridge: Bridge):
        super().__init__(path, environ)
        self.b = bridge

    def get_member_names(self):
        return list(self.b.folders())

    def get_member(self, name):
        fid = self.b.folders().get(name)
        return FolderCollection(util.join_uri(self.path, name), self.environ, self.b, fid) if fid is not None else None

    def create_collection(self, name):
        _require_write(self.b)
        if name == SAVED_NAME or name in self.b.folders():
            raise DAVError(HTTP_FORBIDDEN)
        f = self.b.run(self.b.tg.create_folder(name))
        self.b.run(self.b.inv.add_folder(f))
        self.b.invalidate()

    def get_display_info(self):
        return {"type": "Directory"}


class FolderCollection(DAVCollection):
    def __init__(self, path, environ, bridge: Bridge, folder_id: int):
        super().__init__(path, environ)
        self.b, self.fid = bridge, folder_id

    def get_display_info(self):
        return {"type": "Directory"}

    def get_member_names(self):
        names = list(self.b.listing(self.fid))
        names += [n for (fid, n) in self.b.pending if fid == self.fid and n not in names]
        return names

    def get_member(self, name):
        row = self.b.listing(self.fid).get(name)
        if row:
            return FileResource(util.join_uri(self.path, name), self.environ, self.b, self.fid, row)
        if (self.fid, name) in self.b.pending:
            return PendingFile(util.join_uri(self.path, name), self.environ, self.b, self.fid, name)
        return None

    def create_empty_resource(self, name):
        _require_write(self.b)
        if SYSTEM_FILES.match(name) or sanitize(name) != name:
            raise DAVError(HTTP_FORBIDDEN, "Unsupported file name")
        self.b.pending[(self.fid, name)] = time.time()
        return PendingFile(util.join_uri(self.path, name), self.environ, self.b, self.fid, name)

    def create_collection(self, name):
        raise DAVError(HTTP_FORBIDDEN, "Nested folders are not supported")

    def support_recursive_delete(self):
        return True

    def delete(self):
        _require_write(self.b)
        if self.fid == SAVED:
            raise DAVError(HTTP_FORBIDDEN, "Saved Messages cannot be deleted")
        if self.b.listing(self.fid):
            raise DAVError(HTTP_FORBIDDEN, "Folder is not empty")
        self.b.run(self.b.tg.delete_folder(self.fid))
        self.b.run(self.b.inv.forget_folder(self.fid))
        self.b.invalidate()

    def handle_delete(self):
        self.delete()
        return True

    def support_recursive_move(self, dest_path):
        return True

    def handle_move(self, dest_path):
        _require_write(self.b)
        parts = [p for p in dest_path.strip("/").split("/") if p]
        if len(parts) != 1 or self.fid == SAVED:
            raise DAVError(HTTP_FORBIDDEN, "Only top-level folder renames are supported")
        self.b.run(self.b.tg.rename_folder(self.fid, parts[0]))
        self.b.run(self.b.files.db.execute("UPDATE folders SET name=? WHERE id=?", (parts[0], self.fid)))
        self.b.invalidate()
        return True


class _RemoteReader(io.RawIOBase):
    """Seekable read-only stream over a Telegram file, used for GET and ranges."""

    def __init__(self, bridge: Bridge, opened):
        self.b, self.f = bridge, opened
        self.pos = 0
        self._gen = None
        self._buf = b""

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, offset, whence=io.SEEK_SET):
        new = {io.SEEK_SET: offset, io.SEEK_CUR: self.pos + offset, io.SEEK_END: self.f.size + offset}[whence]
        if new != self.pos:
            self._close_gen()
            self.pos = new
        return self.pos

    def tell(self):
        return self.pos

    def _close_gen(self):
        if self._gen is not None:
            try:
                self.b.run(self._gen.aclose(), 30)
            except Exception:
                pass
        self._gen, self._buf = None, b""

    def read(self, n=-1):
        if self.pos >= self.f.size:
            return b""
        if n is None or n < 0:
            n = self.f.size - self.pos
        if self._gen is None:
            self._gen = self.f.reader(self.pos, self.f.size - 1)
        while len(self._buf) < n:
            try:
                self._buf += self.b.run(self._gen.__anext__(), 300)
            except StopAsyncIteration:
                break
        out, self._buf = self._buf[:n], self._buf[n:]
        self.pos += len(out)
        return out

    def close(self):
        self._close_gen()
        super().close()


class _Upload:
    """Spools a PUT body to staging, uploads to Telegram when WsgiDAV calls end_write."""

    def __init__(self, bridge: Bridge, fid: int, name: str, replace_id: int | None):
        self.b, self.fid, self.name, self.replace_id = bridge, fid, name, replace_id
        fd, path = tempfile.mkstemp(prefix="webdav-", dir=bridge.staging)
        self.path = Path(path)
        self.fh = os.fdopen(fd, "wb")

    def write(self, data):
        return self.fh.write(data)

    def close(self):
        if not self.fh.closed:
            self.fh.close()

    def finish(self, with_errors: bool) -> None:
        self.close()
        try:
            if with_errors:
                return
            if self.path.stat().st_size == 0:
                self.b.pending[(self.fid, self.name)] = time.time()
                return
            self.b.run(self.b.files.upload_path(self.path, self.fid, name=self.name), 3600)
            self.b.pending.pop((self.fid, self.name), None)
            if self.replace_id:
                self.b.run(self.b.files.delete(self.fid, [self.replace_id], permanent=True))
            self.b.invalidate(self.fid)
        finally:
            self.path.unlink(missing_ok=True)


class PendingFile(DAVNonCollection):
    def __init__(self, path, environ, bridge, fid, name):
        super().__init__(path, environ)
        self.b, self.fid, self.name = bridge, fid, name
        self._upload: _Upload | None = None

    def get_content_length(self):
        return 0

    def get_content_type(self):
        return util.guess_mime_type(self.name)

    def get_content(self):
        return io.BytesIO(b"")

    def get_etag(self):
        return None

    def support_etag(self):
        return False

    def support_ranges(self):
        return False

    def begin_write(self, *, content_type=None):
        _require_write(self.b)
        self._upload = _Upload(self.b, self.fid, self.name, None)
        return self._upload

    def end_write(self, *, with_errors):
        if self._upload:
            self._upload.finish(with_errors)

    def delete(self):
        self.b.pending.pop((self.fid, self.name), None)

    def handle_delete(self):
        self.delete()
        return True


class FileResource(DAVNonCollection):
    def __init__(self, path, environ, bridge: Bridge, fid: int, row: dict):
        super().__init__(path, environ)
        self.b, self.fid, self.row = bridge, fid, row
        self._upload: _Upload | None = None

    def get_content_length(self):
        return self.row["size"]

    def get_content_type(self):
        return self.row["mime_type"] or util.guess_mime_type(self.path)

    def get_creation_date(self):
        return self.row["date"]

    def get_last_modified(self):
        return self.row["edit_date"] or self.row["date"]

    def get_etag(self):
        return f"td-{self.row['message_id']}-{self.row['size']}"

    def support_etag(self):
        return True

    def support_ranges(self):
        return True

    def get_content(self):
        try:
            opened = self.b.run(self.b.files.open(self.fid, self.row["message_id"]))
        except VaultLocked:
            raise DAVError(HTTP_FORBIDDEN, "Unlock the vault to read encrypted files")
        except FileNotFoundError:
            raise DAVError(HTTP_NOT_FOUND)
        return io.BufferedReader(_RemoteReader(self.b, opened), buffer_size=512 * 1024)

    def begin_write(self, *, content_type=None):
        _require_write(self.b)
        if self.row["encrypted"]:
            raise DAVError(HTTP_FORBIDDEN, "Encrypted files cannot be overwritten over WebDAV")
        self._upload = _Upload(self.b, self.fid, self.path.rsplit("/", 1)[-1], self.row["message_id"])
        return self._upload

    def end_write(self, *, with_errors):
        if self._upload:
            self._upload.finish(with_errors)

    def delete(self):
        _require_write(self.b)
        self.b.run(self.b.files.delete(self.fid, [self.row["message_id"]], permanent=True))
        self.b.invalidate(self.fid)

    def handle_delete(self):
        self.delete()
        return True

    def _dest(self, dest_path: str) -> tuple[int, str]:
        parts = [p for p in dest_path.strip("/").split("/") if p]
        if len(parts) != 2:
            raise DAVError(HTTP_FORBIDDEN, "Files live exactly one level below a folder")
        fid = self.b.folders().get(parts[0])
        if fid is None:
            raise DAVError(HTTP_NOT_FOUND)
        return fid, parts[1]

    def handle_move(self, dest_path):
        _require_write(self.b)
        if self.row["encrypted"]:
            raise DAVError(HTTP_FORBIDDEN, "Encrypted files cannot be moved over WebDAV")
        fid, name = self._dest(dest_path)
        mid = self.row["message_id"]
        if fid != self.fid:
            moved = self.b.run(self.b.files.move(self.fid, fid, [mid]))
            mid = moved[0]["message_id"]
        if name != self.row["name"]:
            self.b.run(self.b.files.rename(fid, mid, name))
        self.b.invalidate()
        return True

    def handle_copy(self, dest_path, *, depth_infinity):
        _require_write(self.b)
        fid, name = self._dest(dest_path)
        copied = self.b.run(self.b.files.copy(self.fid, fid, [self.row["message_id"]]))
        if copied and name != self.row["name"] and not self.row["encrypted"]:
            self.b.run(self.b.files.rename(fid, copied[0]["message_id"], name))
        self.b.invalidate()
        return True


class TelegramProvider(DAVProvider):
    def __init__(self, bridge: Bridge):
        super().__init__()
        self.b = bridge

    def is_readonly(self):
        return False

    def get_resource_inst(self, path, environ):
        self._count_get_resource_inst += 1
        if not self.b.tg.ready:
            raise DAVError(503, "Telegram is not connected")
        parts = [p for p in path.strip("/").split("/") if p]
        root = RootCollection("/", environ, self.b)
        if not parts:
            return root
        folder = root.get_member(parts[0])
        if folder is None or len(parts) == 1:
            return folder
        if len(parts) == 2:
            return folder.get_member(parts[1])
        return None


def build_webdav_app(bridge: Bridge):
    auth = bridge.auth

    class DomainController(BaseDomainController):
        def __init__(self, wsgidav_app, config):
            super().__init__(wsgidav_app, config)

        def get_domain_realm(self, path_info, environ):
            return "Telegram Drive"

        def require_authentication(self, realm, environ):
            return True

        def basic_auth_user(self, realm, user_name, password, environ):
            return bool(bridge.run(auth.check_webdav(user_name, password), 30))

        def supports_http_digest_auth(self):
            return False

    config = {
        "provider_mapping": {"/": TelegramProvider(bridge)},
        "mount_path": "/dav",
        "http_authenticator": {"domain_controller": DomainController, "accept_basic": True,
                               "accept_digest": False, "default_to_digest": False},
        "lock_storage": True,
        "property_manager": True,
        "verbose": 1,
        "logging": {"enable": False, "enable_loggers": []},
        "dir_browser": {"enable": True, "response_trailer": "Telegram Drive WebDAV"},
        "hotfixes": {"re_encode_path_info": False},
    }
    return WsgiDAVApp(config)

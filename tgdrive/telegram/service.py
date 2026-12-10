"""Telegram connection, authentication and low-level operations (Telethon).

Model (compatible with Telegram Drive desktop):
  * Folder id 0 is Saved Messages; every other folder is a broadcast channel whose
    title contains ``[TD]`` (or whose about text has ``[telegram-drive-folder]``,
    or which the user adopted explicitly).
  * A file is any message carrying a Document or Photo.
  * Renaming a file edits its caption; move = forward + delete.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import string
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

from telethon import TelegramClient, errors, functions, types, utils
from telethon.network import connection as tl_connection
from telethon.sessions import SQLiteSession

from ..config import Settings
from ..db import Database
from ..events import bus

log = logging.getLogger(__name__)

SAVED = 0
TD_MARKER = "[TD]"
TD_ABOUT = "Telegram Drive Storage Folder\n[telegram-drive-folder]"
TD_ABOUT_MARKER = "[telegram-drive-folder]"
PHONE_RE = re.compile(r"^\+?[1-9]\d{6,14}$")
STREAM_ALIGN = 512 * 1024


class NotReady(Exception):
    """Telegram is not connected or not signed in."""


class FolderNotFound(Exception):
    pass


def strip_marker(title: str) -> str:
    for token in (" [TD]", " [td]", "[TD]", "[td]"):
        title = title.replace(token, "")
    return title.strip()


def flood_seconds(exc: BaseException) -> int | None:
    if isinstance(exc, errors.FloodWaitError):
        return int(exc.seconds)
    m = re.search(r"FLOOD_WAIT_(\d+)", str(exc))
    return int(m.group(1)) if m else None


@dataclass
class AuthState:
    status: str = "no_credentials"  # no_credentials|connecting|offline|code_required|password_required|ready|error
    phone: str | None = None
    code_type: str | None = None
    resend_at: float | None = None
    password_hint: str | None = None
    error: str | None = None
    qr_url: str | None = None
    qr_expires: float | None = None


class TelegramService:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.client: TelegramClient | None = None
        self.auth = AuthState()
        self.me: dict | None = None
        self._peers: dict[int, Any] = {}
        self._lock = asyncio.Lock()
        self._qr_task: asyncio.Task | None = None
        self._update_handlers: list[Callable[[TelegramClient], None]] = []
        self._watchdog: asyncio.Task | None = None

    # ------------------------------------------------------------------ status
    @property
    def ready(self) -> bool:
        return self.auth.status == "ready" and self.client is not None and self.client.is_connected()

    def require(self) -> TelegramClient:
        if not self.ready:
            raise NotReady("Telegram is not connected")
        return self.client

    def status(self) -> dict:
        a = self.auth
        return {
            "status": a.status, "phone": a.phone, "code_type": a.code_type,
            "resend_in": max(0, int(a.resend_at - time.time())) if a.resend_at else None,
            "password_hint": a.password_hint, "error": a.error, "qr_url": a.qr_url,
            "me": self.me, "connected": bool(self.client and self.client.is_connected()),
        }

    def _set(self, **kw) -> None:
        for k, v in kw.items():
            setattr(self.auth, k, v)
        bus.publish("auth", self.status())

    def on_client(self, register: Callable[[TelegramClient], None]) -> None:
        """Register a callback that attaches update handlers to each new client."""
        self._update_handlers.append(register)

    # ------------------------------------------------------------------ credentials / proxy
    async def credentials(self) -> tuple[int, str] | None:
        if self.settings.api_id and self.settings.api_hash:
            return self.settings.api_id, self.settings.api_hash
        creds = await self.db.get("telegram.credentials")
        return (int(creds["api_id"]), creds["api_hash"]) if creds else None

    async def set_credentials(self, api_id: int, api_hash: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", api_hash.strip().lower()):
            raise ValueError("api_hash must be 32 hexadecimal characters")
        await self.db.set("telegram.credentials", {"api_id": int(api_id), "api_hash": api_hash.strip().lower()})
        await self.start()

    async def proxy_settings(self) -> dict:
        return await self.db.get("network.proxy", {"enabled": False, "type": "socks5", "host": "", "port": 1080,
                                                  "username": "", "password": "", "secret": ""})

    async def _client_kwargs(self) -> dict:
        p = await self.proxy_settings()
        kw: dict[str, Any] = {"connection_retries": 5, "retry_delay": 2, "auto_reconnect": True,
                              "flood_sleep_threshold": 60, "request_retries": 5,
                              "device_model": "Telegram Drive Server", "system_version": "Docker",
                              "app_version": "1.0"}
        if p.get("enabled") and p.get("host"):
            if p["type"] == "mtproxy":
                kw["connection"] = tl_connection.ConnectionTcpMTProxyRandomizedIntermediate
                kw["proxy"] = (p["host"], int(p["port"]), p.get("secret", ""))
            else:
                kw["proxy"] = {"proxy_type": p["type"], "addr": p["host"], "port": int(p["port"]),
                               "username": p.get("username") or None, "password": p.get("password") or None,
                               "rdns": True}
        return kw

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        async with self._lock:
            await self._stop_client()
            creds = await self.credentials()
            if not creds:
                self._set(status="no_credentials")
                return
            self._set(status="connecting", error=None)
            api_id, api_hash = creds
            session = SQLiteSession(str(self.settings.session_path))
            self.client = TelegramClient(session, api_id, api_hash, **await self._client_kwargs())
            for register in self._update_handlers:
                register(self.client)
            try:
                await asyncio.wait_for(self.client.connect(), 60)
            except Exception as exc:  # network down, proxy wrong...
                log.warning("Telegram connect failed: %s", exc)
                self._set(status="offline", error=str(exc))
                self._ensure_watchdog()
                return
            if await self.client.is_user_authorized():
                await self._on_authorized()
            else:
                self._set(status="code_required" if self.auth.phone else "phone_required")
            self._ensure_watchdog()

    async def _stop_client(self) -> None:
        if self._qr_task:
            self._qr_task.cancel()
            self._qr_task = None
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
        self.client = None
        self._peers.clear()

    async def stop(self) -> None:
        if self._watchdog:
            self._watchdog.cancel()
        await self._stop_client()

    def _ensure_watchdog(self) -> None:
        if not self._watchdog or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        """Reconnect after network loss; Telethon auto-reconnect gives up eventually."""
        delay = 5
        while True:
            await asyncio.sleep(delay)
            try:
                if self.auth.status == "offline" or (self.client and not self.client.is_connected()
                                                     and self.auth.status == "ready"):
                    log.info("Reconnecting to Telegram")
                    await self.start()
                    delay = 5 if self.client and self.client.is_connected() else min(delay * 2, 300)
                else:
                    delay = 15
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Reconnect failed: %s", exc)
                delay = min(delay * 2, 300)

    async def _on_authorized(self) -> None:
        me = await self.client.get_me()
        self.me = {"id": me.id, "first_name": me.first_name, "last_name": me.last_name,
                   "username": me.username, "phone": me.phone, "premium": bool(getattr(me, "premium", False))}
        await self.db.set("telegram.owner_id", me.id)
        self._set(status="ready", error=None, qr_url=None, phone=None, code_type=None, password_hint=None)
        bus.publish("telegram.ready", self.me)

    # ------------------------------------------------------------------ auth: phone code
    async def request_code(self, phone: str) -> dict:
        phone = re.sub(r"[\s\-()]", "", phone)
        if not PHONE_RE.match(phone):
            raise ValueError("Enter the phone number in international format, e.g. +15551234567")
        if not self.client:
            await self.start()
        if not self.client or not self.client.is_connected():
            raise NotReady(self.auth.error or "Not connected to Telegram")
        sent = await self.client.send_code_request(phone)
        code_type = type(sent.type).__name__.replace("SentCodeType", "").lower()
        resend = time.time() + (sent.timeout or 60)
        self._set(status="code_required", phone=phone, code_type=code_type, resend_at=resend, error=None)
        return self.status()

    async def resend_code(self) -> dict:
        if not self.auth.phone:
            raise ValueError("Request a code first")
        if self.auth.resend_at and time.time() < self.auth.resend_at:
            raise ValueError(f"Wait {int(self.auth.resend_at - time.time())}s before requesting another code")
        sent = await self.client.send_code_request(self.auth.phone, force_sms=False)
        self._set(code_type=type(sent.type).__name__.replace("SentCodeType", "").lower(),
                  resend_at=time.time() + (sent.timeout or 60))
        return self.status()

    async def sign_in(self, code: str) -> dict:
        if not self.auth.phone:
            raise ValueError("Request a code first")
        try:
            await self.client.sign_in(self.auth.phone, code.strip().replace(" ", ""))
        except errors.SessionPasswordNeededError:
            await self._password_needed()
            return self.status()
        except errors.PhoneNumberUnoccupiedError:
            raise ValueError("This phone number has no Telegram account; sign up in an official app first")
        await self._on_authorized()
        return self.status()

    async def _password_needed(self) -> None:
        pwd = await self.client(functions.account.GetPasswordRequest())
        self._set(status="password_required", password_hint=pwd.hint)

    async def check_password(self, password: str) -> dict:
        try:
            await self.client.sign_in(password=password)
        except errors.PasswordHashInvalidError:
            raise ValueError("Incorrect password")
        await self._on_authorized()
        return self.status()

    async def cancel_login(self) -> dict:
        self._set(status="phone_required", phone=None, code_type=None, resend_at=None, qr_url=None)
        if self._qr_task:
            self._qr_task.cancel()
        return self.status()

    # ------------------------------------------------------------------ auth: QR
    async def start_qr(self) -> dict:
        if not self.client:
            await self.start()
        if not self.client or not self.client.is_connected():
            raise NotReady(self.auth.error or "Not connected to Telegram")
        if self._qr_task:
            self._qr_task.cancel()
        qr = await self.client.qr_login()
        self._set(status="qr", qr_url=qr.url, qr_expires=qr.expires.timestamp())
        self._qr_task = asyncio.create_task(self._qr_loop(qr))
        return self.status()

    async def _qr_loop(self, qr) -> None:
        try:
            for _ in range(20):  # ~10 minutes of rotating tokens
                try:
                    await qr.wait(timeout=max(5, qr.expires.timestamp() - time.time()))
                    await self._on_authorized()
                    return
                except asyncio.TimeoutError:
                    await qr.recreate()
                    self._set(qr_url=qr.url, qr_expires=qr.expires.timestamp())
                except errors.SessionPasswordNeededError:
                    await self._password_needed()
                    return
            self._set(status="phone_required", qr_url=None, error="QR code expired")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.exception("QR login failed")
            self._set(status="phone_required", qr_url=None, error=str(exc))

    async def logout(self) -> None:
        if self.client:
            try:
                await asyncio.wait_for(self.client.log_out(), 10)
            except Exception:
                pass
        await self._stop_client()
        for suffix in ("", "-journal", "-wal", "-shm"):
            p = self.settings.session_path.with_name(self.settings.session_path.name + suffix)
            p.unlink(missing_ok=True)
        self.me = None
        await self.db.delete("telegram.owner_id")
        await self.start()

    # ------------------------------------------------------------------ peers
    async def peer(self, folder_id: int):
        client = self.require()
        if folder_id == SAVED:
            return types.InputPeerSelf()
        if folder_id in self._peers:
            return self._peers[folder_id]
        row = await self.db.fetchone("SELECT access_hash FROM folders WHERE id=?", (folder_id,))
        if row and row["access_hash"] is not None:
            peer = types.InputPeerChannel(folder_id, row["access_hash"])
        else:
            try:
                peer = await client.get_input_entity(types.PeerChannel(folder_id))
            except (ValueError, errors.RPCError) as exc:
                raise FolderNotFound(f"Folder {folder_id} not found") from exc
        self._peers[folder_id] = peer
        return peer

    @staticmethod
    def folder_id_of(chat_id: int | None, me_id: int | None) -> int | None:
        """Map a Telethon marked chat id to our folder id."""
        if chat_id is None:
            return None
        if me_id is not None and chat_id == me_id:
            return SAVED
        if chat_id < 0:
            real, kind = utils.resolve_id(chat_id)
            if kind is types.PeerChannel:
                return real
        return None

    # ------------------------------------------------------------------ folders
    async def scan_folders(self) -> list[dict]:
        """Discover Telegram Drive channels among dialogs; returns raw folder dicts."""
        client = self.require()
        known = {r["id"] for r in await self.db.fetchall("SELECT id FROM folders WHERE id != 0")}
        found: list[dict] = []
        async for dialog in client.iter_dialogs():
            ent = dialog.entity
            if not isinstance(ent, types.Channel) or getattr(ent, "left", False):
                continue
            title = ent.title or ""
            match = TD_MARKER.lower() in title.lower() or ent.id in known
            if not match and ent.creator and ent.broadcast:
                try:
                    full = await client(functions.channels.GetFullChannelRequest(ent))
                    match = TD_ABOUT_MARKER in (full.full_chat.about or "")
                except errors.RPCError:
                    match = False
            if match:
                found.append({"id": ent.id, "name": strip_marker(title), "access_hash": ent.access_hash,
                              "username": ent.username, "creator": bool(ent.creator)})
                self._peers[ent.id] = types.InputPeerChannel(ent.id, ent.access_hash)
        return found

    async def list_channel_candidates(self) -> list[dict]:
        """Channels the user owns/admins that are not folders yet (for adoption)."""
        client = self.require()
        out = []
        async for dialog in client.iter_dialogs():
            ent = dialog.entity
            if isinstance(ent, types.Channel) and (ent.creator or ent.admin_rights) and not getattr(ent, "left", False):
                out.append({"id": ent.id, "title": ent.title, "access_hash": ent.access_hash,
                            "broadcast": bool(ent.broadcast), "username": ent.username})
        return out

    async def create_folder(self, name: str) -> dict:
        client = self.require()
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("Folder name must be 1-120 characters")
        res = await client(functions.channels.CreateChannelRequest(title=f"{name} {TD_MARKER}", about=TD_ABOUT,
                                                                   broadcast=True, megagroup=False))
        ch = next(c for c in res.chats if isinstance(c, types.Channel))
        try:
            await client(functions.messages.SetHistoryTTLRequest(peer=ch, period=0))
        except errors.RPCError:
            pass
        self._peers[ch.id] = types.InputPeerChannel(ch.id, ch.access_hash)
        return {"id": ch.id, "name": name, "access_hash": ch.access_hash, "username": None}

    async def rename_folder(self, folder_id: int, name: str) -> None:
        if folder_id == SAVED:
            raise ValueError("Saved Messages cannot be renamed")
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("Folder name must be 1-120 characters")
        await self.require()(functions.channels.EditTitleRequest(await self.peer(folder_id), f"{name} {TD_MARKER}"))

    async def delete_folder(self, folder_id: int) -> None:
        if folder_id == SAVED:
            raise ValueError("Saved Messages cannot be deleted")
        await self.require()(functions.channels.DeleteChannelRequest(await self.peer(folder_id)))
        self._peers.pop(folder_id, None)

    async def set_folder_public(self, folder_id: int, public: bool, username: str | None = None) -> str | None:
        client = self.require()
        peer = await self.peer(folder_id)
        if not public:
            await client(functions.channels.UpdateUsernameRequest(peer, ""))
            return None
        candidates: list[str]
        if username:
            candidates = [username]
        else:
            row = await self.db.fetchone("SELECT name FROM folders WHERE id=?", (folder_id,))
            base = re.sub(r"[^a-z0-9_]", "", (row["name"] if row else "folder").lower())[:30]
            if len(base) < 5:
                base += "_" + "".join(random.choices(string.ascii_lowercase, k=6))
            candidates = [base] + [f"{base}{i}" for i in range(1, 11)]
        for cand in candidates:
            if await client(functions.channels.CheckUsernameRequest(peer, cand)):
                await client(functions.channels.UpdateUsernameRequest(peer, cand))
                return cand
        raise ValueError("No available public username; try a different one")

    async def export_invite(self, folder_id: int) -> str:
        client = self.require()
        ent = await client.get_entity(await self.peer(folder_id))
        if getattr(ent, "username", None):
            return f"https://t.me/{ent.username}"
        res = await client(functions.messages.ExportChatInviteRequest(peer=ent))
        return res.link

    # ------------------------------------------------------------------ messages
    async def get_messages(self, folder_id: int, ids: list[int]) -> list[types.Message | None]:
        client = self.require()
        peer = await self.peer(folder_id)
        out: list = []
        for i in range(0, len(ids), 100):
            out.extend(await client.get_messages(peer, ids=ids[i:i + 100]))
        return out

    async def get_message(self, folder_id: int, message_id: int) -> types.Message:
        (msg,) = await self.get_messages(folder_id, [message_id])
        if msg is None or msg.media is None:
            raise FileNotFoundError("Message not found")
        return msg

    def iter_history(self, peer, *, min_id: int = 0, limit: int | None = None):
        return self.require().iter_messages(peer, min_id=min_id, limit=limit, wait_time=0)

    async def edit_caption(self, folder_id: int, message_id: int, caption: str) -> types.Message:
        client = self.require()
        return await client.edit_message(await self.peer(folder_id), message_id, text=caption,
                                         parse_mode=None, link_preview=False)

    async def delete_messages(self, folder_id: int, ids: list[int]) -> None:
        client = self.require()
        peer = await self.peer(folder_id)
        for i in range(0, len(ids), 100):
            await client.delete_messages(peer, ids[i:i + 100], revoke=True)

    async def forward(self, source: int, target: int, ids: list[int]) -> list[types.Message]:
        """Copy messages without the "forwarded from" header (keeps captions)."""
        client = self.require()
        src, dst = await self.peer(source), await self.peer(target)
        out: list[types.Message] = []
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            req = functions.messages.ForwardMessagesRequest(
                from_peer=src, id=batch, to_peer=dst, drop_author=True,
                random_id=[random.randrange(-2**63, 2**63) for _ in batch])
            res = await client(req)
            msgs = [m for m in (client._get_response_message(req, res, dst) or []) if m is not None]
            if len(msgs) != len(batch):
                raise RuntimeError("Some files were not copied; the originals were kept")
            out.extend(msgs)
        return out

    # ------------------------------------------------------------------ transfers
    async def upload_parts(self, read: Callable[[int], Any], size: int, name: str,
                           progress: Callable[[int, int], Any] | None = None, workers: int = 4):
        """Upload ``size`` bytes produced by async ``read(n)`` with parallel part requests.

        ``read`` is consumed strictly in order (required for streaming encryption);
        part requests are pipelined over the connection by ``workers`` coroutines.
        """
        client = self.require()
        part_size = self.settings.upload_part_kb * 1024
        part_count = max(1, (size + part_size - 1) // part_size)
        is_big = size > 10 * 1024 * 1024
        file_id = random.randrange(-2**63, 2**63)
        md5 = hashlib.md5() if not is_big else None
        queue: asyncio.Queue = asyncio.Queue(maxsize=workers * 2)
        done_bytes = 0

        async def producer():
            for index in range(part_count):
                data = await read(part_size)
                if (len(data) != part_size and index < part_count - 1) or (index == part_count - 1 and not data and size):
                    raise IOError("Source ended before its declared size")
                if md5 is not None:
                    md5.update(data)
                await queue.put((index, data))
            for _ in range(workers):
                await queue.put(None)

        async def worker():
            nonlocal done_bytes
            while (item := await queue.get()) is not None:
                index, data = item
                for attempt in range(6):
                    try:
                        if is_big:
                            ok = await client(functions.upload.SaveBigFilePartRequest(file_id, index, part_count, data))
                        else:
                            ok = await client(functions.upload.SaveFilePartRequest(file_id, index, data))
                        if not ok:
                            raise RuntimeError(f"Telegram rejected part {index}")
                        break
                    except (ConnectionError, asyncio.TimeoutError, errors.ServerError):
                        if attempt == 5:
                            raise
                        await asyncio.sleep(2 ** attempt)
                done_bytes += len(data)
                if progress:
                    r = progress(done_bytes, size)
                    if asyncio.iscoroutine(r):
                        await r

        tasks = [asyncio.create_task(producer())] + [asyncio.create_task(worker()) for _ in range(workers)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            raise
        if is_big:
            return types.InputFileBig(file_id, part_count, name or "file")
        return types.InputFile(file_id, part_count, name or "file", md5.hexdigest())

    async def send_uploaded(self, folder_id: int, input_file, *, name: str, mime: str | None,
                            caption: str = "", as_media: bool = False, attributes: list | None = None,
                            thumb: bytes | None = None) -> types.Message:
        client = self.require()
        peer = await self.peer(folder_id)
        attrs = [types.DocumentAttributeFilename(name)] + list(attributes or [])
        thumb_handle = await client.upload_file(thumb, file_name="thumb.jpg") if thumb else None
        media = types.InputMediaUploadedDocument(
            file=input_file, mime_type=mime or "application/octet-stream", attributes=attrs,
            thumb=thumb_handle, force_file=not as_media)
        req = functions.messages.SendMediaRequest(peer=peer, media=media, message=caption,
                                                  random_id=random.randrange(-2**63, 2**63))
        res = await client(req)
        msg = client._get_response_message(req, res, peer)
        if not getattr(msg, "id", None):
            raise RuntimeError("Telegram did not confirm the upload")
        return msg

    async def iter_range(self, message: types.Message, start: int, end: int) -> AsyncIterator[bytes]:
        """Yield bytes [start, end] (inclusive) of a message's media."""
        client = self.require()
        media = message.document or message.photo
        aligned = start - start % STREAM_ALIGN
        skip = start - aligned
        remaining = end - start + 1
        attempt = 0
        while remaining > 0:
            try:
                async for chunk in client.iter_download(media, offset=aligned, request_size=STREAM_ALIGN,
                                                        chunk_size=STREAM_ALIGN):
                    chunk = bytes(chunk)
                    aligned += len(chunk)
                    if skip:
                        chunk = chunk[skip:]
                        skip = 0
                    if len(chunk) > remaining:
                        chunk = chunk[:remaining]
                    remaining -= len(chunk)
                    attempt = 0
                    yield chunk
                    if remaining <= 0:
                        return
                return
            except errors.FileReferenceExpiredError:
                peer = await self.get_input_peer_of(message)
                fresh = await client.get_messages(peer, ids=message.id)
                if not fresh or not fresh.media:
                    raise FileNotFoundError("File was deleted")
                media = fresh.document or fresh.photo
            except (ConnectionError, asyncio.TimeoutError, errors.ServerError) as exc:
                attempt += 1
                if attempt > 5:
                    raise
                await asyncio.sleep(min(2 ** attempt, 30))
                log.info("Retrying download after %s", exc)

    async def get_input_peer_of(self, message: types.Message):
        return await self.require().get_input_entity(message.peer_id)

    async def download_thumb(self, message: types.Message, thumb: Any = -1) -> bytes | None:
        try:
            return await self.require().download_media(message, file=bytes, thumb=thumb)
        except (TypeError, ValueError, IndexError):
            return None

"""Web UI authentication, API keys and simple rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config import Settings
from .db import Database

SESSION_COOKIE = "tgd_session"
CSRF_HEADER = "x-tgd"
_ph = PasswordHasher()


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(hashed: str | None, password: str) -> bool:
    if not hashed:
        return False
    try:
        return _ph.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class RateLimiter:
    """Fixed-window attempt limiter with a short block, bounded in memory."""

    def __init__(self, attempts: int = 5, window: int = 300, block: int = 30, capacity: int = 1024):
        self.attempts, self.window, self.block, self.capacity = attempts, window, block, capacity
        self._state: OrderedDict[str, list] = OrderedDict()  # key -> [window_start, count, blocked_until]

    def check(self, key: str) -> int:
        """Return seconds to wait (0 if allowed)."""
        st = self._state.get(key)
        now = time.time()
        if st and st[2] > now:
            return int(st[2] - now) + 1
        return 0

    def fail(self, key: str) -> None:
        now = time.time()
        st = self._state.pop(key, None) or [now, 0, 0]
        if now - st[0] > self.window:
            st = [now, 0, 0]
        st[1] += 1
        if st[1] >= self.attempts:
            st = [now, 0, now + self.block]
        self._state[key] = st
        while len(self._state) > self.capacity:
            self._state.popitem(last=False)

    def reset(self, key: str) -> None:
        self._state.pop(key, None)


class Auth:
    def __init__(self, settings: Settings, db: Database):
        self.s = settings
        self.db = db
        self.secret = ""
        self.limiter = RateLimiter(attempts=8, window=600, block=60)

    async def load(self) -> None:
        secret = self.s.session_secret or await self.db.get("auth.session_secret")
        if not secret:
            secret = secrets.token_urlsafe(48)
            await self.db.set("auth.session_secret", secret)
        self.secret = secret

    @property
    def serializer(self) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(self.secret, salt="tgdrive-session")

    async def is_configured(self) -> bool:
        return bool(self.s.admin_password or await self.db.get("auth.admin_hash"))

    async def set_password(self, password: str) -> None:
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters")
        await self.db.set("auth.admin_hash", hash_password(password))
        await self.db.set("auth.epoch", secrets.token_hex(8))  # invalidates existing sessions

    async def check_password(self, password: str) -> bool:
        if self.s.admin_password:
            return hmac.compare_digest(self.s.admin_password.encode(), password.encode())
        return verify_password(await self.db.get("auth.admin_hash"), password)

    async def issue(self) -> str:
        return self.serializer.dumps({"e": await self.db.get("auth.epoch", "0"), "n": secrets.token_hex(8)})

    async def valid_session(self, token: str | None) -> bool:
        if not token:
            return False
        try:
            data = self.serializer.loads(token, max_age=self.s.session_ttl_hours * 3600)
        except (BadSignature, SignatureExpired):
            return False
        return data.get("e") == await self.db.get("auth.epoch", "0")

    async def require_ui(self, request: Request) -> None:
        if not await self.valid_session(request.cookies.get(SESSION_COOKIE)):
            raise HTTPException(401, "Sign in required")
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "Missing CSRF header")

    # ------------------------------------------------------------------ API keys
    async def create_api_key(self, name: str, scope: str = "full") -> dict:
        if scope not in ("full", "read"):
            raise ValueError("scope must be full or read")
        key = "tgd_" + secrets.token_hex(32)
        cur = await self.db.execute("INSERT INTO api_keys(name, prefix, key_hash, scope, created_at) VALUES(?,?,?,?,?)",
                                    (name.strip()[:80] or "API key", key[:12], sha256_hex(key), scope, int(time.time())))
        return {"id": cur.lastrowid, "name": name, "key": key, "prefix": key[:12], "scope": scope}

    async def check_api_key(self, key: str | None) -> dict | None:
        if not key:
            return None
        row = await self.db.fetchone("SELECT * FROM api_keys WHERE key_hash=?", (sha256_hex(key),))
        if row:
            await self.db.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (int(time.time()), row["id"]))
        return row

    async def list_api_keys(self) -> list[dict]:
        return await self.db.fetchall("SELECT id, name, prefix, scope, created_at, last_used_at FROM api_keys ORDER BY id")

    async def delete_api_key(self, key_id: int) -> None:
        await self.db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))

    # ------------------------------------------------------------------ WebDAV credentials
    async def webdav_settings(self) -> dict:
        return await self.db.get("webdav", {"enabled": False, "write_enabled": False, "username": "tgdrive",
                                            "token_hash": None})

    async def regenerate_webdav_token(self) -> str:
        cfg = await self.webdav_settings()
        token = secrets.token_hex(24)
        cfg["token_hash"] = sha256_hex(token)
        await self.db.set("webdav", cfg)
        return token

    async def check_webdav(self, username: str, password: str) -> bool:
        cfg = await self.webdav_settings()
        return bool(cfg.get("enabled") and cfg.get("token_hash") and username == cfg.get("username", "tgdrive")
                    and hmac.compare_digest(cfg["token_hash"], sha256_hex(password)))


def client_ip(request: Request, trust_proxy: bool) -> str:
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

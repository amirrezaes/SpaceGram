"""Public share links (optionally password-protected, expiring, download-limited)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from .db import Database
from .files import EncryptedUnavailable, FileService
from .security import RateLimiter, hash_password, verify_password


class ShareService:
    def __init__(self, db: Database, files: FileService, secret_getter):
        self.db = db
        self.files = files
        self._secret = secret_getter
        self.limiter = RateLimiter(attempts=5, window=300, block=30)

    async def create(self, folder_id: int, message_id: int, *, password: str | None = None,
                     expires_hours: float | None = None, max_downloads: int | None = None) -> dict:
        row = await self.files.get(folder_id, message_id)
        if row["encrypted"]:
            raise EncryptedUnavailable("[ENCRYPTED_SHARE_UNAVAILABLE] Encrypted files cannot be shared")
        pw_hash = None
        if password:
            if not 4 <= len(password) <= 128:
                raise ValueError("Share password must be 4-128 characters")
            pw_hash = hash_password(password)
        now = int(time.time())
        token = secrets.token_hex(16)
        expires = now + int(expires_hours * 3600) if expires_hours else None
        await self.db.execute(
            """INSERT INTO shares(id, folder_id, message_id, file_name, file_size, password_hash, expires_at,
               max_downloads, created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (token, folder_id, message_id, row["name"], row["size"], pw_hash, expires, max_downloads or None, now))
        return await self.get(token)

    async def get(self, token: str) -> dict | None:
        row = await self.db.fetchone("SELECT * FROM shares WHERE id=?", (token,))
        if not row:
            return None
        row["has_password"] = bool(row.pop("password_hash"))
        return row

    async def list(self) -> list[dict]:
        rows = await self.db.fetchall("SELECT * FROM shares WHERE revoked=0 ORDER BY created_at DESC")
        for r in rows:
            r["has_password"] = bool(r.pop("password_hash"))
            r["expired"] = bool(r["expires_at"] and r["expires_at"] < time.time())
        return rows

    async def revoke(self, token: str) -> None:
        await self.db.execute("UPDATE shares SET revoked=1 WHERE id=?", (token,))

    async def resolve(self, token: str) -> tuple[dict | None, int]:
        """Return (share, http_status) for a public request."""
        if not token or len(token) != 32:
            return None, 404
        row = await self.db.fetchone("SELECT * FROM shares WHERE id=?", (token,))
        if not row or row["revoked"]:
            return None, 404
        if row["expires_at"] and row["expires_at"] < time.time():
            return row, 410
        if row["max_downloads"] and row["downloads"] >= row["max_downloads"]:
            return row, 410
        return row, 200

    def cookie_name(self, token: str) -> str:
        return f"share_{token[:12]}"

    def cookie_value(self, row: dict) -> str:
        return hmac.new(self._secret().encode(), (row["id"] + (row["password_hash"] or "")).encode(),
                        hashlib.sha256).hexdigest()

    def cookie_ok(self, row: dict, value: str | None) -> bool:
        return not row["password_hash"] or bool(value and hmac.compare_digest(value, self.cookie_value(row)))

    def verify(self, row: dict, password: str) -> bool:
        if len(password) > 128:
            return False
        return verify_password(row["password_hash"], password)

    async def count_download(self, token: str) -> None:
        await self.db.execute("UPDATE shares SET downloads=downloads+1 WHERE id=?", (token,))

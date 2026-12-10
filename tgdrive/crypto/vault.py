"""Persistent vault (TDVLT2) and recovery bundles (TDREC2).

Byte-compatible with Telegram Drive desktop: a vault exported from the desktop
app as a recovery bundle can be imported here and opens the same envelopes.
"""

from __future__ import annotations

import asyncio
import os
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from .tdenc2 import (
    ARGON2_ITERATIONS,
    ARGON2_MEMORY_KIB,
    ARGON2_PARALLELISM,
    EnvelopeError,
    WrongKey,
    argon2id,
    xchacha_decrypt,
    xchacha_encrypt,
)

VAULT_MAGIC = b"TDVLT2"
RECOVERY_MAGIC = b"TDREC2"
PAYLOAD_MAGIC = b"TDVPL2"
VAULT_AAD = b"telegram-drive:persistent-vault:v2"
RECOVERY_AAD = b"telegram-drive:recovery-bundle:v2"
HEADER = struct.Struct("<6sHIII16s24sI")  # 64 bytes
MAX_PROFILES = 64
MAX_RECOVERY_PAYLOAD = 1 << 20


@dataclass
class VaultPayload:
    created_at: int
    master_key: bytes
    profiles: dict[str, bytes] = field(default_factory=dict)

    def encode(self) -> bytes:
        if len(self.profiles) > MAX_PROFILES:
            raise EnvelopeError("Too many profiles")
        out = bytearray(PAYLOAD_MAGIC + struct.pack("<q", self.created_at) + self.master_key)
        out += struct.pack("<H", len(self.profiles))
        for pid in sorted(self.profiles):
            raw = pid.encode()
            out += struct.pack("<H", len(raw)) + raw + self.profiles[pid]
        return bytes(out)

    @classmethod
    def decode(cls, data: bytes) -> "VaultPayload":
        if data[:6] != PAYLOAD_MAGIC or len(data) < 48:
            raise EnvelopeError("Invalid vault payload")
        created_at = struct.unpack_from("<q", data, 6)[0]
        master = data[14:46]
        (count,) = struct.unpack_from("<H", data, 46)
        if count > MAX_PROFILES:
            raise EnvelopeError("Too many profiles")
        pos, profiles = 48, {}
        for _ in range(count):
            (n,) = struct.unpack_from("<H", data, pos)
            pos += 2
            if not 1 <= n <= 128:
                raise EnvelopeError("Invalid profile id")
            pid = data[pos:pos + n].decode()
            pos += n
            key = data[pos:pos + 32]
            pos += 32
            if len(key) != 32 or pid in profiles:
                raise EnvelopeError("Invalid profile entry")
            profiles[pid] = key
        if pos != len(data):
            raise EnvelopeError("Trailing bytes in vault payload")
        return cls(created_at, master, profiles)


def seal(magic: bytes, aad_domain: bytes, passphrase: bytes, payload: bytes,
         *, salt: bytes | None = None, nonce: bytes | None = None,
         params: tuple[int, int, int] = (ARGON2_MEMORY_KIB, ARGON2_ITERATIONS, ARGON2_PARALLELISM)) -> bytes:
    salt = salt or os.urandom(16)
    nonce = nonce or os.urandom(24)
    key = argon2id(passphrase, salt, *params)
    header = HEADER.pack(magic, 2, *params, salt, nonce, len(payload) + 16)
    return header + xchacha_encrypt(key, nonce, payload, aad_domain + header)


def unseal(magic: bytes, aad_domain: bytes, passphrase: bytes, blob: bytes, max_len: int = MAX_RECOVERY_PAYLOAD) -> bytes:
    if len(blob) < HEADER.size:
        raise EnvelopeError("Truncated container")
    m, version, mem, it, par, salt, nonce, ct_len = HEADER.unpack_from(blob, 0)
    if m != magic or version != 2:
        raise EnvelopeError("Unsupported container")
    if ct_len != len(blob) - HEADER.size or ct_len > max_len + 16:
        raise EnvelopeError("Container length mismatch")
    key = argon2id(passphrase, salt, mem, it, par)
    return xchacha_decrypt(key, nonce, blob[HEADER.size:], aad_domain + blob[:HEADER.size])


class Vault:
    """Server-side vault: one file on the data volume, unlocked in memory."""

    def __init__(self, path: Path):
        self.path = path
        self._payload: VaultPayload | None = None
        self._passphrase: bytes | None = None
        self._lock = asyncio.Lock()
        self.last_activity = time.monotonic()

    # ------------------------------------------------------------------ state
    @property
    def exists(self) -> bool:
        return self.path.is_file()

    @property
    def unlocked(self) -> bool:
        return self._payload is not None

    @property
    def master_key(self) -> bytes:
        if self._payload is None:
            raise WrongKey("Vault is locked")
        self.last_activity = time.monotonic()
        return self._payload.master_key

    def status(self) -> dict:
        return {
            "exists": self.exists,
            "unlocked": self.unlocked,
            "created_at": self._payload.created_at if self._payload else None,
        }

    # ------------------------------------------------------------------ persistence
    def _write(self, payload: VaultPayload, passphrase: bytes) -> None:
        blob = seal(VAULT_MAGIC, VAULT_AAD, passphrase, payload.encode())
        tmp = self.path.with_suffix(".part")
        tmp.write_bytes(blob)
        os.chmod(tmp, 0o600)
        if self.path.exists():
            os.replace(self.path, self.path.with_suffix(".bak"))
        os.replace(tmp, self.path)

    async def create(self, passphrase: str) -> None:
        async with self._lock:
            if self.exists:
                raise EnvelopeError("A vault already exists")
            if len(passphrase) < 8:
                raise EnvelopeError("Vault passphrase is too short (minimum 8 characters)")
            payload = VaultPayload(int(time.time()), os.urandom(32))
            await asyncio.to_thread(self._write, payload, passphrase.encode())
            self._payload, self._passphrase = payload, passphrase.encode()

    async def unlock(self, passphrase: str) -> None:
        async with self._lock:
            blob = self.path.read_bytes()
            raw = await asyncio.to_thread(unseal, VAULT_MAGIC, VAULT_AAD, passphrase.encode(), blob)
            self._payload = VaultPayload.decode(raw)
            self._passphrase = passphrase.encode()
            self.last_activity = time.monotonic()

    def lock(self) -> None:
        self._payload = None
        self._passphrase = None

    async def change_passphrase(self, current: str, new: str) -> None:
        if len(new) < 8:
            raise EnvelopeError("Vault passphrase is too short (minimum 8 characters)")
        await self.unlock(current)
        async with self._lock:
            await asyncio.to_thread(self._write, self._payload, new.encode())
            self._passphrase = new.encode()

    async def export_recovery(self, recovery_passphrase: str) -> bytes:
        if self._payload is None:
            raise WrongKey("Vault is locked")
        if len(recovery_passphrase) < 8:
            raise EnvelopeError("Recovery passphrase is too short")
        return await asyncio.to_thread(seal, RECOVERY_MAGIC, RECOVERY_AAD, recovery_passphrase.encode(),
                                       self._payload.encode())

    async def import_recovery(self, blob: bytes, recovery_passphrase: str, new_vault_passphrase: str) -> None:
        """Replace (or create) the vault from a recovery bundle. Old vault is archived."""
        if len(new_vault_passphrase) < 8:
            raise EnvelopeError("Vault passphrase is too short")
        raw = await asyncio.to_thread(unseal, RECOVERY_MAGIC, RECOVERY_AAD, recovery_passphrase.encode(), blob)
        payload = VaultPayload.decode(raw)
        async with self._lock:
            if self.exists:
                os.replace(self.path, self.path.with_suffix(f".replaced-{int(time.time())}"))
            await asyncio.to_thread(self._write, payload, new_vault_passphrase.encode())
            self._payload, self._passphrase = payload, new_vault_passphrase.encode()

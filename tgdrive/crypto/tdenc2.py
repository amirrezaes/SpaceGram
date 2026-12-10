"""TDENC2 envelope format (byte-compatible with Telegram Drive desktop 3.9.8+).

Layout (all integers little-endian):

    header  = core prefix (66) | HMAC (32) | key slots (104 * n) | encrypted metadata
    records = content records (chunk plaintext + 16-byte tag) ...
    final   = 52-byte plaintext + 16-byte tag

Cipher suite 1 is XChaCha20-Poly1305 (libsodium via PyNaCl). See
``Docs/TDENC2_FORMAT.md`` in the original repository for the frozen spec.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import struct
from dataclasses import dataclass, field
from typing import AsyncIterator, Iterator

from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF, HKDFExpand
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_decrypt,
    crypto_aead_xchacha20poly1305_ietf_encrypt,
)
from nacl.exceptions import CryptoError as _NaclCryptoError

MAGIC = b"TDENC2"
TDENC1_MAGIC = b"TDENC1"
FORMAT_VERSION = 2
CIPHER_SUITE = 1
TAG = 16
CORE_PREFIX_SIZE = 66
CORE_HEADER_SIZE = 98
KEY_SLOT_SIZE = 104
DEFAULT_CHUNK_SIZE = 1_048_576
MIN_CHUNK_SIZE = 65_536
MAX_CHUNK_SIZE = 16_777_216
MAX_KEY_SLOTS = 8
MAX_HEADER_LENGTH = 65_536
FINAL_PLAINTEXT_SIZE = 52
FINAL_CIPHERTEXT_SIZE = FINAL_PLAINTEXT_SIZE + TAG
U64_MAX = (1 << 64) - 1
FINAL_NONCE_INDEX = U64_MAX - 1
METADATA_NONCE_INDEX = U64_MAX
TELEGRAM_MAX_FILE_SIZE = 2_000_000_000

ARGON2_MEMORY_KIB = 65_536
ARGON2_ITERATIONS = 3
ARGON2_PARALLELISM = 1
ARGON2_LIMITS = ((65_536, 262_144), (3, 100), (1, 8))

SLOT_VAULT, SLOT_PASSPHRASE, SLOT_RECOVERY = 1, 2, 3
KDF_ARGON2ID, KDF_HKDF = 1, 2

D_FILE_WRAP = b"telegram-drive:file-wrap:v2"
D_HEADER_AUTH = b"telegram-drive:header-auth:v2"
D_METADATA_ENC = b"telegram-drive:metadata-enc:v2"
D_CONTENT_ENC = b"telegram-drive:content-enc:v2"
D_SLOT_AAD = b"telegram-drive:tdenc2:key-slot"
D_HEADER_MAC = b"telegram-drive:tdenc2:header-mac"
D_METADATA_AAD = b"telegram-drive:tdenc2:metadata"
D_CHUNK_AAD = b"telegram-drive:tdenc2:chunk"
D_FINAL_AAD = b"telegram-drive:tdenc2:final"

ENCRYPTED_CAPTION = "TDENC2"


class EnvelopeError(Exception):
    """Raised for malformed, unsupported or unauthenticated envelopes."""


class WrongKey(EnvelopeError):
    """No supplied credential unwraps any key slot."""


# --------------------------------------------------------------------------- primitives


def xchacha_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    return crypto_aead_xchacha20poly1305_ietf_encrypt(plaintext, aad, nonce, key)


def xchacha_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    try:
        return crypto_aead_xchacha20poly1305_ietf_decrypt(ciphertext, aad, nonce, key)
    except _NaclCryptoError as exc:  # pragma: no cover - exercised via callers
        raise WrongKey("authentication failed") from exc


def validate_argon2(memory_kib: int, iterations: int, parallelism: int) -> None:
    (mlo, mhi), (ilo, ihi), (plo, phi) = ARGON2_LIMITS
    if not (mlo <= memory_kib <= mhi and ilo <= iterations <= ihi and plo <= parallelism <= phi):
        raise EnvelopeError("Argon2 parameters outside accepted policy")


def argon2id(secret: bytes, salt: bytes, memory_kib: int, iterations: int, parallelism: int) -> bytes:
    validate_argon2(memory_kib, iterations, parallelism)
    return hash_secret_raw(
        secret=secret,
        salt=salt,
        time_cost=iterations,
        memory_cost=memory_kib,
        parallelism=parallelism,
        hash_len=32,
        type=Type.ID,
        version=0x13,
    )


def hkdf_expand_noslat(ikm: bytes, info: bytes) -> bytes:
    """HKDF-SHA256 with no salt (RFC 5869: zero-filled salt)."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(ikm)


def file_wrapping_key(master_key: bytes, file_uuid: bytes, salt: bytes, kind: int, slot_id: int) -> bytes:
    info = D_FILE_WRAP + file_uuid + bytes([kind, slot_id])
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(master_key)


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + struct.pack("<Q", index)


# --------------------------------------------------------------------------- key slots


@dataclass
class KeySlot:
    kind: int
    slot_id: int
    kdf: int
    memory_kib: int
    iterations: int
    parallelism: int
    salt: bytes
    wrap_nonce: bytes
    wrapped_dek: bytes

    STRUCT = struct.Struct("<BBHIII16s24s48s")

    def encode(self) -> bytes:
        return self.STRUCT.pack(
            self.kind, self.slot_id, self.kdf, self.memory_kib, self.iterations,
            self.parallelism, self.salt, self.wrap_nonce, self.wrapped_dek,
        )

    @classmethod
    def decode(cls, data: bytes) -> "KeySlot":
        slot = cls(*cls.STRUCT.unpack(data))
        pairs = {SLOT_VAULT: KDF_HKDF, SLOT_PASSPHRASE: KDF_ARGON2ID, SLOT_RECOVERY: KDF_HKDF}
        if pairs.get(slot.kind) != slot.kdf:
            raise EnvelopeError("Invalid key-slot kind/KDF pairing")
        if slot.kdf == KDF_HKDF and (slot.memory_kib or slot.iterations or slot.parallelism):
            raise EnvelopeError("HKDF slot carries Argon2 parameters")
        if slot.kdf == KDF_ARGON2ID:
            validate_argon2(slot.memory_kib, slot.iterations, slot.parallelism)
        return slot

    def aad(self, file_uuid: bytes) -> bytes:
        return (
            D_SLOT_AAD
            + struct.pack("<H", FORMAT_VERSION)
            + file_uuid
            + bytes([self.kind, self.slot_id])
            + struct.pack("<HIII", self.kdf, self.memory_kib, self.iterations, self.parallelism)
            + self.salt
        )

    def unwrap(self, file_uuid: bytes, wrapping_key: bytes) -> bytes:
        dek = xchacha_decrypt(wrapping_key, self.wrap_nonce, self.wrapped_dek, self.aad(file_uuid))
        if len(dek) != 32:
            raise WrongKey("unexpected DEK length")
        return dek


def make_vault_slot(vault_key: bytes, file_uuid: bytes, dek: bytes, slot_id: int = 0,
                    salt: bytes | None = None, wrap_nonce: bytes | None = None) -> KeySlot:
    salt = salt or os.urandom(16)
    slot = KeySlot(SLOT_VAULT, slot_id, KDF_HKDF, 0, 0, 0, salt, wrap_nonce or os.urandom(24), b"")
    key = file_wrapping_key(vault_key, file_uuid, salt, SLOT_VAULT, slot_id)
    slot.wrapped_dek = xchacha_encrypt(key, slot.wrap_nonce, dek, slot.aad(file_uuid))
    return slot


def make_passphrase_slot(passphrase: bytes, file_uuid: bytes, dek: bytes, slot_id: int = 0) -> KeySlot:
    salt = os.urandom(16)
    slot = KeySlot(SLOT_PASSPHRASE, slot_id, KDF_ARGON2ID, ARGON2_MEMORY_KIB, ARGON2_ITERATIONS,
                   ARGON2_PARALLELISM, salt, os.urandom(24), b"")
    key = argon2id(passphrase, salt, ARGON2_MEMORY_KIB, ARGON2_ITERATIONS, ARGON2_PARALLELISM)
    slot.wrapped_dek = xchacha_encrypt(key, slot.wrap_nonce, dek, slot.aad(file_uuid))
    return slot


# --------------------------------------------------------------------------- header


@dataclass
class ProtectedMetadata:
    original_name: str
    mime_type: str
    sync_path: str | None = None

    def encode(self) -> bytes:
        # serde field order, compact separators; sync_path omitted when absent.
        obj: dict = {"schema_version": 1, "original_name": self.original_name, "mime_type": self.mime_type}
        if self.sync_path is not None:
            obj["sync_path"] = self.sync_path
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()

    @classmethod
    def decode(cls, raw: bytes) -> "ProtectedMetadata":
        obj = json.loads(raw)
        if obj.get("schema_version") != 1:
            raise EnvelopeError("Unsupported metadata schema")
        return cls(obj["original_name"], obj.get("mime_type") or "application/octet-stream", obj.get("sync_path"))


@dataclass
class Header:
    file_uuid: bytes
    header_length: int
    chunk_size: int
    plaintext_length: int
    nonce_prefix: bytes
    authenticator: bytes
    slots: list[KeySlot]
    encrypted_metadata: bytes
    raw: bytes = field(repr=False)

    PREFIX = struct.Struct("<6sH16sHIIIIQ16s")

    @property
    def chunk_count(self) -> int:
        return -(-self.plaintext_length // self.chunk_size) if self.plaintext_length else 0

    @property
    def ciphertext_length(self) -> int:
        return self.header_length + self.plaintext_length + TAG * self.chunk_count + FINAL_CIPHERTEXT_SIZE

    @classmethod
    def peek_length(cls, data: bytes) -> int:
        """Return the full header length from the first 98 bytes."""
        if len(data) < CORE_HEADER_SIZE:
            raise EnvelopeError("Truncated header")
        if data[:6] == TDENC1_MAGIC:
            raise EnvelopeError("TDENC1 envelopes are not supported")
        if data[:6] != MAGIC:
            raise EnvelopeError("Not a TDENC2 envelope")
        length = struct.unpack_from("<I", data, 26)[0]
        if not CORE_HEADER_SIZE <= length <= MAX_HEADER_LENGTH:
            raise EnvelopeError("Header length outside policy")
        return length

    @classmethod
    def parse(cls, data: bytes) -> "Header":
        length = cls.peek_length(data)
        if len(data) < length:
            raise EnvelopeError("Truncated header")
        (magic, version, uuid_, suite, header_len, chunk, slots_len, meta_len, total,
         prefix) = cls.PREFIX.unpack_from(data, 0)
        if version != FORMAT_VERSION:
            raise EnvelopeError(f"Unsupported format version {version}")
        if suite != CIPHER_SUITE:
            raise EnvelopeError("Unsupported cipher suite")
        if not MIN_CHUNK_SIZE <= chunk <= MAX_CHUNK_SIZE:
            raise EnvelopeError("Chunk size outside policy")
        if slots_len % KEY_SLOT_SIZE or not 1 <= slots_len // KEY_SLOT_SIZE <= MAX_KEY_SLOTS:
            raise EnvelopeError("Invalid key-slot table")
        if CORE_HEADER_SIZE + slots_len + meta_len != header_len:
            raise EnvelopeError("Header lengths are inconsistent")
        if meta_len and meta_len < TAG:
            raise EnvelopeError("Metadata too short")
        auth = data[CORE_PREFIX_SIZE:CORE_HEADER_SIZE]
        slots = []
        ids = set()
        for i in range(slots_len // KEY_SLOT_SIZE):
            off = CORE_HEADER_SIZE + i * KEY_SLOT_SIZE
            slot = KeySlot.decode(data[off:off + KEY_SLOT_SIZE])
            if slot.slot_id in ids:
                raise EnvelopeError("Duplicate key-slot ID")
            ids.add(slot.slot_id)
            slots.append(slot)
        meta_off = CORE_HEADER_SIZE + slots_len
        return cls(uuid_, header_len, chunk, total, prefix, auth, slots,
                   data[meta_off:meta_off + meta_len], bytes(data[:header_len]))

    def unwrap_dek(self, vault_key: bytes | None = None, passphrase: bytes | None = None) -> tuple[bytes, int]:
        """Return (dek, slot_kind) using the first credential that opens a slot."""
        for slot in self.slots:
            try:
                if slot.kind == SLOT_VAULT and vault_key is not None:
                    key = file_wrapping_key(vault_key, self.file_uuid, slot.salt, slot.kind, slot.slot_id)
                elif slot.kind == SLOT_PASSPHRASE and passphrase is not None:
                    key = argon2id(passphrase, slot.salt, slot.memory_kib, slot.iterations, slot.parallelism)
                else:
                    continue
                return slot.unwrap(self.file_uuid, key), slot.kind
            except WrongKey:
                continue
        raise WrongKey("No credential opened this envelope")

    def kinds(self) -> set[int]:
        return {s.kind for s in self.slots}


@dataclass
class _Keys:
    header: bytes
    metadata: bytes
    content: bytes

    @classmethod
    def from_dek(cls, dek: bytes) -> "_Keys":
        return cls(hkdf_expand_noslat(dek, D_HEADER_AUTH), hkdf_expand_noslat(dek, D_METADATA_ENC),
                   hkdf_expand_noslat(dek, D_CONTENT_ENC))


def _verify_header(header: Header, dek: bytes) -> _Keys:
    keys = _Keys.from_dek(dek)
    slots_raw = header.raw[CORE_HEADER_SIZE:CORE_HEADER_SIZE + KEY_SLOT_SIZE * len(header.slots)]
    prefix = header.raw[:CORE_PREFIX_SIZE]
    mac = hmac.new(keys.header, D_HEADER_MAC + prefix + slots_raw + header.encrypted_metadata, hashlib.sha256)
    if not hmac.compare_digest(mac.digest(), header.authenticator):
        raise WrongKey("Header authenticator mismatch")
    return keys


def _chunk_aad(h: Header, index: int, offset: int, length: int) -> bytes:
    return (D_CHUNK_AAD + struct.pack("<H", FORMAT_VERSION) + h.file_uuid + h.authenticator
            + struct.pack("<QQIQ", index, offset, length, h.plaintext_length))


def _final_aad(h: Header) -> bytes:
    return (D_FINAL_AAD + struct.pack("<H", FORMAT_VERSION) + h.file_uuid + h.authenticator
            + struct.pack("<IQ", h.chunk_count, h.plaintext_length))


# --------------------------------------------------------------------------- encryption


class Encryptor:
    """Produces a TDENC2 envelope from plaintext supplied in order."""

    def __init__(self, plaintext_length: int, *, vault_key: bytes | None = None,
                 passphrase: bytes | None = None, metadata: ProtectedMetadata | None = None,
                 chunk_size: int = DEFAULT_CHUNK_SIZE, _dek: bytes | None = None,
                 _uuid: bytes | None = None, _nonce_prefix: bytes | None = None,
                 _slots: list[KeySlot] | None = None):
        if vault_key is None and passphrase is None and _slots is None:
            raise EnvelopeError("Encryption needs a vault key or a passphrase")
        self.dek = _dek or os.urandom(32)
        self.file_uuid = _uuid or os.urandom(16)
        self.nonce_prefix = _nonce_prefix or os.urandom(16)
        self.chunk_size = chunk_size
        self.plaintext_length = plaintext_length
        slots = list(_slots or [])
        if not slots:
            if vault_key is not None:
                slots.append(make_vault_slot(vault_key, self.file_uuid, self.dek, 0))
            if passphrase is not None:
                slots.append(make_passphrase_slot(passphrase, self.file_uuid, self.dek, 1 if slots else 0))
        keys = _Keys.from_dek(self.dek)
        slots_raw = b"".join(s.encode() for s in slots)
        meta_plain = metadata.encode() if metadata else b""
        meta_len = len(meta_plain) + TAG if metadata else 0
        header_len = CORE_HEADER_SIZE + len(slots_raw) + meta_len
        if header_len > MAX_HEADER_LENGTH:
            raise EnvelopeError("Header too large")
        prefix = Header.PREFIX.pack(MAGIC, FORMAT_VERSION, self.file_uuid, CIPHER_SUITE, header_len,
                                    chunk_size, len(slots_raw), meta_len, plaintext_length, self.nonce_prefix)
        enc_meta = b""
        if metadata:
            enc_meta = xchacha_encrypt(keys.metadata, _nonce(self.nonce_prefix, METADATA_NONCE_INDEX),
                                       meta_plain, D_METADATA_AAD + prefix + slots_raw)
        auth = hmac.new(keys.header, D_HEADER_MAC + prefix + slots_raw + enc_meta, hashlib.sha256).digest()
        raw = prefix + auth + slots_raw + enc_meta
        self.header = Header.parse(raw)
        self._content_key = keys.content
        self._index = 0
        self._offset = 0
        self._hash = hashlib.sha256()
        self._buffer = bytearray()
        self._finished = False

    @property
    def ciphertext_length(self) -> int:
        return self.header.ciphertext_length

    def header_bytes(self) -> bytes:
        return self.header.raw

    def _seal(self, chunk: bytes) -> bytes:
        aad = _chunk_aad(self.header, self._index, self._offset, len(chunk))
        out = xchacha_encrypt(self._content_key, _nonce(self.nonce_prefix, self._index), bytes(chunk), aad)
        self._hash.update(chunk)
        self._index += 1
        self._offset += len(chunk)
        return out

    def update(self, data: bytes) -> bytes:
        """Feed plaintext; returns any completed ciphertext records."""
        if self._finished:
            raise EnvelopeError("Encryptor already finished")
        self._buffer += data
        if self._offset + len(self._buffer) > self.plaintext_length:
            raise EnvelopeError("Plaintext longer than declared")
        out = bytearray()
        while len(self._buffer) >= self.chunk_size:
            out += self._seal(self._buffer[:self.chunk_size])
            del self._buffer[:self.chunk_size]
        return bytes(out)

    def finalize(self) -> bytes:
        out = bytearray()
        if self._buffer:
            out += self._seal(self._buffer)
            self._buffer.clear()
        if self._offset != self.plaintext_length:
            raise EnvelopeError("Plaintext shorter than declared")
        final_plain = struct.pack("<IQ", self.header.chunk_count, self.plaintext_length) + self._hash.digest() + bytes(8)
        out += xchacha_encrypt(self._content_key, _nonce(self.nonce_prefix, FINAL_NONCE_INDEX), final_plain,
                               _final_aad(self.header))
        self._finished = True
        return bytes(out)


def encrypt_stream(source: Iterator[bytes], enc: Encryptor) -> Iterator[bytes]:
    yield enc.header_bytes()
    for block in source:
        out = enc.update(block)
        if out:
            yield out
    yield enc.finalize()


# --------------------------------------------------------------------------- decryption


class Decryptor:
    """Incremental verifier/decoder for a TDENC2 ciphertext stream.

    Feed ciphertext with :meth:`update` (header first). Plaintext is returned for
    each authenticated record; :meth:`finalize` verifies the final record and
    the whole-file SHA-256 and must be called before trusting completeness.
    """

    def __init__(self, *, vault_key: bytes | None = None, passphrase: bytes | None = None):
        self._vault_key = vault_key
        self._passphrase = passphrase
        self._buf = bytearray()
        self.header: Header | None = None
        self.metadata: ProtectedMetadata | None = None
        self.opened_with: int | None = None
        self._keys: _Keys | None = None
        self._index = 0
        self._offset = 0
        self._hash = hashlib.sha256()
        self._done = False

    def _open_header(self) -> bool:
        if len(self._buf) < CORE_HEADER_SIZE:
            return False
        length = Header.peek_length(bytes(self._buf[:CORE_HEADER_SIZE]))
        if len(self._buf) < length:
            return False
        header = Header.parse(bytes(self._buf[:length]))
        dek, kind = header.unwrap_dek(self._vault_key, self._passphrase)
        keys = _verify_header(header, dek)
        if header.encrypted_metadata:
            slots_raw = header.raw[CORE_HEADER_SIZE:CORE_HEADER_SIZE + KEY_SLOT_SIZE * len(header.slots)]
            meta = xchacha_decrypt(keys.metadata, _nonce(header.nonce_prefix, METADATA_NONCE_INDEX),
                                   header.encrypted_metadata,
                                   D_METADATA_AAD + header.raw[:CORE_PREFIX_SIZE] + slots_raw)
            self.metadata = ProtectedMetadata.decode(meta)
        self.header, self._keys, self.opened_with = header, keys, kind
        del self._buf[:length]
        return True

    def update(self, data: bytes) -> bytes:
        if self._done:
            if data:
                raise EnvelopeError("Trailing bytes after final record")
            return b""
        self._buf += data
        if self.header is None and not self._open_header():
            return b""
        h = self.header
        out = bytearray()
        while self._index < h.chunk_count:
            plain_len = min(h.chunk_size, h.plaintext_length - self._offset)
            need = plain_len + TAG
            if len(self._buf) < need:
                break
            record = bytes(self._buf[:need])
            del self._buf[:need]
            plain = xchacha_decrypt(self._keys.content, _nonce(h.nonce_prefix, self._index), record,
                                    _chunk_aad(h, self._index, self._offset, plain_len))
            self._hash.update(plain)
            self._index += 1
            self._offset += plain_len
            out += plain
        return bytes(out)

    def finalize(self) -> None:
        h = self.header
        if h is None or self._index != h.chunk_count:
            raise EnvelopeError("Envelope truncated")
        if len(self._buf) != FINAL_CIPHERTEXT_SIZE:
            raise EnvelopeError("Envelope truncated or has trailing bytes")
        final = xchacha_decrypt(self._keys.content, _nonce(h.nonce_prefix, FINAL_NONCE_INDEX),
                                bytes(self._buf), _final_aad(h))
        count, total = struct.unpack_from("<IQ", final, 0)
        digest, reserved = final[12:44], final[44:52]
        if count != h.chunk_count or total != h.plaintext_length or reserved != bytes(8):
            raise EnvelopeError("Final record mismatch")
        if not hmac.compare_digest(digest, self._hash.digest()):
            raise EnvelopeError("Plaintext digest mismatch")
        self._buf.clear()
        self._done = True


def open_header(header_bytes: bytes, *, vault_key: bytes | None = None,
                passphrase: bytes | None = None) -> tuple[Header, bytes, ProtectedMetadata | None]:
    """Authenticate a header; returns (header, content_key, metadata)."""
    d = Decryptor(vault_key=vault_key, passphrase=passphrase)
    d.update(header_bytes)
    if d.header is None:
        raise EnvelopeError("Truncated header")
    return d.header, d._keys.content, d.metadata


def decrypt_record(header: Header, content_key: bytes, index: int, record: bytes) -> bytes:
    """Decrypt one content record independently (used for random-access streaming)."""
    offset = index * header.chunk_size
    plain_len = min(header.chunk_size, header.plaintext_length - offset)
    if plain_len <= 0 or len(record) != plain_len + TAG:
        raise EnvelopeError("Record out of range")
    return xchacha_decrypt(content_key, _nonce(header.nonce_prefix, index), record,
                           _chunk_aad(header, index, offset, plain_len))


def record_span(header: Header, index: int) -> tuple[int, int]:
    """Ciphertext (offset, length) of content record ``index``."""
    start = header.header_length + index * (header.chunk_size + TAG)
    plain_len = min(header.chunk_size, header.plaintext_length - index * header.chunk_size)
    return start, plain_len + TAG


def ciphertext_length_for(plaintext_length: int, header_length: int, chunk_size: int = DEFAULT_CHUNK_SIZE) -> int:
    chunks = -(-plaintext_length // chunk_size) if plaintext_length else 0
    return header_length + plaintext_length + TAG * chunks + FINAL_CIPHERTEXT_SIZE


async def decrypt_async(source: AsyncIterator[bytes], dec: Decryptor) -> AsyncIterator[bytes]:
    async for block in source:
        out = dec.update(block)
        if out:
            yield out
    dec.finalize()

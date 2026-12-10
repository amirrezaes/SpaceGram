"""Byte-for-byte compatibility with the desktop app's frozen TDENC2 vectors.

Vectors live in the original repository at
``app/src-tauri/test-support/crypto-vectors``; copies are kept in tests/vectors.
"""

import hashlib
import json
from pathlib import Path

import pytest

from tgdrive.crypto import tdenc2, vault

V = Path(__file__).parent / "vectors"
M = json.loads((V / "manifest.json").read_text())
I = M["inputs"]
PLAIN = bytes(i % 251 for i in range(I["plaintextLength"]))
MASTER = bytes.fromhex(I["masterKey"])


def _build(sync_path=None) -> bytes:
    uuid = bytes.fromhex(I["uuid"])
    dek = bytes.fromhex(I["dek"])
    slot = tdenc2.make_vault_slot(MASTER, uuid, dek, 0, bytes.fromhex(I["slotSalt"]), bytes.fromhex(I["wrapNonce"]))
    meta = tdenc2.ProtectedMetadata(I["metadata"]["original_name"], I["metadata"]["mime_type"], sync_path)
    enc = tdenc2.Encryptor(len(PLAIN), metadata=meta, _dek=dek, _uuid=uuid,
                           _nonce_prefix=bytes.fromhex(I["noncePrefix"]), _slots=[slot])
    return enc.header_bytes() + enc.update(PLAIN) + enc.finalize()


@pytest.mark.parametrize("name,sync_path", [("v3.9.8-envelope.tdenc", None),
                                            ("current-envelope.tdenc", I["currentSyncPath"])])
def test_encoder_reproduces_vector(name, sync_path):
    out = _build(sync_path)
    assert hashlib.sha256(out).hexdigest() == M["files"][name]["sha256"]


@pytest.mark.parametrize("name", ["v3.9.8-envelope.tdenc", "current-envelope.tdenc"])
def test_decoder_reads_vector(name):
    data = (V / name).read_bytes()
    dec = tdenc2.Decryptor(vault_key=MASTER)
    out = bytearray()
    for i in range(0, len(data), 77_777):
        out += dec.update(data[i:i + 77_777])
    dec.finalize()
    assert bytes(out) == PLAIN
    assert dec.metadata.original_name == "fixed-answer.bin"


def test_random_access_record():
    data = (V / "current-envelope.tdenc").read_bytes()
    header, key, _ = tdenc2.open_header(data[:4096], vault_key=MASTER)
    start, length = tdenc2.record_span(header, 1)
    assert tdenc2.decrypt_record(header, key, 1, data[start:start + length]) == PLAIN[1048576:]


def test_tamper_and_wrong_key_rejected():
    data = bytearray((V / "current-envelope.tdenc").read_bytes())
    with pytest.raises(tdenc2.WrongKey):
        tdenc2.Decryptor(vault_key=bytes(32)).update(bytes(data))
    data[5000] ^= 1
    dec = tdenc2.Decryptor(vault_key=MASTER)
    with pytest.raises(tdenc2.EnvelopeError):
        dec.update(bytes(data))
        dec.finalize()
    with pytest.raises(tdenc2.EnvelopeError):
        dec2 = tdenc2.Decryptor(vault_key=MASTER)
        dec2.update(bytes((V / "current-envelope.tdenc").read_bytes()) + b"x")
        dec2.finalize()


def test_vault_and_recovery_vectors():
    raw = vault.unseal(vault.VAULT_MAGIC, vault.VAULT_AAD, I["vaultPassphrase"].encode(),
                       (V / "v3.9.8-vault.bin").read_bytes())
    p = vault.VaultPayload.decode(raw)
    assert p.master_key == MASTER and p.created_at == I["vaultCreatedAt"]
    assert p.profiles == {I["profileId"]: bytes.fromhex(I["profileKey"])}
    assert p.encode() == raw
    raw2 = vault.unseal(vault.RECOVERY_MAGIC, vault.RECOVERY_AAD, I["recoveryPassphrase"].encode(),
                        (V / "v3.9.8-recovery.bin").read_bytes())
    assert vault.VaultPayload.decode(raw2).master_key == MASTER


def test_passphrase_roundtrip_and_empty():
    for plain in (b"", b"hello world" * 1000):
        enc = tdenc2.Encryptor(len(plain), passphrase=b"correct horse", vault_key=MASTER,
                               metadata=tdenc2.ProtectedMetadata("a.txt", "text/plain"), chunk_size=65_536)
        blob = enc.header_bytes() + enc.update(plain) + enc.finalize()
        assert len(blob) == enc.ciphertext_length
        dec = tdenc2.Decryptor(passphrase=b"correct horse")
        assert dec.update(blob) == plain
        dec.finalize()
        assert dec.opened_with == tdenc2.SLOT_PASSPHRASE

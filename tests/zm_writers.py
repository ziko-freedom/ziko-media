"""TEST-ONLY writers for the 1.7.0 formats that 1.6.4 can only READ.

Deliberately a separate implementation from zikomedia/ (built from the format spec in
docs/DESIGN-1.7.0.md), so the tests check the reader against the spec, not against itself.
Production code in 1.6.4 has no writer for any of these formats (test_project checks that).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sqlite3
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def make_keystore(keys_dir: Path, kek: bytes | None = None, *, mode: int = 0o640) -> bytes:
    keys_dir.mkdir(parents=True, exist_ok=True)
    kek = kek or os.urandom(32)
    (keys_dir / "kek").write_bytes(kek)
    os.chmod(keys_dir / "kek", mode)
    db = sqlite3.connect(keys_dir / "keystore.sqlite3")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS deks (
            key_id BLOB PRIMARY KEY CHECK (length(key_id) = 16),
            tenant_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            wrapped BLOB NOT NULL, created_at TEXT NOT NULL, destroyed_at TEXT);
        PRAGMA user_version = 1;""")
    db.close()
    return kek


def add_dek(keys_dir: Path, kek: bytes, *, tenant_id: int = 101, user_id: int = 7,
            destroyed: bool = False) -> tuple[bytes, bytes]:
    key_id, dek = os.urandom(16), os.urandom(32)
    nonce = os.urandom(12)
    wrapped = b"" if destroyed else nonce + AESGCM(kek).encrypt(nonce, dek, b"zm-wrap-v1|" + key_id)
    db = sqlite3.connect(keys_dir / "keystore.sqlite3")
    db.execute("INSERT INTO deks VALUES (?, ?, ?, ?, ?, ?)",
               (key_id, tenant_id, user_id, wrapped, "2026-12-12T00:00:00Z",
                "2026-12-12T01:00:00Z" if destroyed else None))
    db.commit()
    db.close()
    return key_id, dek


def fingerprint(kek: bytes) -> str:
    return hmac.new(kek, b"zm-kek-fp-v1", hashlib.sha256).hexdigest()[:32]


def zmblb2(dek: bytes, key_id: bytes, data: bytes, *, chunk_size: int = 64 * 1024) -> bytes:
    prefix = os.urandom(8)
    header = b"ZMBLB2" + key_id + prefix + struct.pack(">IQ", chunk_size, len(data))
    digest = hashlib.sha256(header).digest()
    chunks = max(1, -(-len(data) // chunk_size))
    out = [header]
    for i in range(chunks):
        piece = data[i * chunk_size:(i + 1) * chunk_size]
        aad = digest + struct.pack(">IB", i, 1 if i == chunks - 1 else 0)
        out.append(AESGCM(dek).encrypt(prefix + struct.pack(">I", i), piece, aad))
    return b"".join(out)


def zmc1(dek: bytes, key_id: bytes, value: str, *, table: str, column: str, row_id: int) -> str:
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, value.encode(), f"{table}.{column}:{row_id}".encode())
    return "zmc1:" + base64.b64encode(key_id + nonce + ct).decode()

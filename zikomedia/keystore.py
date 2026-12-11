"""Key store for ZIKO Media's per-user data keys (KEK/DEK), READ-ONLY in 1.6.4.

Design: docs/DESIGN-1.7.0.md (sections 1-3). 1.7.0 creates and writes these files; 1.6.4 (the
"bridge" release) only OPENS them if they exist, so rolling back from 1.7.0 to 1.6.4 keeps every
file and encrypted column readable. Nothing in 1.6.4 creates, rotates or destroys a key.

Both files live OUTSIDE the data directory, so no backup of the data directory ever contains them
(the whole point: a stolen backup must not include the key that opens it):

    <keys dir>/kek               32 random bytes, the key-encryption key (mode 0640 or stricter)
    <keys dir>/keystore.sqlite3  table ``deks``: one wrapped data key (DEK) per user per bot

A DEK is stored wrapped: ``nonce (12) || AES-256-GCM(KEK, nonce, dek, aad)`` with
``aad = b"zm-wrap-v1|" + key_id``, so a wrapped key cannot be moved to another key_id. A row with
``destroyed_at`` set (or an empty ``wrapped``) is a crypto-erased key: everything encrypted with
it is unreadable by design, and this module says so instead of failing obscurely.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import stat
import threading
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DEFAULT_KEYS_DIR = Path("/etc/ziko-media/keys")
KEK_FILE = "kek"
KEYSTORE_FILE = "keystore.sqlite3"
KEY_ID_SIZE = 16
KEK_SIZE = 32
WRAP_NONCE_SIZE = 12
WRAP_AAD_PREFIX = b"zm-wrap-v1|"
KEYSTORE_SCHEMA = 1


class KeyStoreError(Exception):
    """The key store exists but cannot be used (bad permissions, wrong size, corrupt, ...)."""


class KeyMissing(KeyStoreError):
    """No key with this key_id is in the key store."""


class KeyDestroyed(KeyStoreError):
    """The key was deliberately destroyed (user deleted): the data it protected is gone."""


def kek_fingerprint(kek: bytes) -> str:
    """Public, non-secret identifier of a KEK (also recorded in backup manifests by 1.7.0)."""
    return hmac.new(kek, b"zm-kek-fp-v1", hashlib.sha256).hexdigest()[:32]


def unwrap_dek(kek: bytes, key_id: bytes, wrapped: bytes) -> bytes:
    if len(wrapped) <= WRAP_NONCE_SIZE:
        raise KeyStoreError("wrapped key is too short")
    try:
        dek = AESGCM(kek).decrypt(wrapped[:WRAP_NONCE_SIZE], wrapped[WRAP_NONCE_SIZE:], WRAP_AAD_PREFIX + key_id)
    except Exception as exc:  # InvalidTag: wrong KEK, or the row was altered/moved
        raise KeyStoreError(f"key {key_id.hex()} does not unwrap with this KEK") from exc
    if len(dek) != 32:
        raise KeyStoreError(f"key {key_id.hex()} has an invalid length")
    return dek


class KeyStore:
    """Opened KEK + key store. Lookups are small, cached and thread-safe."""

    def __init__(self, keys_dir: Path, kek: bytes) -> None:
        self.keys_dir = Path(keys_dir)
        self._kek = kek
        self.fingerprint = kek_fingerprint(kek)
        self._cache: dict[bytes, bytes] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:  # never print key material
        return f"KeyStore({str(self.keys_dir)!r}, fingerprint={self.fingerprint})"

    @classmethod
    def open(cls, keys_dir: Path) -> KeyStore | None:
        """None when neither file exists (every install before 1.7.0). Raises KeyStoreError for a
        half-present or unsafe key store, so a broken setup is reported, never silently ignored."""
        keys_dir = Path(keys_dir)
        kek_path, db_path = keys_dir / KEK_FILE, keys_dir / KEYSTORE_FILE
        has_kek, has_db = kek_path.is_file(), db_path.is_file()
        if not has_kek and not has_db:
            return None
        if not has_kek:
            raise KeyStoreError(f"{db_path} exists but {kek_path} is missing; restore it from the recovery kit")
        if not has_db:
            raise KeyStoreError(f"{kek_path} exists but {db_path} is missing; restore it from the recovery kit")
        mode = stat.S_IMODE(os.stat(kek_path).st_mode)
        if mode & 0o007:
            raise KeyStoreError(f"{kek_path} is readable by other users (mode {mode:o}); run: chmod 640 {kek_path}")
        kek = kek_path.read_bytes()
        if len(kek) != KEK_SIZE:
            raise KeyStoreError(f"{kek_path} must be exactly {KEK_SIZE} bytes")
        store = cls(keys_dir, kek)
        version = store._query("PRAGMA user_version")[0][0]
        if version != KEYSTORE_SCHEMA:
            raise KeyStoreError(f"{db_path} has schema v{version}; this release reads v{KEYSTORE_SCHEMA}")
        return store

    def _query(self, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
        path = self.keys_dir / KEYSTORE_FILE
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                return conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise KeyStoreError(f"cannot read {path}: {type(exc).__name__}") from exc

    def dek(self, key_id: bytes) -> bytes:
        """The data key for ``key_id``. Raises KeyMissing or KeyDestroyed (never returns junk)."""
        if len(key_id) != KEY_ID_SIZE:
            raise KeyStoreError("invalid key id")
        with self._lock:
            cached = self._cache.get(key_id)
        if cached is not None:
            return cached
        rows = self._query("SELECT wrapped, destroyed_at FROM deks WHERE key_id = ?", (key_id,))
        if not rows:
            raise KeyMissing(f"key {key_id.hex()} is not in the key store")
        wrapped, destroyed_at = rows[0]
        if destroyed_at is not None or not wrapped:
            raise KeyDestroyed(f"key {key_id.hex()} was destroyed (its user's data was deleted)")
        dek = unwrap_dek(self._kek, key_id, bytes(wrapped))  # type: ignore[arg-type]
        with self._lock:
            self._cache[key_id] = dek
        return dek

    def summary(self) -> dict[str, object]:
        rows = self._query("SELECT COUNT(*), COUNT(destroyed_at) FROM deks")
        total, destroyed = (int(rows[0][0]), int(rows[0][1])) if rows else (0, 0)  # type: ignore[arg-type]
        return {"fingerprint": self.fingerprint, "keys": total - destroyed, "destroyed": destroyed}


def describe(keys_dir: Path) -> dict[str, object]:
    """Read-only state for `ziko-media status`; never raises, never includes key material."""
    report: dict[str, object] = {"dir": str(keys_dir), "state": "absent"}
    try:
        store = KeyStore.open(keys_dir)
    except (KeyStoreError, OSError) as exc:
        report.update(state="error", error=str(exc))
        return report
    if store is None:
        return report
    try:
        report.update(state="ok", **store.summary())
    except KeyStoreError as exc:
        report.update(state="error", error=str(exc))
    return report

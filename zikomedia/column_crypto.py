"""Encrypted database columns (``zmc1:``), READ-ONLY in 1.6.4.

1.7.0 encrypts a few sensitive columns with the data key (DEK) of the user they belong to, so
deleting that user's key makes them unreadable in every old backup too (crypto-erasure). 1.6.4
only DECODES such values, so a rollback from 1.7.0 keeps file names etc. readable.

Format: ``"zmc1:"`` followed by ``base64(key_id (16) || nonce (12) || AES-256-GCM ciphertext+tag)`` with
``aad = f"{table}.{column}:{row_id}"``, so a value copied to another row or column fails to
decrypt instead of showing the wrong data. A value without the prefix is plain text from before
1.7.0 and is returned unchanged.
"""
from __future__ import annotations

import base64
import binascii
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    from zikomedia.keystore import KeyStore

PREFIX = "zmc1:"
KEY_ID_SIZE = 16
NONCE_SIZE = 12

# The columns 1.7.0 may encrypt (DESIGN-1.7.0.md, section 11, decision 2).
ENCRYPTED_COLUMNS = frozenset({
    ("files", "name"), ("files", "tg_file_id"), ("audit", "detail"),
    ("payment_receipts", "photo_file_id"), ("payment_receipts", "photo_unique_id"),
})


class ColumnCryptoError(Exception):
    pass


def is_encrypted(value: object) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def aad(table: str, column: str, row_id: int) -> bytes:
    return f"{table}.{column}:{int(row_id)}".encode()


def decode(value: object, *, table: str, column: str, row_id: int, keystore: KeyStore | None) -> object:
    """Plain values pass through unchanged; ``zmc1:`` values are decrypted or raise
    ColumnCryptoError (missing key store, missing/destroyed key, tampering) -- never returned raw."""
    if not is_encrypted(value):
        return value
    assert isinstance(value, str)
    where = f"{table}.{column} of row {row_id}"
    if keystore is None:
        raise ColumnCryptoError(f"{where} is encrypted but no key store is configured (see ZM_KEYS_DIR)")
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ColumnCryptoError(f"{where} is not valid zmc1 data") from exc
    if len(raw) < KEY_ID_SIZE + NONCE_SIZE + 16:
        raise ColumnCryptoError(f"{where} is too short to be zmc1 data")
    key_id, nonce, ciphertext = raw[:KEY_ID_SIZE], raw[KEY_ID_SIZE:KEY_ID_SIZE + NONCE_SIZE], raw[KEY_ID_SIZE + NONCE_SIZE:]
    from zikomedia.keystore import KeyStoreError
    try:
        dek = keystore.dek(key_id)
    except KeyStoreError as exc:
        raise ColumnCryptoError(f"{where}: {exc}") from exc
    try:
        plain = AESGCM(dek).decrypt(nonce, ciphertext, aad(table, column, row_id))
    except Exception as exc:  # InvalidTag
        raise ColumnCryptoError(f"{where} failed to authenticate") from exc
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ColumnCryptoError(f"{where} is not UTF-8 after decryption") from exc

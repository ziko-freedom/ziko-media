"""Backup encryption for ZIKO Media, for the offsite copy of a server backup.

Scope: deliberately NOT used for the regular local backup that Update/Rollback (cli.py) read
automatically -- those run unattended and only the operator holds the private key, so an
encrypted local backup would make the existing self-healing Rollback unusable. This module only
encrypts a COPY meant to leave the server (see cli.py's "Export encrypted backup" menu item).

Design: hybrid RSA-OAEP + AES-256-GCM, using the ``cryptography`` package already a dependency of
this project (no new system package, unlike age/gpg). The public key lives on the server (0644,
not secret: it can only encrypt, never decrypt); the private key is generated once, shown to the
operator exactly once, and never written to any file on this server.

File format (``ZMBK1``): magic (5 bytes) + 2-byte big-endian length of the RSA-wrapped AES key +
that many bytes + 12-byte AES-GCM nonce + ciphertext (GCM's own 16-byte tag is its last bytes).
"""
from __future__ import annotations

import os
import struct

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"ZMBK1"


class BackupCryptoError(Exception):
    pass


def generate_keypair() -> tuple[bytes, bytes]:
    """(private_pem, public_pem). The caller decides what to do with each -- this function never
    touches the filesystem, so a mistake here cannot write a private key to disk by accident."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def encrypt_bytes(data: bytes, public_pem: bytes) -> bytes:
    public_key = serialization.load_pem_public_key(public_pem)
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise BackupCryptoError("the backup public key is not an RSA key")
    aes_key = os.urandom(32)
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, data, None)
    wrapped_key = public_key.encrypt(
        aes_key,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    if len(wrapped_key) > 0xFFFF:
        raise BackupCryptoError("unexpectedly large RSA-wrapped key")  # cannot happen with RSA-4096
    return MAGIC + struct.pack(">H", len(wrapped_key)) + wrapped_key + nonce + ciphertext


def decrypt_bytes(blob: bytes, private_pem: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        raise BackupCryptoError("not a ZIKO Media encrypted backup (bad magic)")
    offset = len(MAGIC)
    (key_len,) = struct.unpack(">H", blob[offset:offset + 2])
    offset += 2
    wrapped_key = blob[offset:offset + key_len]
    offset += key_len
    nonce = blob[offset:offset + 12]
    offset += 12
    ciphertext = blob[offset:]
    private_key = serialization.load_pem_private_key(private_pem, password=None)
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise BackupCryptoError("the supplied private key is not an RSA key")
    aes_key = private_key.decrypt(
        wrapped_key,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    return AESGCM(aes_key).decrypt(nonce, ciphertext, None)


def encrypt_file(src, dst, public_pem: bytes) -> None:
    from pathlib import Path
    src, dst = Path(src), Path(dst)
    data = src.read_bytes()
    blob = encrypt_bytes(data, public_pem)
    tmp = dst.with_name(f".{dst.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def decrypt_file(src, dst, private_pem: bytes) -> None:
    from pathlib import Path
    src, dst = Path(src), Path(dst)
    blob = src.read_bytes()
    data = decrypt_bytes(blob, private_pem)
    dst.write_bytes(data)

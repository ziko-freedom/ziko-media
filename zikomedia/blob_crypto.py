"""Content-at-rest encryption for ZIKO Media's blob storage (zikomedia/backend.py).

Finding S10 of the 1.6.0 review: every stored file sat on disk as plain bytes. Anyone with
filesystem access to the data directory (a misconfigured backup target, a compromised
unprivileged process on a shared host, a stolen disk) could read every uploaded file directly,
with no need to go through the application at all.

Design: AES-256-GCM, CHUNKED so a file can be decrypted incrementally -- this backend already
streams both writes and reads (a single `encrypt the whole blob as one GCM operation` design,
like the deliberately simpler zikomedia/backup_crypto.py, would force buffering an entire file in
memory to decrypt even one byte of it, and would break HTTP Range support in web.py::raw(), which
depends on backend.read() decrypting an arbitrary [start, end) slice without reading everything
before it).

File format (``ZMBLB1``): a 14-byte header (5-byte magic ``ZMBLB``, 1-byte version ``1``, then an
8-byte random nonce prefix unique to this blob), followed by consecutive encrypted chunks. Each
chunk holds up to CHUNK_SIZE bytes of plaintext; its AES-GCM nonce is the 8-byte prefix plus a
4-byte big-endian chunk index, so no two chunks of the same blob (or any other blob, since the
prefix is unique per blob) ever reuse a nonce. Each chunk's GCM tag (16 bytes, appended by
AESGCM.encrypt) authenticates that chunk independently, so corruption or tampering in one chunk
is detected without needing to check the whole file.

The PLAINTEXT size (stored separately in the `files` database table, same as before this existed)
is what every size/Range/ETag calculation in web.py already uses -- backend.py's own size() is
the only thing that now reports the larger ON-DISK size; nothing in this project reads that value
today (see backend.py), but future code must not assume it equals the plaintext size.

Key management: one AES-256 key for this whole server, generated once and loaded the same way
files-secret.key already is (zikomedia/config.py::load_or_create_secret) -- see config.py's
``ZM_ENCRYPT_BLOBS``/``blobs-secret.key`` wiring. Losing this key file makes every blob encrypted
with it permanently unreadable, same risk as losing files-secret.key or bot-tokens.key; it lives
in the data directory, so it is already included by every regular ("Backup now") backup.
"""
from __future__ import annotations

import os
import struct

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"ZMBLB"
VERSION = b"1"
NONCE_PREFIX_SIZE = 8
HEADER_SIZE = len(MAGIC) + len(VERSION) + NONCE_PREFIX_SIZE  # 14
TAG_SIZE = 16
CHUNK_SIZE = 1024 * 1024  # plaintext bytes per chunk; matches backend.py's own streaming CHUNK


class BlobCryptoError(Exception):
    pass


def new_nonce_prefix() -> bytes:
    """A fresh 8-byte prefix for one blob; combined with a per-chunk 4-byte counter below to form
    every chunk's unique 12-byte AES-GCM nonce."""
    return os.urandom(NONCE_PREFIX_SIZE)


def _chunk_nonce(nonce_prefix: bytes, chunk_index: int) -> bytes:
    if chunk_index < 0 or chunk_index > 0xFFFFFFFF:
        raise BlobCryptoError("chunk index out of range for a 4-byte counter")
    return nonce_prefix + struct.pack(">I", chunk_index)


def encode_header(nonce_prefix: bytes) -> bytes:
    if len(nonce_prefix) != NONCE_PREFIX_SIZE:
        raise BlobCryptoError("invalid nonce prefix length")
    return MAGIC + VERSION + nonce_prefix


def is_encrypted(header: bytes) -> bool:
    """True if ``header`` (the first HEADER_SIZE bytes of a stored blob) looks like one of ours.
    Anything else (including every blob written before this feature existed) is legacy plaintext
    -- read_chunk()/plaintext_size_to_disk_size() must never be called on it."""
    return len(header) >= HEADER_SIZE and header[:len(MAGIC)] == MAGIC and header[len(MAGIC):len(MAGIC) + 1] == VERSION


def decode_header(header: bytes) -> bytes:
    """Returns the nonce prefix from a validated encrypted-blob header. Caller must check
    is_encrypted() first."""
    if not is_encrypted(header):
        raise BlobCryptoError("not a ZMBLB1 encrypted blob (bad magic/version)")
    return header[len(MAGIC) + len(VERSION):HEADER_SIZE]


def encrypt_chunk(key: bytes, nonce_prefix: bytes, chunk_index: int, plaintext: bytes) -> bytes:
    return AESGCM(key).encrypt(_chunk_nonce(nonce_prefix, chunk_index), plaintext, None)


def decrypt_chunk(key: bytes, nonce_prefix: bytes, chunk_index: int, ciphertext: bytes) -> bytes:
    try:
        return AESGCM(key).decrypt(_chunk_nonce(nonce_prefix, chunk_index), ciphertext, None)
    except Exception as exc:  # cryptography raises InvalidTag; never leak ciphertext/key material
        raise BlobCryptoError(f"chunk {chunk_index} failed to authenticate/decrypt") from exc


def chunk_count(plaintext_size: int) -> int:
    if plaintext_size <= 0:
        return 0
    return (plaintext_size + CHUNK_SIZE - 1) // CHUNK_SIZE


def chunk_plaintext_len(plaintext_size: int, chunk_index: int) -> int:
    """How many plaintext bytes chunk ``chunk_index`` holds (the last chunk is usually shorter)."""
    remaining = plaintext_size - chunk_index * CHUNK_SIZE
    if remaining <= 0:
        raise BlobCryptoError("chunk index beyond this blob's plaintext size")
    return min(CHUNK_SIZE, remaining)


def disk_offset_for_chunk(chunk_index: int) -> int:
    """Byte offset, in the ON-DISK (encrypted) file, where chunk ``chunk_index`` starts."""
    return HEADER_SIZE + chunk_index * (CHUNK_SIZE + TAG_SIZE)


def plaintext_size_to_disk_size(plaintext_size: int) -> int:
    """Total encrypted file size (header + every chunk's ciphertext+tag) for a given plaintext
    size. Used only to size-check a freshly committed blob; nothing else needs this."""
    if plaintext_size <= 0:
        return HEADER_SIZE
    full_chunks, last_len = divmod(plaintext_size, CHUNK_SIZE)
    if last_len == 0:
        last_len = CHUNK_SIZE
        full_chunks -= 1
    return HEADER_SIZE + full_chunks * (CHUNK_SIZE + TAG_SIZE) + (last_len + TAG_SIZE)


def chunks_for_range(plaintext_size: int, start: int, end: int) -> range:
    """Which chunk indices (inclusive range) cover plaintext bytes [start, end] (0-indexed,
    inclusive, as web.py::raw() already computes for HTTP Range)."""
    if start < 0 or end < start or end >= max(plaintext_size, 1):
        raise BlobCryptoError("invalid plaintext range")
    first = start // CHUNK_SIZE
    last = end // CHUNK_SIZE
    return range(first, last + 1)


# ---------------------------------------------------------------------------- ZMBLB2 (read-only)
# Written by 1.7.0 with a per-user data key from zikomedia/keystore.py; 1.6.4 only READS it.
# Header (42 bytes): b"ZMBLB2" | key_id (16) | nonce prefix (8) | chunk size (>I) | plaintext
# length (>Q). Chunk i: AES-256-GCM, nonce = prefix || >I i, AAD = sha256(header) || >I i ||
# is_last (1 byte). The header is therefore authenticated by every chunk; swapping, dropping or
# cutting off chunks fails, and the exact on-disk size is checked against the declared length.
# An empty file is ONE chunk of 0 plaintext bytes (just its tag), so truncation to the header
# alone is detected as well.
MAGIC_V2 = b"ZMBLB2"
HEADER_V2_SIZE = len(MAGIC_V2) + 16 + NONCE_PREFIX_SIZE + 4 + 8  # 42
MIN_CHUNK_V2 = 64 * 1024
MAX_CHUNK_V2 = 16 * 1024 * 1024


def is_v2(prefix: bytes) -> bool:
    return prefix[:len(MAGIC_V2)] == MAGIC_V2


def parse_header_v2(header: bytes) -> tuple[bytes, bytes, int, int]:
    """(key_id, nonce_prefix, chunk_size, plaintext_len) of a ZMBLB2 header."""
    if len(header) != HEADER_V2_SIZE or not is_v2(header):
        raise BlobCryptoError("not a ZMBLB2 blob (bad magic or truncated header)")
    pos = len(MAGIC_V2)
    key_id = header[pos:pos + 16]
    nonce_prefix = header[pos + 16:pos + 16 + NONCE_PREFIX_SIZE]
    chunk_size, plaintext_len = struct.unpack(">IQ", header[pos + 16 + NONCE_PREFIX_SIZE:])
    if not MIN_CHUNK_V2 <= chunk_size <= MAX_CHUNK_V2:
        raise BlobCryptoError("ZMBLB2 header has an invalid chunk size")
    return key_id, nonce_prefix, chunk_size, plaintext_len


def chunk_count_v2(plaintext_len: int, chunk_size: int) -> int:
    return max(1, (plaintext_len + chunk_size - 1) // chunk_size)


def disk_size_v2(plaintext_len: int, chunk_size: int) -> int:
    return HEADER_V2_SIZE + plaintext_len + chunk_count_v2(plaintext_len, chunk_size) * TAG_SIZE


def chunk_aad_v2(header: bytes, chunk_index: int, is_last: bool) -> bytes:
    import hashlib
    return hashlib.sha256(header).digest() + struct.pack(">IB", chunk_index, 1 if is_last else 0)


def decrypt_chunk_v2(dek: bytes, header: bytes, nonce_prefix: bytes, chunk_index: int,
                     is_last: bool, ciphertext: bytes) -> bytes:
    try:
        return AESGCM(dek).decrypt(_chunk_nonce(nonce_prefix, chunk_index), ciphertext,
                                   chunk_aad_v2(header, chunk_index, is_last))
    except Exception as exc:  # InvalidTag: tampering, reordering, truncation or the wrong key
        raise BlobCryptoError(f"ZMBLB2 chunk {chunk_index} failed to authenticate/decrypt") from exc

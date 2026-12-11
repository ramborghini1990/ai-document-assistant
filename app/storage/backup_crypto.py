"""The encrypted container of a backup archive (ADR 0022): authenticated AES-256-GCM in chunks, a key per archive.

The archive inside is exactly the `.tar.gz` of `backup.py`; this module only wraps it. It is the one module of `app.storage` that
imports `cryptography` (a scoped allowance in the layering guard). It never reads the configuration and never logs: the key
arrives as an argument and appears in no message.

    header (48 bytes)  MAGIC "DPBKENC" | version 1 | chunk size (u32, big endian) | salt (32) | key id (4)
    chunks             AES-256-GCM(plaintext chunk) + 16-byte tag, `chunk size` plaintext bytes each but the last (1 to `chunk size`)

- The key of an archive is HKDF-SHA256(master key, salt): a fresh random salt gives every archive its own key.
- The nonce of a chunk is its counter (11 bytes) and one byte that is 1 for the last chunk only; the header is the associated data
  of every chunk. A changed byte, a reordered, duplicated, dropped or appended chunk, a truncation (also exactly at a chunk
  boundary, because the new last chunk was not sealed as the last) and a changed header all fail authentication.
- The key id is a truncated HMAC of the master key. It lets a wrong key be told from damage and reveals nothing usable.
- Writing streams: the plaintext archive never touches the disk. Reading authenticates every chunk before it returns; the caller
  gets a scratch file that it must discard when this raises (it may hold the chunks that preceded the damaged one) and parses
  nothing before the call has returned.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import os
import struct
from collections.abc import Buffer
from pathlib import Path
from typing import BinaryIO, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import MIN_BACKUP_KEY_BYTES
from app.storage.errors import StorageError

MAGIC = b"DPBKENC"
VERSION = 1
SALT_LEN = 32
KEY_ID_LEN = 4
TAG_LEN = 16
HEADER_LEN = len(MAGIC) + 1 + 4 + SALT_LEN + KEY_ID_LEN            # 48
DEFAULT_CHUNK_SIZE = 1024 * 1024
MAX_CHUNK_SIZE = 64 * 1024 * 1024
_HKDF_INFO = b"document-platform backup v1"
_KEY_ID_LABEL = b"document-platform backup key id"


class BackupCryptoError(StorageError):
    """An archive could not be encrypted or decrypted. The message says what was found and never holds a key."""


def _require_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) < MIN_BACKUP_KEY_BYTES:
        raise BackupCryptoError(f"the backup encryption key must hold at least {MIN_BACKUP_KEY_BYTES} bytes")


def _key_id(key: bytes) -> bytes:
    return hmac.new(key, _KEY_ID_LABEL, hashlib.sha256).digest()[:KEY_ID_LEN]


def key_id(key: bytes) -> str:
    """A short, non-secret name of `key` (8 hex characters), also stored in the header of what it encrypts."""
    return _key_id(key).hex()


def derive_key(key: bytes, salt: bytes) -> bytes:
    """The 256-bit key of one archive."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_HKDF_INFO).derive(key)


def _nonce(counter: int, last: bool) -> bytes:
    return counter.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def is_encrypted(path: Path) -> bool:
    """Whether the file starts with the container's magic bytes. The name is never consulted."""
    try:
        with path.open("rb") as handle:
            return handle.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


class EncryptingWriter(io.BufferedIOBase):
    """A write-only file object that seals what it is given into chunks and writes them to `raw`. Call `finish()` once the
    last byte was written (`close()` deliberately does not: an archive that was not finished is refused when read)."""

    def __init__(self, raw: BinaryIO, key: bytes, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        super().__init__()
        _require_key(key)
        if not 1 <= chunk_size <= MAX_CHUNK_SIZE:
            raise BackupCryptoError("the chunk size is out of range")
        salt = os.urandom(SALT_LEN)
        self._header = MAGIC + bytes([VERSION]) + struct.pack(">I", chunk_size) + salt + _key_id(key)
        self._aead = AESGCM(derive_key(key, salt))
        self._raw = raw
        self._chunk_size = chunk_size
        self._buffer = bytearray()
        self._counter = 0
        self._finished = False
        raw.write(self._header)

    def writable(self) -> bool:
        return True

    def flush(self) -> None:
        """Nothing is held back that a flush could release: a chunk is written when the next byte proves it is not the last."""

    def write(self, buffer: Buffer, /) -> int:
        if self._finished:
            raise BackupCryptoError("nothing can be written after the last chunk was sealed")
        data = bytes(buffer)
        self._buffer += data
        while len(self._buffer) > self._chunk_size:
            self._seal(bytes(self._buffer[:self._chunk_size]), last=False)
            del self._buffer[:self._chunk_size]
        return len(data)

    def finish(self) -> None:
        """Seal what is left as the last chunk."""
        if self._finished:
            raise BackupCryptoError("the last chunk was already sealed")
        self._seal(bytes(self._buffer), last=True)
        self._buffer.clear()
        self._finished = True

    def _seal(self, data: bytes, *, last: bool) -> None:
        self._raw.write(self._aead.encrypt(_nonce(self._counter, last), data, self._header))
        self._counter += 1


def _parse_header(header: bytes) -> Tuple[int, bytes, bytes]:
    """`(chunk size, salt, key id)` of a header, or `BackupCryptoError`."""
    if not header.startswith(MAGIC[:len(header)]) or not header:
        raise BackupCryptoError("not an encrypted backup: it does not start with the container's marker")
    if len(header) < HEADER_LEN:
        raise BackupCryptoError("the encrypted backup is truncated: its header is incomplete")
    if header[len(MAGIC)] != VERSION:
        raise BackupCryptoError(f"unsupported encrypted backup version {header[len(MAGIC)]}: this tool reads version {VERSION}")
    (chunk_size,) = struct.unpack(">I", header[8:12])
    if not 1 <= chunk_size <= MAX_CHUNK_SIZE:
        raise BackupCryptoError("the encrypted backup is damaged: its chunk size is out of range")
    return chunk_size, header[12:12 + SALT_LEN], header[12 + SALT_LEN:HEADER_LEN]


def decrypt_file(source: Path, target: Path, key: bytes) -> None:
    """Authenticate every chunk of `source` and write the plaintext archive to `target` (a new scratch file).

    Raises `BackupCryptoError` for a file that is not a container, another version, another key (the message names the key id
    of the archive), a truncated, extended, reordered or altered file. The target is not created for a wrong key."""
    _require_key(key)
    try:
        with source.open("rb") as handle:
            header = handle.read(HEADER_LEN)
            chunk_size, salt, archive_key_id = _parse_header(header)
            if not hmac.compare_digest(archive_key_id, _key_id(key)):
                raise BackupCryptoError(f"the backup was encrypted with another key (key id {archive_key_id.hex()}, the key in "
                                        f"use is {key_id(key)}): use the key it was made with")
            aead = AESGCM(derive_key(key, salt))
            block = handle.read(chunk_size + TAG_LEN)
            if not block:
                raise BackupCryptoError("the encrypted backup is truncated: it holds no data")
            counter = 0
            with target.open("wb") as out:
                while True:
                    following = handle.read(chunk_size + TAG_LEN)
                    last = not following
                    try:
                        plain = aead.decrypt(_nonce(counter, last), block, header)
                    except InvalidTag:
                        raise BackupCryptoError("the encrypted backup cannot be decrypted: it was altered, truncated or "
                                                "damaged") from None
                    out.write(plain)
                    if last:
                        return
                    block, counter = following, counter + 1
    except OSError as exc:
        raise BackupCryptoError(f"the encrypted backup could not be read or its scratch copy written ({type(exc).__name__})") from None

"""The encrypted container around a backup archive (ADR 0022): authenticated, chunked AES-256-GCM, a key per archive.
Offline, on scratch folders. Small chunks are used so that the chunk boundaries (where truncation hides) are cheap to reach."""
import io
import logging
import os
import struct
import tarfile
from pathlib import Path

import pytest

from app.storage import backup_crypto
from app.storage.backup_crypto import BackupCryptoError, EncryptingWriter, decrypt_file, derive_key, is_encrypted, key_id

KEY = b"0123456789abcdef" * 3                                   # 48 bytes
OTHER_KEY = b"fedcba9876543210" * 3
CHUNK = 16
TAG = 16
HEADER = backup_crypto.HEADER_LEN
SENTINEL = b"PERSONAL-DATA-Mario-Rossi-"


def encrypt(path: Path, data: bytes, key: bytes = KEY, chunk_size: int = CHUNK, piece: int = 0) -> Path:
    with path.open("wb") as raw:
        writer = EncryptingWriter(raw, key, chunk_size=chunk_size)
        if piece:
            for start in range(0, len(data), piece):
                writer.write(data[start:start + piece])
        else:
            writer.write(data)
        writer.finish()
    return path


def decrypt(path: Path, tmp_path: Path, key: bytes = KEY) -> bytes:
    target = tmp_path / "plain.out"
    decrypt_file(path, target, key)
    return target.read_bytes()


def damaged(path: Path, mutate) -> Path:
    data = bytearray(path.read_bytes())
    result = mutate(data)
    path.write_bytes(bytes(data if result is None else result))
    return path


def blocks(path: Path, chunk_size: int = CHUNK):
    """The header and the ciphertext blocks of a file (every block but the last has `chunk_size + TAG` bytes)."""
    data = path.read_bytes()
    body, size = data[HEADER:], chunk_size + TAG
    return data[:HEADER], [body[i:i + size] for i in range(0, len(body), size)]


def assemble(path: Path, header: bytes, parts) -> Path:
    path.write_bytes(header + b"".join(parts))
    return path


# ----------------------------------------------------------------------------- the round trip
@pytest.mark.offline
@pytest.mark.parametrize("size", [1, 15, 16, 17, 31, 32, 33, 48, 49, 100, 1000])
def test_round_trip_for_sizes_around_the_chunk_boundaries(tmp_path, size):
    data = bytes(range(256)) * 4
    data = data[:size]
    assert decrypt(encrypt(tmp_path / "a.enc", data), tmp_path) == data


@pytest.mark.offline
def test_round_trip_with_the_default_chunk_size_and_several_chunks(tmp_path):
    data = os.urandom(2 * 1024 * 1024 + 12345)
    path = tmp_path / "big.enc"
    with path.open("wb") as raw:
        writer = EncryptingWriter(raw, KEY)
        writer.write(data)
        writer.finish()
    assert decrypt(path, tmp_path) == data


@pytest.mark.offline
def test_many_small_writes_give_the_same_plaintext_as_one_write(tmp_path):
    data = os.urandom(333)
    assert decrypt(encrypt(tmp_path / "a.enc", data, piece=7), tmp_path) == data


@pytest.mark.offline
def test_an_empty_stream_round_trips(tmp_path):
    assert decrypt(encrypt(tmp_path / "e.enc", b""), tmp_path) == b""


@pytest.mark.offline
def test_a_tar_gz_can_be_written_through_the_writer_and_read_back(tmp_path):
    path = tmp_path / "t.enc"
    with path.open("wb") as raw:
        writer = EncryptingWriter(raw, KEY, chunk_size=64)
        with tarfile.open(fileobj=writer, mode="w:gz", compresslevel=1) as tar:
            info = tarfile.TarInfo("sqlite/database.db")
            info.size = 5000
            tar.addfile(info, io.BytesIO(b"x" * 5000))
        writer.finish()
    plain = tmp_path / "t.tar.gz"
    decrypt_file(path, plain, KEY)
    with tarfile.open(plain) as tar:
        assert tar.extractfile("sqlite/database.db").read() == b"x" * 5000


# ----------------------------------------------------------------------------- what is written
@pytest.mark.offline
def test_two_encryptions_of_the_same_data_differ_and_use_different_salts(tmp_path):
    one, two = (encrypt(tmp_path / name, SENTINEL * 20) for name in ("a.enc", "b.enc"))
    assert one.read_bytes() != two.read_bytes()
    assert one.read_bytes()[12:44] != two.read_bytes()[12:44]


@pytest.mark.offline
def test_the_ciphertext_holds_no_plaintext_and_no_key(tmp_path):
    path = encrypt(tmp_path / "a.enc", SENTINEL * 200, chunk_size=1024)
    data = path.read_bytes()
    assert SENTINEL not in data and b"PERSONAL" not in data
    assert KEY not in data and KEY[:16] not in data
    assert data.startswith(backup_crypto.MAGIC) and len(data) > HEADER + 200 * len(SENTINEL)


@pytest.mark.offline
def test_the_header_is_fixed_size_and_names_no_tenant_path_or_count(tmp_path):
    header, parts = blocks(encrypt(tmp_path / "a.enc", b"x" * 40))
    assert len(header) == HEADER == 48
    assert header[:7] == b"DPBKENC" and header[7] == 1
    assert struct.unpack(">I", header[8:12])[0] == CHUNK
    assert header[44:48].hex() == key_id(KEY)
    assert len(parts) == 3


@pytest.mark.offline
def test_the_key_of_an_archive_depends_on_its_salt(tmp_path):
    one, two = os.urandom(32), os.urandom(32)
    assert derive_key(KEY, one) == derive_key(KEY, one) and len(derive_key(KEY, one)) == 32
    assert derive_key(KEY, one) != derive_key(KEY, two)
    assert derive_key(KEY, one) != derive_key(OTHER_KEY, one) and derive_key(KEY, one) != KEY[:32]


@pytest.mark.offline
def test_the_key_id_is_short_stable_and_differs_between_keys():
    assert key_id(KEY) == key_id(KEY) and len(key_id(KEY)) == 8 and key_id(KEY) != key_id(OTHER_KEY)


@pytest.mark.offline
def test_an_encrypted_file_is_recognised_by_its_magic_not_by_its_name(tmp_path):
    assert is_encrypted(encrypt(tmp_path / "looks-plain.tar.gz", b"data"))
    plain = tmp_path / "looks-encrypted.tar.gz.enc"
    with tarfile.open(plain, "w:gz"):
        pass
    assert not is_encrypted(plain)
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "short").write_bytes(b"DPBK")
    assert not is_encrypted(tmp_path / "empty") and not is_encrypted(tmp_path / "short")
    assert not is_encrypted(tmp_path / "does-not-exist")


@pytest.mark.offline
def test_a_short_or_empty_key_is_refused_by_the_writer_too(tmp_path):
    for key in (b"", b"short", b"x" * 31):
        with pytest.raises(BackupCryptoError, match="key"):
            EncryptingWriter(io.BytesIO(), key)


@pytest.mark.offline
def test_a_writer_that_was_not_finished_leaves_a_file_that_is_refused(tmp_path):
    path = tmp_path / "unfinished.enc"
    with path.open("wb") as raw:
        writer = EncryptingWriter(raw, KEY, chunk_size=CHUNK)
        writer.write(b"y" * 100)                                 # full chunks are out, the last one never was
    with pytest.raises(BackupCryptoError):
        decrypt_file(path, tmp_path / "plain.out", KEY)


@pytest.mark.offline
def test_a_writer_refuses_data_after_finish_and_a_second_finish(tmp_path):
    writer = EncryptingWriter(io.BytesIO(), KEY, chunk_size=CHUNK)
    writer.write(b"a")
    writer.finish()
    with pytest.raises(BackupCryptoError):
        writer.write(b"b")
    with pytest.raises(BackupCryptoError):
        writer.finish()


# ----------------------------------------------------------------------------- what must be refused
@pytest.mark.offline
@pytest.mark.parametrize("offset", [0, 6, 7, 8, 11, 12, 30, 43, 44, 47,            # header: magic .. key id
                                    HEADER, HEADER + 5, HEADER + CHUNK + TAG + 3,  # first and second chunk
                                    -1, -TAG, -(TAG + 1)])                         # last byte (tag), tag start, last data
def test_a_flipped_byte_anywhere_is_refused(tmp_path, offset):
    path = encrypt(tmp_path / "a.enc", b"z" * 70)               # 5 chunks, the last one short
    index = offset if offset >= 0 else len(path.read_bytes()) + offset
    damaged(path, lambda data: data.__setitem__(index, data[index] ^ 0x01))
    with pytest.raises(BackupCryptoError):
        decrypt(path, tmp_path)


@pytest.mark.offline
def test_truncation_exactly_at_a_chunk_boundary_is_refused(tmp_path):
    path = encrypt(tmp_path / "a.enc", b"q" * (CHUNK * 3 + 5))
    header, parts = blocks(path)
    assert len(parts) == 4
    for kept in range(0, 4):                                    # drop the last block, then more
        assemble(tmp_path / f"cut{kept}.enc", header, parts[:kept])
        with pytest.raises(BackupCryptoError):
            decrypt(tmp_path / f"cut{kept}.enc", tmp_path)


@pytest.mark.offline
def test_truncation_in_the_middle_of_a_chunk_or_of_the_header_is_refused(tmp_path):
    path = encrypt(tmp_path / "a.enc", b"q" * 70)
    full = path.read_bytes()
    for length in (0, 3, 7, HEADER - 1, HEADER, HEADER + 1, len(full) - 1, len(full) - TAG, len(full) - TAG - 1):
        cut = tmp_path / f"cut-{length}.enc"
        cut.write_bytes(full[:length])
        with pytest.raises(BackupCryptoError):
            decrypt(cut, tmp_path)


@pytest.mark.offline
def test_appended_bytes_and_an_appended_valid_block_are_refused(tmp_path):
    path = encrypt(tmp_path / "a.enc", b"q" * 70)
    header, parts = blocks(path)
    for extra in (b"\x00", b"trailing garbage", parts[0], parts[-1], parts[1] + parts[2]):
        assemble(tmp_path / "x.enc", header, parts)
        with (tmp_path / "x.enc").open("ab") as handle:
            handle.write(extra)
        with pytest.raises(BackupCryptoError):
            decrypt(tmp_path / "x.enc", tmp_path)


@pytest.mark.offline
def test_reordered_duplicated_or_dropped_chunks_are_refused(tmp_path):
    header, parts = blocks(encrypt(tmp_path / "a.enc", b"q" * 70))
    assert len(parts) == 5
    variants = {"swapped": [parts[1], parts[0], *parts[2:]], "duplicated": [parts[0], parts[0], *parts[1:]],
                "dropped": [parts[0], *parts[2:]], "reversed-tail": [*parts[:3], parts[4], parts[3]]}
    for name, order in variants.items():
        assemble(tmp_path / f"{name}.enc", header, order)
        with pytest.raises(BackupCryptoError):
            decrypt(tmp_path / f"{name}.enc", tmp_path)


@pytest.mark.offline
def test_chunks_of_another_archive_with_the_same_key_are_refused(tmp_path):
    one = encrypt(tmp_path / "one.enc", b"A" * 70)
    two = encrypt(tmp_path / "two.enc", b"B" * 70)
    header, parts = blocks(one)
    _, others = blocks(two)
    assemble(tmp_path / "mixed.enc", header, [parts[0], others[1], *parts[2:]])
    with pytest.raises(BackupCryptoError):
        decrypt(tmp_path / "mixed.enc", tmp_path)


@pytest.mark.offline
def test_a_wrong_key_is_refused_with_the_key_id_and_releases_no_plaintext(tmp_path):
    path = encrypt(tmp_path / "a.enc", SENTINEL * 5)
    target = tmp_path / "plain.out"
    with pytest.raises(BackupCryptoError, match=key_id(KEY)) as caught:
        decrypt_file(path, target, OTHER_KEY)
    assert "another key" in str(caught.value)
    assert not target.exists()                                  # the target is not even created
    assert OTHER_KEY.decode() not in str(caught.value) and KEY.decode() not in str(caught.value)


@pytest.mark.offline
def test_a_changed_magic_version_or_chunk_size_in_the_header_is_refused_at_once(tmp_path):
    base = encrypt(tmp_path / "a.enc", b"x" * 70).read_bytes()
    cases = {
        "magic": b"NOTMAGIC" + base[8:],
        "version": base[:7] + b"\x02" + base[8:],
        "zero chunk": base[:8] + struct.pack(">I", 0) + base[12:],
        "absurd chunk": base[:8] + struct.pack(">I", 0xFFFFFFFF) + base[12:],
        "just over the limit": base[:8] + struct.pack(">I", backup_crypto.MAX_CHUNK_SIZE + 1) + base[12:],
    }
    for name, content in cases.items():
        bad = tmp_path / f"{name.replace(' ', '-')}.enc"
        bad.write_bytes(content)
        with pytest.raises(BackupCryptoError):
            decrypt(bad, tmp_path)


@pytest.mark.offline
def test_a_plain_file_is_refused_as_not_encrypted(tmp_path):
    plain = tmp_path / "p.tar.gz"
    with tarfile.open(plain, "w:gz"):
        pass
    with pytest.raises(BackupCryptoError, match="not an encrypted"):
        decrypt(plain, tmp_path)


@pytest.mark.offline
def test_the_key_never_appears_in_an_error_or_a_log_line(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    path = encrypt(tmp_path / "a.enc", b"x" * 70)
    messages = []
    for key in (OTHER_KEY,):
        with pytest.raises(BackupCryptoError) as caught:
            decrypt(path, tmp_path, key)
        messages.append(str(caught.value))
    damaged(path, lambda data: data.__setitem__(HEADER + 2, data[HEADER + 2] ^ 0x80))
    with pytest.raises(BackupCryptoError) as caught:
        decrypt(path, tmp_path)
    messages.append(str(caught.value))
    for text in messages + [caplog.text]:
        assert KEY.decode() not in text and OTHER_KEY.decode() not in text
        assert KEY[:12].decode() not in text and OTHER_KEY[:12].decode() not in text
    assert any("altered" in message for message in messages)

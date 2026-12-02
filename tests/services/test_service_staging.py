"""Filesystem staging of uploaded bytes for jobs (ADR 0003): tenant-scoped paths, no traversal, idempotent delete."""
import io
import uuid
from pathlib import Path

import pytest

from app.services.errors import NotFound
from app.services.staging import FilesystemStaging

JOB = str(uuid.uuid4())


@pytest.fixture
def staging(tmp_path: Path) -> FilesystemStaging:
    return FilesystemStaging(tmp_path / "stage")


@pytest.mark.offline
def test_put_then_open_returns_the_same_bytes(staging):
    assert staging.put("t1", JOB, io.BytesIO(b"contenuto")) == 9
    with staging.open("t1", JOB) as handle:
        assert handle.read() == b"contenuto"


@pytest.mark.offline
def test_put_copies_from_the_start_of_the_stream(staging):
    source = io.BytesIO(b"abcdef")
    source.read(3)
    staging.put("t1", JOB, source)
    with staging.open("t1", JOB) as handle:
        assert handle.read() == b"abcdef"


@pytest.mark.offline
def test_the_same_job_id_in_another_tenant_is_a_different_file(staging):
    staging.put("t1", JOB, io.BytesIO(b"uno"))
    with pytest.raises(NotFound):
        staging.open("t2", JOB)
    staging.put("t2", JOB, io.BytesIO(b"due"))
    with staging.open("t1", JOB) as a, staging.open("t2", JOB) as b:
        assert (a.read(), b.read()) == (b"uno", b"due")


@pytest.mark.offline
def test_open_of_a_missing_file_is_not_found(staging):
    with pytest.raises(NotFound):
        staging.open("t1", JOB)


@pytest.mark.offline
def test_delete_removes_the_file_and_is_idempotent(staging, tmp_path):
    staging.put("t1", JOB, io.BytesIO(b"x"))
    staging.delete("t1", JOB)
    staging.delete("t1", JOB)                                     # second call: nothing to do, no error
    staging.delete("t9", str(uuid.uuid4()))                       # never staged
    with pytest.raises(NotFound):
        staging.open("t1", JOB)
    assert list((tmp_path / "stage").rglob("*.bin")) == []


@pytest.mark.offline
def test_a_failed_copy_leaves_no_partial_file(staging, tmp_path):
    class Broken(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def readinto(self, buffer):                                # noqa: ANN001
            raise OSError("disk read error")

    with pytest.raises(OSError):
        staging.put("t1", JOB, io.BufferedReader(Broken()))
    assert [p for p in (tmp_path / "stage").rglob("*") if p.is_file()] == []
    with pytest.raises(NotFound):
        staging.open("t1", JOB)


@pytest.mark.offline
@pytest.mark.parametrize("tenant", ["", "   ", None, 5])
def test_a_blank_or_non_text_tenant_is_rejected_for_every_operation(staging, tenant):
    with pytest.raises(ValueError):
        staging.put(tenant, JOB, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        staging.open(tenant, JOB)
    with pytest.raises(ValueError):
        staging.delete(tenant, JOB)


@pytest.mark.offline
@pytest.mark.parametrize("tenant", ["..", ".", "../x", "a/b", r"a\b", r"..\..", "tenant b", "a" * 64])
def test_a_tenant_id_that_looks_like_a_path_stays_inside_the_root(staging, tmp_path, tenant):
    staging.put(tenant, JOB, io.BytesIO(b"x"))
    with staging.open(tenant, JOB) as handle:
        assert handle.read() == b"x"
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert len(files) == 1 and (tmp_path / "stage") in files[0].parents
    staging.delete(tenant, JOB)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.offline
@pytest.mark.parametrize("job_id", ["", "..", "../../etc/passwd", "not-a-uuid", "12345678123456781234567812345678",
                                    str(uuid.uuid4()).upper()])
def test_only_canonical_uuid_job_ids_are_accepted(staging, job_id):
    with pytest.raises(ValueError):
        staging.put("t1", job_id, io.BytesIO(b"x"))
    with pytest.raises(ValueError):
        staging.open("t1", job_id)
    with pytest.raises(ValueError):
        staging.delete("t1", job_id)


@pytest.mark.offline
def test_nothing_is_ever_written_outside_the_root(staging, tmp_path):
    staging.put("t1", JOB, io.BytesIO(b"x"))
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert len(written) == 1
    assert (tmp_path / "stage") in written[0].parents

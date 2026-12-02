"""Filesystem `UploadStaging`: `<root>/<hex of the tenant id>/<job_id>.bin` (ADR 0003).

The API process writes the uploaded bytes here and a worker (possibly another process) reads them back, so the root must
be a directory both can reach. The tenant becomes a directory name through its hex encoding (reversible, one name per
tenant, and `..` or a path separator in a tenant id can never leave the root); only a canonical uuid job id is accepted.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import BinaryIO

from app.services.errors import NotFound


class FilesystemStaging:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, tenant_id: str, job_id: str) -> Path:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        if not isinstance(job_id, str):
            raise ValueError("job_id must be a canonical uuid")
        try:
            canonical = str(uuid.UUID(job_id)) == job_id
        except ValueError:
            canonical = False
        if not canonical:
            raise ValueError("job_id must be a canonical uuid")
        return self._root / tenant_id.encode("utf-8").hex() / f"{job_id}.bin"

    def put(self, tenant_id: str, job_id: str, source: BinaryIO) -> int:
        target = self._path(tenant_id, job_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.seek(0)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(source, out)
                size = out.tell()
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return size

    def open(self, tenant_id: str, job_id: str) -> BinaryIO:
        try:
            return self._path(tenant_id, job_id).open("rb")
        except FileNotFoundError:
            raise NotFound(f"no staged upload for job {job_id!r}") from None

    def delete(self, tenant_id: str, job_id: str) -> None:
        self._path(tenant_id, job_id).unlink(missing_ok=True)

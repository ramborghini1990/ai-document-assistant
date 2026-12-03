"""SQLite `JobRepository`: durable, tenant-scoped job state (ADR 0003).

Each state change is a single conditional `UPDATE`, so two workers (or a duplicate delivery) cannot both win and a
terminal job never changes. Timestamps are UTC ISO strings in one fixed format, so comparing them as text is correct.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import MappingProxyType
from typing import Any, List, Mapping, Optional

from app.domain.jobs import JobStatus
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.protocols import StoredJob
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class SqliteJobRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def _now(self) -> str:
        return format_timestamp(self._clock())

    def create(self, kind: str, requested_by: str, params: Mapping[str, Any], *,
               tenant_id: Optional[str] = None) -> StoredJob:
        tenant = resolve_tenant(tenant_id)
        require_text("create", "kind", kind)
        require_text("create", "requested_by", requested_by)
        payload = prepare.json_object("params", params)
        created_at = self._now()
        job_id = str(uuid.uuid4())
        with connection() as conn:
            conn.execute(
                "INSERT INTO jobs (id, tenant_id, kind, status, requested_by, params_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_id, tenant, kind, JobStatus.QUEUED.value, requested_by, payload, created_at))
        return StoredJob(job_id=job_id, tenant_id=tenant, kind=kind, status=JobStatus.QUEUED,
                         requested_by=requested_by, params=MappingProxyType(json.loads(payload)),
                         created_at=created_at)

    def get(self, job_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredJob]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "job_id", job_id)
        with connection() as conn:
            row = conn.execute(f"SELECT {rows.JOB_COLUMNS} FROM jobs WHERE id = ? AND tenant_id = ?",
                               (job_id, tenant)).fetchone()
        return None if row is None else rows.to_job(row)

    def list_jobs(self, *, limit: int = 50, tenant_id: Optional[str] = None) -> List[StoredJob]:
        tenant = resolve_tenant(tenant_id)
        prepare.list_limit(limit)
        with connection() as conn:
            found = conn.execute(
                f"SELECT {rows.JOB_COLUMNS} FROM jobs WHERE tenant_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (tenant, limit)).fetchall()
        return [rows.to_job(r) for r in found]

    def _apply(self, sql: str, params: tuple[Any, ...]) -> bool:
        with connection() as conn:
            return conn.execute(sql, params).rowcount == 1

    def claim_running(self, job_id: str, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("claim_running", "job_id", job_id)
        now = self._now()
        return self._apply(
            "UPDATE jobs SET status = ?, started_at = ?, heartbeat_at = ? WHERE id = ? AND tenant_id = ? AND status = ?",
            (JobStatus.RUNNING.value, now, now, job_id, tenant, JobStatus.QUEUED.value))

    def update_progress(self, job_id: str, done: int, total: int, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("update_progress", "job_id", job_id)
        prepare.count(done, "done")
        prepare.count(total, "total")
        if done > total:
            raise ValueError("done must not exceed total")
        return self._apply(
            "UPDATE jobs SET progress_done = ?, progress_total = ?, heartbeat_at = ? "
            "WHERE id = ? AND tenant_id = ? AND status = ? AND progress_done <= ?",
            (done, total, self._now(), job_id, tenant, JobStatus.RUNNING.value, done))

    def mark_succeeded(self, job_id: str, result: Mapping[str, Any], *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_succeeded", "job_id", job_id)
        payload = prepare.json_object("result", result)
        now = self._now()
        return self._apply(
            "UPDATE jobs SET status = ?, result_json = ?, finished_at = ?, heartbeat_at = ? "
            "WHERE id = ? AND tenant_id = ? AND status = ?",
            (JobStatus.SUCCEEDED.value, payload, now, now, job_id, tenant, JobStatus.RUNNING.value))

    def mark_failed(self, job_id: str, error_code: str, error_message: str, *,
                    tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_failed", "job_id", job_id)
        require_text("mark_failed", "error_code", error_code)
        require_text("mark_failed", "error_message", error_message)
        return self._apply(
            "UPDATE jobs SET status = ?, error_code = ?, error_message = ?, finished_at = ? "
            "WHERE id = ? AND tenant_id = ? AND status IN (?, ?)",
            (JobStatus.FAILED.value, error_code, error_message, self._now(), job_id, tenant,
             JobStatus.QUEUED.value, JobStatus.RUNNING.value))

    def fail_if_stale(self, job_id: str, *, status: JobStatus, older_than_seconds: int, error_code: str,
                      error_message: str, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("fail_if_stale", "job_id", job_id)
        require_text("fail_if_stale", "error_code", error_code)
        require_text("fail_if_stale", "error_message", error_message)
        if status not in (JobStatus.QUEUED, JobStatus.RUNNING):
            raise ValueError("status must be queued or running")
        prepare.count(older_than_seconds, "older_than_seconds")
        now = self._clock()
        cutoff = format_timestamp(now - timedelta(seconds=older_than_seconds))
        seen = "created_at" if status is JobStatus.QUEUED else "COALESCE(heartbeat_at, started_at, created_at)"
        return self._apply(
            f"UPDATE jobs SET status = ?, error_code = ?, error_message = ?, finished_at = ? "
            f"WHERE id = ? AND tenant_id = ? AND status = ? AND {seen} < ?",
            (JobStatus.FAILED.value, error_code, error_message, format_timestamp(now), job_id, tenant,
             status.value, cutoff))

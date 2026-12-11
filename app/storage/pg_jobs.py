"""PostgreSQL `JobRepository` (ADR 0003): same contract as `sqlite_jobs.py`.

Each state change is one conditional `UPDATE`. Under READ COMMITTED a second writer waits for the row lock and then
re-evaluates the condition, so exactly one of two competing transitions applies.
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
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.pg_locks import lock_user
from app.storage.protocols import StoredJob
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresJobRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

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
        with tenant_session(self._connect, tenant) as db:
            lock_user(db, tenant, requested_by, exclusive=False)    # waits for an erasure of this user (ADR 0020)
            db.execute(
                "INSERT INTO jobs (id, tenant_id, kind, status, requested_by, params_json, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (job_id, tenant, kind, JobStatus.QUEUED.value, requested_by, payload, created_at))
        return StoredJob(job_id=job_id, tenant_id=tenant, kind=kind, status=JobStatus.QUEUED,
                         requested_by=requested_by, params=MappingProxyType(json.loads(payload)),
                         created_at=created_at)

    def get(self, job_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredJob]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "job_id", job_id)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(f"SELECT {rows.JOB_COLUMNS} FROM jobs WHERE id = %s AND tenant_id = %s",
                             (job_id, tenant)).fetchone()
        return None if row is None else rows.to_job(row)

    def list_jobs(self, *, limit: int = 50, tenant_id: Optional[str] = None) -> List[StoredJob]:
        tenant = resolve_tenant(tenant_id)
        prepare.list_limit(limit)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                f"SELECT {rows.JOB_COLUMNS} FROM jobs WHERE tenant_id = %s ORDER BY created_at DESC, seq DESC LIMIT %s",
                (tenant, limit)).fetchall()
        return [rows.to_job(r) for r in found]

    def _apply(self, tenant: str, sql: str, params: tuple[Any, ...]) -> bool:
        with tenant_session(self._connect, tenant) as db:
            return db.execute(sql, params).rowcount == 1

    def claim_running(self, job_id: str, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("claim_running", "job_id", job_id)
        now = self._now()
        return self._apply(
            tenant,
            "UPDATE jobs SET status = %s, started_at = %s, heartbeat_at = %s "
            "WHERE id = %s AND tenant_id = %s AND status = %s",
            (JobStatus.RUNNING.value, now, now, job_id, tenant, JobStatus.QUEUED.value))

    def update_progress(self, job_id: str, done: int, total: int, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("update_progress", "job_id", job_id)
        prepare.count(done, "done")
        prepare.count(total, "total")
        if done > total:
            raise ValueError("done must not exceed total")
        return self._apply(
            tenant,
            "UPDATE jobs SET progress_done = %s, progress_total = %s, heartbeat_at = %s "
            "WHERE id = %s AND tenant_id = %s AND status = %s AND progress_done <= %s",
            (done, total, self._now(), job_id, tenant, JobStatus.RUNNING.value, done))

    def mark_succeeded(self, job_id: str, result: Mapping[str, Any], *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_succeeded", "job_id", job_id)
        payload = prepare.json_object("result", result)
        now = self._now()
        return self._apply(
            tenant,
            "UPDATE jobs SET status = %s, result_json = %s, finished_at = %s, heartbeat_at = %s "
            "WHERE id = %s AND tenant_id = %s AND status = %s",
            (JobStatus.SUCCEEDED.value, payload, now, now, job_id, tenant, JobStatus.RUNNING.value))

    def mark_failed(self, job_id: str, error_code: str, error_message: str, *,
                    tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_failed", "job_id", job_id)
        require_text("mark_failed", "error_code", error_code)
        require_text("mark_failed", "error_message", error_message)
        return self._apply(
            tenant,
            "UPDATE jobs SET status = %s, error_code = %s, error_message = %s, finished_at = %s "
            "WHERE id = %s AND tenant_id = %s AND status IN (%s, %s)",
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
            tenant,
            "UPDATE jobs SET status = %s, error_code = %s, error_message = %s, finished_at = %s "
            f"WHERE id = %s AND tenant_id = %s AND status = %s AND {seen} < %s",
            (JobStatus.FAILED.value, error_code, error_message, format_timestamp(now), job_id, tenant,
             status.value, cutoff))

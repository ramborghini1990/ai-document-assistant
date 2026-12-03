"""Celery adapter (ADR 0003): a thin producer (`CeleryJobQueue`) and a thin task over `jobs.run_job`. The tests never reach
a broker: the producer talks to a recording double and the task runs eagerly on the in-memory transport."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.domain.jobs import JobStatus
from app.services import jobs
from app.services.bootstrap import build_default_context, build_job_queue
from app.services.errors import JobsUnavailable

ROOT = Path(__file__).resolve().parent.parent.parent


# ----------------------------------------------------------------------------- the Celery app
@pytest.mark.offline
def test_the_app_is_json_only_acks_late_and_never_prefetches(worker_modules):
    celery_app, _ = worker_modules
    conf = celery_app.create_celery_app("memory://").conf
    assert (conf.task_serializer, conf.result_serializer) == ("json", "json")
    assert list(conf.accept_content) == ["json"]                          # a pickle message is refused, not executed
    assert conf.task_acks_late is True and conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1 and conf.worker_concurrency == 1
    assert conf.task_ignore_result is True                                # the state lives in the jobs table
    assert conf.task_default_queue == celery_app.QUEUE_NAME
    assert conf.worker_hijack_root_logger is False


@pytest.mark.offline
@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_or_blank_broker_url_is_an_error_never_a_default_broker(worker_modules, monkeypatch, value):
    celery_app, _ = worker_modules
    if value is None:
        monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    else:
        monkeypatch.setenv("CELERY_BROKER_URL", value)
    with pytest.raises(RuntimeError, match="CELERY_BROKER_URL"):
        celery_app.create_celery_app()


@pytest.mark.offline
def test_the_task_is_registered_without_retries(worker_modules):
    celery_app, tasks = worker_modules
    task = celery_app.app.tasks[celery_app.TASK_NAME]
    assert task.name == tasks.run_job_celery.name == celery_app.TASK_NAME
    assert task.max_retries == 0 and task.acks_late is True and not getattr(task, "autoretry_for", ())


@pytest.mark.offline
def test_the_worker_command_registers_the_task():
    """`celery -A worker.celery_app worker` imports only that module: the app itself must name the task module, or every
    message is rejected as unregistered."""
    code = "; ".join([
        "from celery.app.utils import find_app",
        "app = find_app('worker.celery_app')",
        "app.loader.import_default_modules()",
        "app.finalize()",
        "print('worker.run_job' in app.tasks)",
    ])
    res = _run(code, {"CELERY_BROKER_URL": "memory://"})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "True"


# ----------------------------------------------------------------------------- the producer
@pytest.mark.offline
def test_enqueue_sends_only_the_two_ids_as_json(celery_app_double):
    from worker.queue import CeleryJobQueue
    from worker.celery_app import QUEUE_NAME, TASK_NAME
    CeleryJobQueue(celery_app_double).enqueue("job-1", "tenant-a")
    ((name, options),) = celery_app_double.sent
    assert name == TASK_NAME and options["args"] == ["job-1", "tenant-a"] and not options["kwargs"]
    assert options["queue"] == QUEUE_NAME
    json.dumps(options)                                                   # nothing but JSON ever crosses the broker


@pytest.mark.offline
@pytest.mark.parametrize("failure", [ConnectionRefusedError("redis://:secret@10.0.0.5:6379 refused"), RuntimeError("x")])
def test_a_broker_error_is_jobs_unavailable_without_leaking_the_url(celery_app_double, failure):
    from worker.queue import CeleryJobQueue
    celery_app_double.fail_with = failure
    with pytest.raises(JobsUnavailable) as caught:
        CeleryJobQueue(celery_app_double).enqueue("job-1", "tenant-a")
    assert "secret" not in str(caught.value) and "10.0.0.5" not in str(caught.value)


@pytest.mark.offline
def test_a_dead_broker_fails_the_submitted_job_and_removes_the_staged_bytes(jctx, celery_app_double, tmp_path):
    import dataclasses
    from worker.queue import CeleryJobQueue
    celery_app_double.fail_with = ConnectionRefusedError("down")
    context = dataclasses.replace(jctx, jobs=CeleryJobQueue(celery_app_double))
    with pytest.raises(JobsUnavailable):
        jobs.submit_ingestion(context, io.BytesIO(b"alfa"), "a.txt")
    (row,) = context.repos.jobs.list_jobs(tenant_id=context.tenant_id)
    assert (row.status, row.error_code) == (JobStatus.FAILED, "queue_unavailable")
    assert list((tmp_path / "staging").rglob("*.bin")) == []


# ----------------------------------------------------------------------------- the task
@pytest.mark.offline
def test_the_task_runs_the_job_the_message_names(task_context, queue, worker_modules):
    _, tasks = worker_modules
    view = jobs.submit_ingestion(task_context, io.BytesIO(b"alfa beta"), "a.txt")
    (job_id, tenant_id), = queue.enqueued
    tasks.run_job_task(job_id, tenant_id)
    done = jobs.get_job(task_context, view.job.job_id)
    assert done.job.status is JobStatus.SUCCEEDED and done.ingestion is not None


@pytest.mark.offline
def test_the_registered_task_runs_eagerly_with_json_arguments(task_context, queue, worker_modules):
    _, tasks = worker_modules
    view = jobs.submit_ingestion(task_context, io.BytesIO(b"alfa"), "a.txt")
    (job_id, tenant_id), = queue.enqueued
    result = tasks.run_job_celery.apply(args=json.loads(json.dumps([job_id, tenant_id])))
    assert result.successful()
    assert jobs.get_job(task_context, view.job.job_id).job.status is JobStatus.SUCCEEDED


@pytest.mark.offline
def test_a_failing_job_is_the_jobs_state_and_the_task_still_returns(task_context, queue, worker_modules):
    _, tasks = worker_modules
    view = jobs.submit_ingestion(task_context, io.BytesIO(b"ERROR: rotto"), "a.txt")
    (job_id, tenant_id), = queue.enqueued
    tasks.run_job_task(job_id, tenant_id)                                 # does not raise: Celery never retries it
    got = jobs.get_job(task_context, view.job.job_id).job
    assert (got.status, got.error_code) == (JobStatus.FAILED, "unreadable_document")


@pytest.mark.offline
def test_a_message_for_an_unknown_job_is_logged_and_dropped(task_context, worker_modules, caplog):
    _, tasks = worker_modules
    with caplog.at_level("ERROR", logger="worker.tasks"):
        tasks.run_job_task("00000000-0000-4000-8000-000000000000", "default")
    assert "job_message_dropped" in caplog.text


@pytest.mark.offline
def test_a_message_with_the_wrong_tenant_touches_nothing(task_context, queue, worker_modules, fakes):
    _, tasks = worker_modules
    view = jobs.submit_ingestion(task_context, io.BytesIO(b"alfa"), "a.txt")
    (job_id, _tenant), = queue.enqueued
    tasks.run_job_task(job_id, "tenant-b")
    assert jobs.get_job(task_context, view.job.job_id).job.status is JobStatus.QUEUED
    assert fakes.index.chunks == []


@pytest.mark.offline
def test_the_context_is_built_once_and_prepared_once(worker_modules, monkeypatch, jctx):
    _, tasks = worker_modules
    built, prepared = [], []
    monkeypatch.setattr(tasks, "_factory", lambda: built.append(1) or jctx)
    monkeypatch.setattr(tasks, "_prepare", lambda: prepared.append(1))
    monkeypatch.setattr(tasks, "_cache", [])
    first, second = tasks.get_context(), tasks.get_context()
    assert first is second and built == [1] and prepared == [1]


# ----------------------------------------------------------------------------- backend selection
@pytest.mark.offline
def test_jobs_backend_celery_builds_the_producer_when_a_broker_url_is_set(worker_modules, monkeypatch):
    from worker.queue import CeleryJobQueue
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    assert isinstance(build_job_queue("celery", lambda: None), CeleryJobQueue)       # type: ignore[arg-type]


@pytest.mark.offline
def test_jobs_backend_celery_without_a_broker_url_stops_the_start(monkeypatch):
    monkeypatch.setenv("JOB_BACKEND", "celery")
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    with pytest.raises(RuntimeError, match="CELERY_BROKER_URL"):
        build_default_context()


# ----------------------------------------------------------------------------- import hygiene (subprocess)
def _run(code: str, env_extra: dict, *, drop_broker: bool = False) -> subprocess.CompletedProcess:
    import os
    env = {**os.environ, **env_extra}
    if drop_broker:
        env.pop("CELERY_BROKER_URL", None)
    program = f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{code}"
    return subprocess.run([sys.executable, "-I", "-c", program], cwd=str(ROOT), capture_output=True, text=True, env=env)


@pytest.mark.offline
def test_importing_the_worker_app_loads_no_sdk_builds_no_context_and_opens_no_connection():
    code = "\n".join([
        "import sys, worker.tasks as t",
        "print(sorted(n for n in ('streamlit', 'google.genai', 'chromadb', 'fastapi') if n in sys.modules))",
        "print(t._cache)",
    ])
    res = _run(code, {"CELERY_BROKER_URL": "memory://"})
    assert res.returncode == 0, res.stderr
    assert res.stdout.split("\n")[:2] == ["[]", "[]"]


@pytest.mark.offline
def test_importing_the_producer_needs_neither_a_broker_url_nor_loads_celery_app():
    code = "import sys, worker.queue\nprint('worker.celery_app' in sys.modules)"
    res = _run(code, {}, drop_broker=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "False"

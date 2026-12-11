"""Several writers at once against a real server (ADR 0011). Opt-in: only collected with `TEST_DATABASE_URL`; one
throw-away schema per test. Where the outcome depends on who comes first, one transaction is paused while it holds its
lock, so the order is forced and the other writer is seen to wait."""
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.alerts.notifiers import SmtpEmailNotifier
from app.domain.alerts import AlertKey, DeliveryState
from app.domain.jobs import JobStatus
from app.services import alerts, deadlines, extraction, identity, ingestion, review
from app.services.adapters import PgVectorIndex
from app.services.context import ServiceContext
from app.services.errors import StaleGrid
from app.storage import pg_connection, pg_deadlines, pg_extractions, pg_jobs, pg_outbox, pg_privacy
from app.storage.errors import EmbeddingDimensionMismatch, ErasureBlocked, NotFound, ResultConflict
from app.storage.factory import build_postgres_repositories
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.pg_vectors import PostgresChunkStore
from app.storage.protocols import ResultWrite
from contract_support import Clock, edit, refusal_reason, result, throwaway_schema
from fakes_support import FakeAnswers, FakeEmbedder, FakeExtractor, FakeLoader

TEST_URL = os.getenv("TEST_DATABASE_URL")
LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
MODULE, SCHEMA = "iso_14001", "personnel_training"
MODEL = "modello-a"
WAIT = 30                                            # seconds: a hang is a failure, never a stuck suite

pytestmark = pytest.mark.postgres


@pytest.fixture
def server(monkeypatch):
    """Pooled repositories on a fresh schema, as a long-running process uses them."""
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    with throwaway_schema(TEST_URL) as target:
        monkeypatch.setenv("DATABASE_URL", target.app_url)
        monkeypatch.setenv("DB_POOL_MAX_SIZE", "12")
        ensure_postgres_tables()
        try:
            assert pg_connection.open_pool()
            clock = Clock()
            yield SimpleNamespace(repos=build_postgres_repositories(clock), clock=clock)
        finally:
            pg_connection.close_pool()


@pytest.fixture
def ctx(server):
    embedder = FakeEmbedder()
    context = ServiceContext(
        repos=server.repos, loader=FakeLoader(), embedder=embedder,
        index=PgVectorIndex(PostgresChunkStore(), embedder, MODEL), answers=FakeAnswers(), extract_fn=FakeExtractor(),
        now=lambda: datetime(2026, 12, 8, 10, 0)).for_user("revisore@azienda")
    identity.ensure_user(context, context.user_id)
    return context


def _upload(ctx, name):
    file = SimpleNamespace(name=name, pages=[{"page_number": 1, "text": f"testo di {name}", "is_scanned": False}])
    return ingestion.ingest_document(ctx, file, name).document_id


class _Thread(threading.Thread):
    """Runs `work` and keeps its return value or its exception."""

    def __init__(self, work):
        super().__init__(daemon=True)
        self._work, self.value, self.error = work, None, None
        self.start()

    def run(self):
        try:
            self.value = self._work()
        except BaseException as exc:  # noqa: BLE001 - asserted by the test
            self.error = exc

    def finished(self):
        self.join(WAIT)
        assert not self.is_alive(), "a writer is still blocked"
        return self


def _together(*works):
    return [thread.finished() for thread in [_Thread(work) for work in works]]


@contextmanager
def _paused(monkeypatch, module, name, after=False):
    """The first call of `module.name` waits until `release` is set (before it runs, or after it returned when `after`);
    `reached` says it got there."""
    original = getattr(module, name)
    reached, release, first = threading.Event(), threading.Event(), threading.Lock()

    def wrapper(*args, **kwargs):
        stop = first.acquire(blocking=False)
        if stop and not after:
            reached.set()
            assert release.wait(WAIT)
        value = original(*args, **kwargs)
        if stop and after:
            reached.set()
            assert release.wait(WAIT)
        return value

    monkeypatch.setattr(module, name, wrapper)
    try:
        yield SimpleNamespace(reached=reached, release=release)
    finally:
        release.set()


# ----------------------------------------------------------------------------- review and extraction
def test_two_reviewers_with_one_version_have_one_winner(ctx, monkeypatch):
    doc = _upload(ctx, "a.pdf")
    extraction.run_manual_extraction(ctx, [doc], MODULE, SCHEMA)
    version = review.grid_version(ctx, [doc], MODULE, SCHEMA)
    both_have_read = threading.Barrier(2)
    original = ctx.repos.extractions.replace_results

    def replace_after_both_read(*args, **kwargs):
        both_have_read.wait(WAIT)
        return original(*args, **kwargs)

    monkeypatch.setattr(ctx.repos.extractions, "replace_results", replace_after_both_read)

    def reviewer(text):
        rows = review.review_rows(ctx, [doc], MODULE, SCHEMA)
        rows[0]["corso_descrizione"] = text
        return lambda: review.save_review_rows(ctx, [doc], MODULE, SCHEMA, rows, expected_version=version)

    done = _together(reviewer("Antincendio"), reviewer("Carrello elevatore"))
    assert sorted(type(t.error).__name__ for t in done) == ["NoneType", "StaleGrid"]
    assert isinstance(next(t.error for t in done if t.error), StaleGrid)
    stored = extraction.load_records(ctx, [doc], MODULE, SCHEMA)[0]["fields"]["corso_descrizione"]["normalized_value"]
    (event,) = review.list_audit_events(ctx, doc)
    assert event.new_value.normalized_value == stored            # the trail says what is stored, nothing else


def _two_results(server):
    user = server.repos.users.create(tenant_id="a")
    docs = [server.repos.documents.add(user, f"{n}.pdf", tenant_id="a").document_id for n in ("a", "b")]
    for doc in docs:
        server.repos.extractions.save_result(doc, result(doc), tenant_id="a")
    return docs


def test_a_second_writer_waits_for_the_first_and_then_conflicts(server, monkeypatch):
    doc, _ = _two_results(server)

    def replace(key):
        return lambda: server.repos.extractions.replace_results(
            [ResultWrite(doc, result(doc, key), result(doc), (edit(),))], reviewer_id=key, tenant_id="a")

    with _paused(monkeypatch, pg_extractions, "_write_result") as pause:
        first = _Thread(replace("primo"))
        assert pause.reached.wait(WAIT)                          # the first holds the document row
        second = _Thread(replace("secondo"))
        second.join(1.0)
        assert second.is_alive()                                 # waiting, not reading the old result
        pause.release.set()
        first.finished(), second.finished()
    assert first.error is None and isinstance(second.error, ResultConflict)
    assert [e.reviewer_id for e in server.repos.reviews.list_events(doc, tenant_id="a")] == ["primo"]


def test_multi_document_writers_in_opposite_order_do_not_deadlock(server):
    first, second = _two_results(server)

    def replace(order):
        def work():
            for _ in range(15):
                writes = [ResultWrite(d, result(d), result(d)) for d in order]
                server.repos.extractions.replace_results(writes, tenant_id="a")
        return work

    assert [t.error for t in _together(replace([first, second]), replace([second, first]))] == [None, None]


# ----------------------------------------------------------------------------- deadlines
def _active(server):
    return server.repos.deadlines.list_active(tenant_id=None)


def test_removal_waits_for_a_running_sync_and_leaves_no_active_deadline(ctx, server, monkeypatch):
    doc = _upload(ctx, "a.pdf")
    extraction.run_manual_extraction(ctx, [doc], MODULE, SCHEMA)
    with _paused(monkeypatch, pg_deadlines, "_upsert") as pause:
        sync = _Thread(lambda: deadlines.sync_deadlines(ctx, [doc]))
        assert pause.reached.wait(WAIT)                          # the sync holds the document row
        removal = _Thread(lambda: ctx.repos.documents.mark_removed(doc))
        removal.join(1.0)
        assert removal.is_alive()
        pause.release.set()
        sync.finished(), removal.finished()
    assert sync.error is None and removal.error is None and _active(server) == []


def test_removal_racing_sync_never_leaves_an_active_deadline(ctx, server):
    for round_ in range(8):
        doc = _upload(ctx, f"{round_}.pdf")
        extraction.run_manual_extraction(ctx, [doc], MODULE, SCHEMA)
        done = _together(lambda: deadlines.sync_deadlines(ctx, [doc]), lambda: ingestion.remove_document(ctx, doc))
        assert [t.error for t in done] == [None, None]
        assert _active(server) == []


# ----------------------------------------------------------------------------- privacy (ADR 0020)
def _erase(server, user):
    return lambda: server.repos.privacy.erase_user(user, alias_for=lambda ledger: f"erased:{ledger}",
                                                   requested_by="dpo", tenant_id="a")


def test_erasure_locks_documents_in_the_writers_order_when_interleaved(server, monkeypatch):
    while True:                      # rows stored in the opposite order of their lock order: an unordered erasure goes wrong
        user = server.repos.users.create(tenant_id="a")
        docs = [server.repos.documents.add(user, f"{n}.pdf", tenant_id="a").document_id for n in "xy"]
        if docs[0] > docs[1]:
            break
    for doc in docs:
        server.repos.extractions.save_result(doc, result(doc), tenant_id="a")
    writes = [ResultWrite(d, result(d, "primo"), result(d), (edit(),)) for d in docs]
    with _paused(monkeypatch, pg_extractions, "require_live", after=True) as pause:
        writer = _Thread(lambda: server.repos.extractions.replace_results(writes, reviewer_id="rev", tenant_id="a"))
        assert pause.reached.wait(WAIT)                          # the writer holds the lower document, wants the other
        erasure = _Thread(_erase(server, user))
        erasure.join(1.0)
        assert erasure.is_alive()                                # queued behind the writer, holding nothing
        pause.release.set()
        writer.finished(), erasure.finished()
    assert writer.error is None and erasure.error is None
    assert {server.repos.documents.get(d, tenant_id="a").user_id for d in docs} == {erasure.value.alias}


def test_erasure_racing_multi_document_writers_does_not_deadlock(server):
    for round_ in range(15):
        user = server.repos.users.create(tenant_id="a")
        docs = [server.repos.documents.add(user, f"{round_}{n}.pdf", tenant_id="a").document_id for n in "xy"]
        for doc in docs:
            server.repos.extractions.save_result(doc, result(doc), tenant_id="a")
        writes = [ResultWrite(d, result(d, f"r{round_}"), result(d)) for d in reversed(docs)]
        done = _together(_erase(server, user), lambda: server.repos.extractions.replace_results(writes, tenant_id="a"))
        assert [t.error for t in done] == [None, None]
        assert {server.repos.documents.get(d, tenant_id="a").user_id for d in docs} == {done[0].value.alias}


def _user_with_history(server):
    """A user with a document and one finished job: nothing in flight, so an erasure is allowed."""
    user = server.repos.users.create(tenant_id="a")
    server.repos.documents.add(user, "storia.pdf", tenant_id="a")
    job = server.repos.jobs.create("kind", user, {}, tenant_id="a").job_id
    server.repos.jobs.claim_running(job, tenant_id="a")
    server.repos.jobs.mark_succeeded(job, {}, tenant_id="a")
    return user


def _create_job(server, user):
    return lambda: server.repos.jobs.create("kind", user, {}, tenant_id="a")


def _footprint(server, user):
    return server.repos.privacy.user_footprint(user, tenant_id="a")


def test_a_job_created_while_the_user_is_being_erased_waits_and_is_never_renamed(server, monkeypatch):
    user = _user_with_history(server)
    with _paused(monkeypatch, pg_privacy, "_user_sections", after=True) as pause:
        erasure = _Thread(_erase(server, user))
        assert pause.reached.wait(WAIT)                          # it holds the user's locks and has read the user's rows
        creator = _Thread(_create_job(server, user))
        creator.join(1.0)
        assert creator.is_alive()                                # a job has no foreign key to the user: the advisory lock holds it
        pause.release.set()
        erasure.finished(), creator.finished()
    assert erasure.error is None and creator.error is None
    assert erasure.value.counts["jobs"] == 1                     # the finished job, not the one created meanwhile
    jobs = {j.job_id: j for j in server.repos.jobs.list_jobs(tenant_id="a")}
    assert (jobs[creator.value.job_id].requested_by, jobs[creator.value.job_id].status) == (user, JobStatus.QUEUED)
    assert sorted(j.requested_by for j in jobs.values()) == sorted([user, erasure.value.alias])


def test_a_conversation_or_a_document_added_while_the_user_is_erased_ends_in_not_found(server, monkeypatch):
    user = _user_with_history(server)
    adders = (lambda: server.repos.conversations.create(user, tenant_id="a"),
              lambda: server.repos.documents.add(user, "tardivo.pdf", tenant_id="a"))
    with _paused(monkeypatch, pg_privacy, "_user_sections", after=True) as pause:
        erasure = _Thread(_erase(server, user))
        assert pause.reached.wait(WAIT)
        late = [_Thread(work) for work in adders]
        for thread in late:
            thread.join(1.0)
            assert thread.is_alive()                             # both wait for the row the erasure holds
        pause.release.set()
        erasure.finished(), [thread.finished() for thread in late]
    assert erasure.error is None
    assert [type(thread.error) for thread in late] == [NotFound, NotFound]        # not a foreign key violation
    assert _footprint(server, user).is_empty()


def test_an_erasure_waits_for_a_job_being_created_and_then_refuses(server, monkeypatch):
    user = _user_with_history(server)
    with _paused(monkeypatch, pg_jobs, "lock_user", after=True) as pause:
        creator = _Thread(_create_job(server, user))
        assert pause.reached.wait(WAIT)                          # it holds the shared lock and has not inserted yet
        erasure = _Thread(_erase(server, user))
        erasure.join(1.0)
        assert erasure.is_alive()
        pause.release.set()
        creator.finished(), erasure.finished()
    assert creator.error is None and isinstance(erasure.error, ErasureBlocked)    # it saw the queued job
    assert {j.requested_by for j in server.repos.jobs.list_jobs(tenant_id="a")} == {user}
    assert len(_footprint(server, user).sections["documents"]) == 1 and server.repos.privacy.list_ledger(tenant_id="a") == []


def test_job_creations_for_one_user_do_not_wait_for_each_other(server, monkeypatch):
    user = _user_with_history(server)
    with _paused(monkeypatch, pg_jobs, "lock_user", after=True) as pause:
        first = _Thread(_create_job(server, user))
        assert pause.reached.wait(WAIT)                          # the first holds the shared lock
        second = _Thread(_create_job(server, user)).finished()
        assert second.error is None and first.is_alive()
        pause.release.set()
        first.finished()
    assert first.error is None


def test_erasure_racing_job_and_conversation_creation_leaves_nothing_inconsistent(server):
    for _ in range(15):
        user = _user_with_history(server)
        erasure, job, conversation = _together(
            _erase(server, user), _create_job(server, user), lambda: server.repos.conversations.create(user, tenant_id="a"))
        assert job.error is None
        assert erasure.error is None or isinstance(erasure.error, ErasureBlocked)
        assert conversation.error is None or isinstance(conversation.error, NotFound)       # never a foreign key error
        if erasure.error is None:
            assert _footprint(server, user).sections["conversations"] == ()
    live = [j for j in server.repos.jobs.list_jobs(tenant_id="a", limit=100) if j.status in (JobStatus.QUEUED, JobStatus.RUNNING)]
    assert not [j for j in live if j.requested_by.startswith("erased:")]                    # no waiting job runs as an alias


# ----------------------------------------------------------------------------- ingestion and vectors
def test_parallel_ingestions_of_one_tenant_all_index(ctx):
    done = _together(*[(lambda n=n: _upload(ctx, f"{n}.pdf")) for n in range(8)])
    assert [t.error for t in done] == [None] * 8
    assert [ctx.index.count_chunks(t.value) for t in done] == [1] * 8
    assert len(ingestion.list_tenant_documents(ctx)) == 8


def test_first_vectors_of_two_dimensions_have_one_winner(server):
    store = PostgresChunkStore()
    user = server.repos.users.create(tenant_id="a")
    for round_ in range(8):
        model = f"modello-{round_}"                              # a fresh collection: no dimension stored yet
        start = threading.Barrier(2)

        def save(vector, document_id, model=model, start=start):
            def work():
                start.wait(WAIT)
                return store.save([{"document_id": document_id, "page_number": 1, "text": "x"}], [vector],
                                  model=model, tenant_id="a")
            return work

        docs = [server.repos.documents.add(user, "d.pdf", tenant_id="a").document_id for _ in range(2)]
        done = _together(save([1.0, 0.0], docs[0]), save([1.0, 0.0, 0.0], docs[1]))
        assert sorted(type(t.error).__name__ for t in done) == ["EmbeddingDimensionMismatch", "NoneType"]
        assert isinstance(next(t.error for t in done if t.error), EmbeddingDimensionMismatch)


# ----------------------------------------------------------------------------- jobs
def test_heartbeat_racing_expiry_ends_in_one_consistent_state(server):
    jobs = server.repos.jobs
    for _ in range(20):
        job = jobs.create("kind", "rev", {}, tenant_id="a").job_id
        assert jobs.claim_running(job, tenant_id="a")
        server.clock.advance(1000)                               # the heartbeat of the claim is now stale
        start = threading.Barrier(2)

        def beat(job=job, start=start):
            start.wait(WAIT)
            return jobs.update_progress(job, 1, 2, tenant_id="a")

        def expire(job=job, start=start):
            start.wait(WAIT)
            return jobs.fail_if_stale(job, status=JobStatus.RUNNING, older_than_seconds=900, error_code="worker_lost",
                                      error_message="m", tenant_id="a")

        beaten, expired = [t.value for t in _together(beat, expire)]
        assert beaten != expired                                 # exactly one of the two applied
        status = jobs.get(job, tenant_id="a").status
        assert status is (JobStatus.FAILED if expired else JobStatus.RUNNING)
        assert jobs.mark_succeeded(job, {}, tenant_id="a") is beaten


# ----------------------------------------------------------------------------- alert deliveries (ADR 0012)
def _keys(round_, count=6):
    return [AlertKey(f"dl-{round_}-{n}", "2027-01-31", 7, "email", "qualita@azienda.it") for n in range(count)]


def _claim(server, keys):
    return server.repos.outbox.claim(keys, stale_after_seconds=900, tenant_id="a")


@pytest.mark.parametrize("queued", [True, False], ids=["queued first", "no row yet"])
def test_parallel_claims_have_one_winner(server, queued):
    for round_ in range(8):
        keys = _keys(round_)
        if queued:
            server.repos.outbox.enqueue(keys, tenant_id="a")
        start = threading.Barrier(6)

        def claim(order, start=start):
            def work():
                start.wait(WAIT)
                return _claim(server, order)
            return work

        done = _together(*[claim(keys if n % 2 else list(reversed(keys))) for n in range(6)])
        assert [t.error for t in done] == [None] * 6                  # no deadlock, whatever order was asked for
        claimed = [key for t in done for key in t.value.claimed]
        assert sorted(claimed) == keys                                # each key once, none lost


def test_a_second_claim_waits_for_the_first_and_gets_nothing(server, monkeypatch):
    """Both callers get past the insert first (which would otherwise serialise them), so only the condition of the
    claiming `UPDATE` stands between them."""
    keys = _keys("attesa", 1)
    server.repos.outbox.enqueue(keys, tenant_id="a")
    past_the_insert = threading.Barrier(2)
    add = pg_outbox._add

    def add_then_meet(*args):
        added = add(*args)
        past_the_insert.wait(WAIT)
        return added

    monkeypatch.setattr(pg_outbox, "_add", add_then_meet)
    with _paused(monkeypatch, pg_outbox, "AlertKey") as pause:        # reached by the winner, before it commits
        both = [_Thread(lambda: _claim(server, keys)) for _ in range(2)]
        assert pause.reached.wait(WAIT)
        for thread in both:
            thread.join(1.0)
        assert all(thread.is_alive() for thread in both)              # the other one waits on the row
        pause.release.set()
        for thread in both:
            thread.finished()
    assert [thread.error for thread in both] == [None, None]
    loser, winner = sorted((thread.value for thread in both), key=lambda claim: len(claim.claimed))
    assert list(winner.claimed) == keys and loser.claimed == ()
    assert loser.refused == {keys[0]: DeliveryState.SENDING}


def test_overlapping_dispatch_runs_send_every_message_once(ctx, server, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    sent, lock = [], threading.Lock()

    def send(self, to, subject, body):
        with lock:
            sent.append((to, body))

    monkeypatch.setattr(SmtpEmailNotifier, "send", send)
    today = ctx.today().isoformat()
    for n in range(5):
        ctx.repos.deadlines.upsert(f"dl-{n}", "m", "s", "f", f"Scadenza numero {n};", today, [7], tenant_id=ctx.tenant_id)
    addresses = [f"destinatario{n}@azienda.it" for n in range(8)]
    for address in addresses:
        alerts.add_recipient(ctx, "email", address)

    done = _together(*[(lambda: alerts.scheduled_dispatch(ctx, dry_run=False)) for _ in range(4)])
    assert [t.error for t in done] == [None] * 4
    assert sum(t.value["sent_email"] for t in done) == 40 and sum(t.value["failed"] for t in done) == 0
    received = [(to, n) for to, body in sent for n in range(5) if f"Scadenza numero {n};" in body]
    assert sorted(received) == sorted((a, n) for a in addresses for n in range(5))


# ----------------------------------------------------------------------------- startup
def test_schema_setup_during_writes_does_not_deadlock(ctx):
    """A restarting process runs the DDL while others write."""
    stop = threading.Event()

    def writer(prefix):
        def work():
            count = 0
            while not stop.is_set() or count < 3:
                doc = _upload(ctx, f"{prefix}-{count}.pdf")
                extraction.run_manual_extraction(ctx, [doc], MODULE, SCHEMA)
                deadlines.sync_deadlines(ctx, [doc])
                try:
                    ingestion.remove_document(ctx, doc)
                except NotFound:
                    pass
                count += 1
        return work

    writers = [_Thread(writer(p)) for p in ("a", "b", "c", "d")]
    try:
        for _ in range(25):
            ensure_postgres_tables()
    finally:
        stop.set()
    assert [t.finished().error for t in writers] == [None] * 4

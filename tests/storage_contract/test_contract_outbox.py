"""AlertOutboxRepository on every backend: one delivery per alert and recipient, one holder at a time (ADR 0012)."""
import pytest

from app.domain.alerts import AlertKey, DeliveryState

KEY = AlertKey("dl-1", "2027-01-31", 7, "email", "qualita@azienda.it")
OTHER = AlertKey("dl-2", "2027-02-28", -1, "email", "qualita@azienda.it")
STALE = 900


def _claim(backend, *keys, tenant="a"):
    return backend.repos.outbox.claim(list(keys or (KEY,)), stale_after_seconds=STALE, tenant_id=tenant)


def _finish(backend, claim, state, tenant="a", **extra):
    return backend.repos.outbox.finish(claim.token, state, tenant_id=tenant, **extra)


def _states(backend, tenant="a"):
    rows = backend.sql("SELECT deadline_id, status, attempts FROM alert_outbox WHERE tenant_id = ? "
                       "ORDER BY deadline_id", (tenant,))
    return [(r["deadline_id"], r["status"], r["attempts"]) for r in rows]


def _log(backend, tenant="a"):
    rows = backend.sql("SELECT deadline_id, status, error FROM alert_log WHERE tenant_id = ? "
                       "ORDER BY deadline_id, status", (tenant,))
    return [(r["deadline_id"], r["status"], r["error"]) for r in rows]


@pytest.mark.offline
def test_enqueue_adds_one_pending_row_per_key(backend):
    outbox = backend.repos.outbox
    assert outbox.enqueue([OTHER, KEY, KEY], tenant_id="a") == 2
    assert outbox.enqueue([KEY], tenant_id="a") == 0
    assert _states(backend) == [("dl-1", "pending", 0), ("dl-2", "pending", 0)]
    assert outbox.unavailable([KEY, OTHER], tenant_id="a") == {}          # a pending delivery can still be claimed
    assert _log(backend) == []                                            # queueing is not an attempt


@pytest.mark.offline
def test_a_key_is_claimed_by_one_caller_only(backend):
    backend.repos.outbox.enqueue([KEY], tenant_id="a")
    first, second = _claim(backend), _claim(backend)
    assert first.claimed == (KEY,) and first.refused == {} and first.token
    assert second.claimed == () and second.refused == {KEY: DeliveryState.SENDING} and second.token != first.token
    assert backend.repos.outbox.unavailable([KEY], tenant_id="a") == {KEY: DeliveryState.SENDING}
    assert _states(backend) == [("dl-1", "sending", 1)]


@pytest.mark.offline
def test_a_claim_does_not_need_an_earlier_enqueue_and_takes_what_is_free(backend):
    _claim(backend, KEY)
    claim = _claim(backend, OTHER, KEY)
    assert claim.claimed == (OTHER,) and claim.refused == {KEY: DeliveryState.SENDING}


@pytest.mark.offline
def test_finish_writes_the_state_and_the_log_entry_together(backend):
    claim = _claim(backend, KEY, OTHER)
    assert _finish(backend, claim, DeliveryState.SENT) == 2
    assert _states(backend) == [("dl-1", "sent", 1), ("dl-2", "sent", 1)]
    assert _log(backend) == [("dl-1", "sent", None), ("dl-2", "sent", None)]
    assert backend.repos.alert_log.was_sent("dl-1", "2027-01-31", 7, "email", KEY.recipient, tenant_id="a")
    assert _finish(backend, claim, DeliveryState.FAILED, error="x") == 0  # a settled claim never changes
    assert _claim(backend, KEY).refused == {KEY: DeliveryState.SENT}


@pytest.mark.offline
def test_finish_with_a_wrong_claim_token_changes_nothing(backend):
    _claim(backend)
    assert backend.repos.outbox.finish("non-esiste", DeliveryState.SENT, tenant_id="a") == 0
    assert _states(backend) == [("dl-1", "sending", 1)] and _log(backend) == []


@pytest.mark.offline
def test_a_failed_delivery_can_be_claimed_again(backend):
    first = _claim(backend)
    _finish(backend, first, DeliveryState.FAILED, error="timeout")
    second = _claim(backend)
    assert second.claimed == (KEY,)
    assert _finish(backend, first, DeliveryState.SENT) == 0              # the old claim holds nothing any more
    _finish(backend, second, DeliveryState.SENT)
    assert _states(backend) == [("dl-1", "sent", 2)]
    assert _log(backend) == [("dl-1", "failed", "timeout"), ("dl-1", "sent", None)]


@pytest.mark.offline
def test_a_key_already_logged_sent_before_the_outbox_is_never_claimed(backend):
    backend.repos.alert_log.record("dl-1", "2027-01-31", 7, "email", KEY.recipient, "sent", tenant_id="a")
    assert backend.repos.outbox.enqueue([KEY], tenant_id="a") == 0
    claim = _claim(backend)
    assert claim.claimed == () and claim.refused == {KEY: DeliveryState.SENT} and _states(backend) == []
    assert backend.repos.outbox.unavailable([KEY], tenant_id="a") == {KEY: DeliveryState.SENT}


@pytest.mark.offline
def test_a_sent_logged_after_the_row_was_queued_still_stops_the_claim(backend):
    backend.repos.outbox.enqueue([KEY], tenant_id="a")
    backend.repos.alert_log.record("dl-1", "2027-01-31", 7, "email", KEY.recipient, "sent", tenant_id="a")
    assert _claim(backend).refused == {KEY: DeliveryState.SENT}


@pytest.mark.offline
def test_a_claim_within_the_timeout_stays_with_its_holder(backend):
    _claim(backend)
    backend.clock.advance(STALE - 1)
    claim = _claim(backend)
    assert claim.refused == {KEY: DeliveryState.SENDING} and claim.abandoned == ()


@pytest.mark.offline
def test_an_abandoned_claim_becomes_unknown_and_is_not_claimed_again(backend):
    _claim(backend)
    backend.clock.advance(STALE + 1)
    claim = _claim(backend)
    assert claim.claimed == () and claim.abandoned == (KEY,) and claim.refused == {KEY: DeliveryState.UNKNOWN}
    assert _states(backend) == [("dl-1", "unknown", 1)]
    ((_, status, error),) = _log(backend)
    assert status == "unknown" and error
    backend.clock.advance(10 * STALE)
    again = _claim(backend)
    assert again.claimed == () and again.abandoned == () and again.refused == {KEY: DeliveryState.UNKNOWN}
    assert len(_log(backend)) == 1


@pytest.mark.offline
@pytest.mark.parametrize("state", [DeliveryState.SENT, DeliveryState.FAILED])
def test_a_late_real_outcome_replaces_unknown(backend, state):
    first = _claim(backend)
    backend.clock.advance(STALE + 1)
    _claim(backend)
    assert _finish(backend, first, state) == 1
    assert _states(backend) == [("dl-1", state.value, 1)]


@pytest.mark.offline
def test_a_claim_never_touches_another_tenant(backend):
    ours = _claim(backend)
    theirs = _claim(backend, tenant="b")
    assert theirs.claimed == (KEY,)                                      # their own delivery of the same key
    assert _finish(backend, ours, DeliveryState.SENT, tenant="b") == 0
    backend.clock.advance(STALE + 1)
    assert _claim(backend, tenant="b").abandoned == (KEY,)
    assert _states(backend) == [("dl-1", "sending", 1)]


@pytest.mark.offline
@pytest.mark.parametrize("key", [
    AlertKey("", "2027-01-31", 7, "email", "a@b.it"), AlertKey("dl", " ", 7, "email", "a@b.it"),
    AlertKey("dl", "2027-01-31", "7", "email", "a@b.it"), AlertKey("dl", "2027-01-31", 7, "fax", "a@b.it"),
    AlertKey("dl", "2027-01-31", 7, "email", "a\x00@b.it"), ("dl", "2027-01-31", 7, "email", "a@b.it")])
def test_a_bad_key_writes_nothing(backend, key):
    for call in (lambda: backend.repos.outbox.enqueue([KEY, key], tenant_id="a"),
                 lambda: _claim(backend, KEY, key),
                 lambda: backend.repos.outbox.unavailable([key], tenant_id="a")):
        with pytest.raises(ValueError):
            call()
    assert _states(backend) == []


@pytest.mark.offline
@pytest.mark.parametrize("seconds", [0, -1, 1.5, True, None])
def test_a_claim_needs_a_positive_timeout(backend, seconds):
    with pytest.raises(ValueError, match="stale_after_seconds"):
        backend.repos.outbox.claim([KEY], stale_after_seconds=seconds, tenant_id="a")
    assert _states(backend) == []


@pytest.mark.offline
@pytest.mark.parametrize("state", [DeliveryState.PENDING, DeliveryState.SENDING, DeliveryState.UNKNOWN, "sent"])
def test_only_a_real_outcome_can_be_recorded(backend, state):
    claim = _claim(backend)
    with pytest.raises(ValueError, match="state"):
        _finish(backend, claim, state)
    assert _states(backend) == [("dl-1", "sending", 1)] and _log(backend) == []


@pytest.mark.offline
def test_no_keys_means_nothing(backend):
    assert backend.repos.outbox.enqueue([], tenant_id="a") == 0
    assert backend.repos.outbox.unavailable([], tenant_id="a") == {}
    claim = backend.repos.outbox.claim([], stale_after_seconds=STALE, tenant_id="a")
    assert claim.claimed == () and claim.refused == {} and _states(backend) == []

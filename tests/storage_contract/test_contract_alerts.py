"""RecipientRepository and AlertLogRepository on every backend: one list and one log per tenant (ADR 0007)."""
import pytest

from app.storage.errors import AlertAlreadySent

KEY = ("dl-1", "2027-01-31", 7, "email", "qualita@azienda.it")


def _listed(backend, tenant="a", channel=None):
    return [(r.channel, r.address) for r in backend.repos.recipients.list_active(channel, tenant_id=tenant)]


@pytest.mark.offline
def test_recipients_are_listed_in_insertion_order_and_filtered_by_channel(backend):
    recipients = backend.repos.recipients
    added = recipients.add("sms", "+393331234567", tenant_id="a")
    recipients.add("email", "z@azienda.it", tenant_id="a")
    recipients.add("email", "a@azienda.it", tenant_id="a")
    assert (added.tenant_id, added.channel, added.address, added.active) == ("a", "sms", "+393331234567", True)
    assert recipients.list_active(tenant_id="a")[0] == added
    assert _listed(backend) == [("sms", "+393331234567"), ("email", "z@azienda.it"), ("email", "a@azienda.it")]
    assert _listed(backend, channel="email") == [("email", "z@azienda.it"), ("email", "a@azienda.it")]


@pytest.mark.offline
def test_adding_again_reactivates_and_keeps_the_id(backend):
    recipients = backend.repos.recipients
    first = recipients.add("email", "a@azienda.it", tenant_id="a")
    assert recipients.add("email", "a@azienda.it", tenant_id="a") == first
    assert recipients.deactivate(first.recipient_id, tenant_id="a") is True
    assert recipients.deactivate(first.recipient_id, tenant_id="a") is False and _listed(backend) == []
    assert recipients.add("email", "a@azienda.it", tenant_id="a") == first and len(_listed(backend)) == 1


@pytest.mark.offline
def test_the_same_address_is_independent_per_tenant(backend):
    recipients = backend.repos.recipients
    ours = recipients.add("email", "a@azienda.it", tenant_id="a")
    theirs = recipients.add("email", "a@azienda.it", tenant_id="b")
    assert ours.recipient_id != theirs.recipient_id
    assert recipients.deactivate(ours.recipient_id, tenant_id="b") is False
    assert recipients.deactivate_all(tenant_id="b") == 1
    assert _listed(backend) == [("email", "a@azienda.it")] and _listed(backend, "b") == []


@pytest.mark.offline
@pytest.mark.parametrize("channel,address", [("fax", "a@b.it"), ("", "a@b.it"), ("email", ""), ("email", "   "),
                                             ("email", None), ("email", "a\x00@b.it")])
def test_a_bad_recipient_writes_nothing(backend, channel, address):
    with pytest.raises(ValueError):
        backend.repos.recipients.add(channel, address, tenant_id="a")
    assert backend.sql("SELECT id FROM alert_recipients") == []


@pytest.mark.offline
def test_only_a_logged_sent_counts(backend):
    log = backend.repos.alert_log
    log.record(*KEY, "failed", error="timeout", tenant_id="a")
    log.record(*KEY, "failed", error="timeout", tenant_id="a")          # every failed attempt is kept
    log.record(*KEY, "simulated", tenant_id="a")
    assert log.was_sent(*KEY, tenant_id="a") is False
    log.record(*KEY, "sent", tenant_id="a")
    assert log.was_sent(*KEY, tenant_id="a") is True
    assert len(backend.sql("SELECT id FROM alert_log")) == 4
    assert log.was_sent("dl-1", "2027-01-31", 30, "email", KEY[4], tenant_id="a") is False


@pytest.mark.offline
def test_the_log_never_answers_for_another_tenant(backend):
    log = backend.repos.alert_log
    log.record(*KEY, "sent", tenant_id="a")
    assert log.was_sent(*KEY, tenant_id="b") is False
    log.record(*KEY, "sent", tenant_id="b")                              # their own send, not a duplicate of ours
    assert log.was_sent(*KEY, tenant_id="b") is True


@pytest.mark.offline
def test_a_second_sent_is_refused_and_not_stored(backend):
    log = backend.repos.alert_log
    log.record(*KEY, "sent", tenant_id="a")
    with pytest.raises(AlertAlreadySent) as refused:
        log.record(*KEY, "sent", tenant_id="a")
    assert KEY[4] not in str(refused.value)
    assert len(backend.sql("SELECT id FROM alert_log")) == 1


@pytest.mark.offline
def test_an_overdue_threshold_is_accepted_and_the_entry_is_stored_as_given(backend):
    log = backend.repos.alert_log
    log.record("dl-1", "2027-01-31", -1, "sms", "+393331234567", "failed", error="città: errore", tenant_id="a")
    (row,) = backend.sql("SELECT tenant_id, threshold_days, status, error, sent_at FROM alert_log")
    assert (row["tenant_id"], row["threshold_days"], row["status"], row["error"]) == ("a", -1, "failed",
                                                                                      "città: errore")
    assert row["sent_at"] == "2026-12-03T10:00:00.000000+00:00"


@pytest.mark.offline
@pytest.mark.parametrize("change", [{"deadline_id": ""}, {"due_date": " "}, {"threshold_days": "7"},
                                    {"threshold_days": True}, {"channel": "fax"}, {"recipient": ""},
                                    {"status": ""}, {"error": 5}, {"error": "a\x00b"}])
def test_a_bad_log_entry_writes_nothing(backend, change):
    entry = {"deadline_id": "dl-1", "due_date": "2027-01-31", "threshold_days": 7, "channel": "email",
             "recipient": "a@b.it", "status": "sent", "error": None, **change}
    with pytest.raises(ValueError):
        backend.repos.alert_log.record(**entry, tenant_id="a")
    assert backend.sql("SELECT id FROM alert_log") == []

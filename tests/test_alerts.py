import pytest
from datetime import date
from app.alerts.scanner import scan_deadlines, classify, OVERDUE
from app.alerts.deadlines import extract_deadlines_from_records
from app.alerts.store import get_active_deadlines, upsert_deadline
from app.storage.factory import build_sqlite_repositories
from alerts_support import add_recipient, dispatch_alerts, log_alert, was_sent


@pytest.mark.offline
def test_alert_engine_full():
    assert classify(25, [30, 15, 7]) == 30
    assert classify(10, [30, 15, 7]) == 15
    assert classify(-2, [30, 15, 7]) == OVERDUE

    records = [{
        "source_document": "cert.pdf",
        "source_page": 1,
        "fields": {
            "nominativo_dipendente": {"normalized_value": "Mario Rossi", "status": "EXTRACTED"},
            "corso_descrizione": {"normalized_value": "Forklift", "status": "EXTRACTED"},
            "data_scadenza_rinnovo": {"normalized_value": "2026-10-15", "status": "EXTRACTED"}
        }
    }]
    dls = extract_deadlines_from_records("iso_14001", "personnel_training", records)
    assert len(dls) == 1
    d = dls[0]

    upsert_deadline(d["id"], d["module_id"], d["schema_name"], d["field_name"], d["description"], d["due_date"], d["thresholds"], d["source_document"], d["source_page"])
    add_recipient("email", "auditor@effeemme.it")
    add_recipient("sms", "+393331234567")

    res = dispatch_alerts(today=date(2026, 10, 1), dry_run=True)
    assert res["sent_email"] >= 1
    assert res["sent_sms"] >= 1

    log_alert(d["id"], d["due_date"], 15, "email", "auditor@effeemme.it", "sent")
    assert was_sent(d["id"], d["due_date"], 15, "email", "auditor@effeemme.it") is True


@pytest.mark.offline
def test_scan_deadlines_max_overdue_days():
    sample_deadlines = [
        {"id": "d1", "description": "Overdue recently", "due_date": "2026-10-05", "thresholds": [30, 15, 7], "module_id": "m1"},
        {"id": "d2", "description": "Overdue too old", "due_date": "2026-08-01", "thresholds": [30, 15, 7], "module_id": "m1"},
    ]
    # today is 2026-10-12:
    # d1 is 7 days overdue (days_left = -7) -> within max_overdue_days=30
    # d2 is 72 days overdue (days_left = -72) -> exceeds max_overdue_days=30
    alerts = scan_deadlines(sample_deadlines, today=date(2026, 10, 12), max_overdue_days=30)
    assert len(alerts) == 1
    assert alerts[0].deadline_id == "d1"


@pytest.mark.offline
def test_dispatch_alerts_configured_mock(monkeypatch):
    from app.alerts.notifiers import SmtpEmailNotifier
    monkeypatch.setattr(SmtpEmailNotifier, "configured", True)
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, sub, body: None)

    upsert_deadline("d_mock", "m1", "s1", "f1", "Test Mock", "2026-10-15", [30, 15, 7], "doc.pdf", 1)
    add_recipient("email", "audit_test@company.it")

    stats = dispatch_alerts(today=date(2026, 10, 10), dry_run=False)
    assert stats["sent_email"] >= 1
    assert stats["failed"] == 0



@pytest.mark.offline
def test_deactivate_all_deadlines_clears_registry():
    from app.alerts.store import deactivate_all_deadlines

    upsert_deadline("d_clear_1", "m1", "s1", "f1", "Clear A", "2026-11-01", [30, 15, 7], "a.pdf", 1)
    upsert_deadline("d_clear_2", "m1", "s1", "f1", "Clear B", "2026-12-01", [30, 15, 7], "b.pdf", 1)
    assert len(get_active_deadlines()) >= 2

    removed = deactivate_all_deadlines()
    assert removed >= 2
    assert get_active_deadlines() == []
    assert deactivate_all_deadlines() == 0


@pytest.mark.offline
def test_recipient_deactivation_and_reactivation():
    recipients = build_sqlite_repositories().recipients
    first = add_recipient("email", "remove_me@company.it")
    second = add_recipient("sms", "+393330000001")
    third = add_recipient("email", "user3@company.it")
    ids = {r.recipient_id for r in recipients.list_active()}
    assert ids == {first.recipient_id, second.recipient_id, third.recipient_id}

    # Deactivate by ID
    assert recipients.deactivate(first.recipient_id) is True
    assert recipients.deactivate(first.recipient_id) is False
    assert recipients.deactivate("does_not_exist") is False
    assert [r.recipient_id for r in recipients.list_active()] == [second.recipient_id, third.recipient_id]

    # Re-adding reactivates the row
    assert add_recipient("email", "remove_me@company.it").recipient_id == first.recipient_id
    assert "remove_me@company.it" in {r.address for r in recipients.list_active("email")}

    # Bulk clear
    assert recipients.deactivate_all() == 3
    assert recipients.list_active() == []
    assert recipients.deactivate_all() == 0

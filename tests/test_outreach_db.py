from tinydb import TinyDB

from HR import outreach_db
from HR.outreach_models import Contact


def test_existing_conversation_is_considered_contacted(monkeypatch, tmp_path):
    database = TinyDB(tmp_path / "outreach.json")
    monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino/?tracking=1")

    outreach_db.record_outreach(
        42, contact, outreach_db.STATUS_EXISTING_CONVERSATION
    )

    assert outreach_db.was_contacted(42, "https://linkedin.com/in/nino")
    assert not outreach_db.was_contacted(99, contact.profile_url)
    database.close()


def test_confirmed_send_takes_priority_over_conversation(monkeypatch, tmp_path):
    with TinyDB(tmp_path / "outreach.json") as database:
        monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
        contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
        outreach_db.record_outreach(42, contact, outreach_db.STATUS_EXISTING_CONVERSATION)
        outreach_db.record_outreach(42, contact, outreach_db.STATUS_SENT, verified=True)
        outreach_db.record_outreach(42, contact, outreach_db.STATUS_EXISTING_CONVERSATION)
        assert outreach_db.get_contacted_statuses(42) == {contact.profile_url: outreach_db.STATUS_SENT}


def test_only_successful_sends_count_toward_daily_limit(monkeypatch, tmp_path):
    database = TinyDB(tmp_path / "outreach.json")
    monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
    sent = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    skipped = Contact("Giorgi Gelashvili", "https://linkedin.com/in/giorgi")
    old = Contact("Mari Kapanadze", "https://linkedin.com/in/mari")

    outreach_db.record_outreach(42, sent, outreach_db.STATUS_SENT, verified=True)
    outreach_db.record_outreach(
        42, skipped, outreach_db.STATUS_EXISTING_CONVERSATION
    )
    outreach_db.record_outreach(42, old, outreach_db.STATUS_SENT, verified=True)
    records = outreach_db.outreach_table.all()
    records[-1]["timestamp"] = 1
    outreach_db.outreach_table.update(
        {"timestamp": 1}, doc_ids=[records[-1].doc_id]
    )

    assert outreach_db.count_sent_since(42, 100) == 1
    database.close()


def test_legacy_sent_record_without_delivery_confirmation_is_unverified(
    monkeypatch, tmp_path
):
    database = TinyDB(tmp_path / "outreach.json")
    monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")

    outreach_db.record_outreach(42, contact, outreach_db.STATUS_SENT)

    assert not outreach_db.was_contacted(42, contact.profile_url)
    assert outreach_db.count_sent_since(42, 0) == 0
    database.close()


def test_failed_contact_can_be_rechecked(monkeypatch, tmp_path):
    database = TinyDB(tmp_path / "outreach.json")
    monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    outreach_db.record_outreach(42, contact, outreach_db.STATUS_FAILED)

    assert not outreach_db.was_contacted(42, contact.profile_url)
    database.close()


def test_queuing_for_retry_preserves_check_error_until_the_chat_is_read(monkeypatch, tmp_path):
    with TinyDB(tmp_path / "outreach.json") as database:
        monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
        contact = Contact("Pending", "https://linkedin.com/in/pending")
        outreach_db.record_outreach(42, contact, outreach_db.STATUS_FAILED)
        outreach_db.save_candidates(42, [contact])
        assert outreach_db.get_cached_candidates(42) == [contact]
        assert outreach_db.get_profile_counts(42)[outreach_db.STATUS_FAILED] == 1
        outreach_db.record_outreach(42, contact, outreach_db.STATUS_EXISTING_CONVERSATION)
        assert not outreach_db.get_cached_candidates(42)
        assert outreach_db.get_profile_counts(42)[outreach_db.STATUS_FAILED] == 0


def test_cached_candidates_return_only_latest_pending_state(monkeypatch, tmp_path):
    database = TinyDB(tmp_path / "outreach.json")
    monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
    pending = Contact(
        "Nino Beridze", "https://linkedin.com/in/nino/", "HR Manager", "Tbilisi"
    )
    completed = Contact("Giorgi Gelashvili", "https://linkedin.com/in/giorgi")
    outreach_db.record_outreach(42, pending, outreach_db.STATUS_CANDIDATE)
    outreach_db.record_outreach(42, completed, outreach_db.STATUS_CANDIDATE)
    outreach_db.record_outreach(42, completed, outreach_db.STATUS_SENT)

    cached = outreach_db.get_cached_candidates(42)

    assert cached == [Contact(
        "Nino Beridze", "https://linkedin.com/in/nino", "HR Manager", "Tbilisi"
    )]
    database.close()


def test_retry_queue_survives_restart_and_respects_completed_profiles(monkeypatch, tmp_path):
    path = tmp_path / "outreach.json"
    check, send, pending, sent, dialog = [
        Contact(name, f"https://linkedin.com/in/{name}")
        for name in ("check", "send", "pending", "sent", "dialog")
    ]
    with TinyDB(path) as database:
        monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
        outreach_db.record_outreach(42, check, outreach_db.STATUS_FAILED)
        outreach_db.record_outreach(42, send, outreach_db.STATUS_SEND_FAILED)
        outreach_db.record_outreach(42, sent, outreach_db.STATUS_SENT, verified=True)
        outreach_db.record_outreach(42, dialog, outreach_db.STATUS_EXISTING_CONVERSATION)
        for contact in (check, sent, dialog):
            alias = Contact(contact.full_name, contact.profile_url + "/?tracking=2")
            outreach_db.record_outreach(42, alias, outreach_db.STATUS_FAILED)
        outreach_db.save_candidates(42, [pending])
        outreach_db.record_outreach(99, sent, outreach_db.STATUS_SEND_FAILED)

    with TinyDB(path) as database:
        monkeypatch.setattr(outreach_db, "outreach_table", database.table("outreach_log"))
        assert outreach_db.get_cached_candidates(42) == [pending, send, check]
        assert outreach_db.get_cached_candidates(99) == [sent]
        counts = outreach_db.get_profile_counts(42)
        assert counts[outreach_db.STATUS_CANDIDATE] == 3
        assert counts[outreach_db.STATUS_FAILED] == counts[outreach_db.STATUS_SEND_FAILED] == 1

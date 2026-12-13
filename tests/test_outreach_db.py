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

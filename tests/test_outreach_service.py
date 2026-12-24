from contextlib import contextmanager
from datetime import datetime
import threading
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import NoSuchWindowException
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from HR import outreach_db, outreach_service
from HR.outreach_models import Contact


def test_summary_uses_recent_messages_and_unique_unresolved_profiles(monkeypatch):
    clock = Mock()
    monkeypatch.setattr(outreach_db, "time", clock)
    monkeypatch.setattr(outreach_service, "time", clock)
    monkeypatch.setattr(outreach_service, "DAILY_MESSAGE_LIMIT", 2)
    service = outreach_service.OutreachService(None)

    def record(name, status, *, user=42):
        contact = Contact(name, f"https://linkedin.com/in/{name}")
        outreach_db.record_outreach(user, contact, status, verified=status == outreach_db.STATUS_SENT)

    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        clock.time.return_value = 100
        record("old", outreach_db.STATUS_SENT)
        record("dialog", outreach_db.STATUS_EXISTING_CONVERSATION)
        record("error", outreach_db.STATUS_FAILED)
        clock.time.return_value += outreach_service.ROLLING_WINDOW_SECONDS + 1
        assert service.recent_summary(42) is None

        record("dialog/?ref=1", outreach_db.STATUS_EXISTING_CONVERSATION)
        record("dialog", outreach_db.STATUS_FAILED)
        record("old", outreach_db.STATUS_CANDIDATE)
        record("error", outreach_db.STATUS_FAILED)
        record("resolved", outreach_db.STATUS_FAILED)
        record("resolved", outreach_db.STATUS_CANDIDATE)
        record("pending", outreach_db.STATUS_CANDIDATE)
        record("sent", outreach_db.STATUS_EXISTING_CONVERSATION)
        record("sent", outreach_db.STATUS_SENT)
        record("other", outreach_db.STATUS_FAILED, user=99)
        record("other-dialog", outreach_db.STATUS_EXISTING_CONVERSATION, user=99)

        assert service.recent_summary(42) == outreach_service.OutreachSummary(
            sent=1, previous_conversations=1, check_errors=1, available=1, remaining=1,
        )
        assert {c.full_name for c in outreach_db.get_cached_candidates(42)} == {"resolved", "pending", "error"}
        clock.time.return_value += outreach_service.ROLLING_WINDOW_SECONDS + 1
        assert service.recent_summary(42) is None


def test_send_error_does_not_count_as_a_check_error(monkeypatch):
    service = outreach_service.OutreachService(None)
    sent = Contact("Sent", "https://linkedin.com/in/sent")
    failed = Contact("Failed", "https://linkedin.com/in/failed")
    monkeypatch.setattr(
        outreach_service, "send_message",
        Mock(side_effect=outreach_service.MessageSendError("delivery failed")),
    )
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        outreach_db.record_outreach(42, sent, outreach_db.STATUS_SENT, verified=True)
        outreach_db.record_outreach(42, failed, outreach_db.STATUS_CANDIDATE)
        assert service._deliver(None, {}, 42, failed, "Hi") == outreach_db.STATUS_SEND_FAILED
        summary = service.recent_summary(42)
        assert summary.sent == 1
        assert summary.check_errors == 0
        assert summary.available == 1


def test_quota_recovers_per_send_after_24_hours_not_at_midnight(monkeypatch):
    clock = Mock()
    monkeypatch.setattr(outreach_db, "time", clock)
    monkeypatch.setattr(outreach_service, "time", clock)
    service = outreach_service.OutreachService(None)
    first_send = datetime.fromisoformat("2026-12-16T23:55:00+04:00").timestamp()
    first = Contact("First", "https://linkedin.com/in/first")
    second = Contact("Second", "https://linkedin.com/in/second")
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        clock.time.return_value = first_send
        outreach_db.record_outreach(42, first, outreach_db.STATUS_SENT, verified=True)
        outreach_db.record_outreach(99, first, outreach_db.STATUS_SENT, verified=True)
        clock.time.return_value = first_send + 600
        assert service.remaining_today(42) == 19
        outreach_db.record_outreach(42, second, outreach_db.STATUS_SENT, verified=True)
        clock.time.return_value = first_send + 86400 - 1
        assert service.remaining_today(42) == 18
        clock.time.return_value = first_send + 86400
        assert service.remaining_today(42) == 19
        clock.time.return_value = first_send + 86400 + 1
        assert service.remaining_today(42) == 19
        clock.time.return_value = first_send + 86400 + 601
        assert service.remaining_today(42) == 20


@pytest.mark.parametrize(
    "remaining, confirmed, sent, deferred_quota, deferred_confirmation",
    [(5, 2, 2, 0, 2), (2, 4, 2, 2, 0), (2, 2, 2, 2, 0), (0, 4, 0, 4, 0), (4, 0, 0, 0, 4)],
)
def test_campaign_obeys_both_confirmed_count_and_current_quota(
    monkeypatch, remaining, confirmed, sent, deferred_quota, deferred_confirmation,
):
    factory = Mock()
    service = outreach_service.OutreachService(None, factory, Mock(), Mock())
    monkeypatch.setattr(service, "remaining_today", lambda _: remaining)
    deliver = Mock(return_value=outreach_db.STATUS_SENT)
    monkeypatch.setattr(service, "_deliver", deliver)
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(4)]
    report = service.send_campaign(
        42, contacts, "Hi", threading.Event(), confirmed_limit=confirmed,
    )
    assert report.sent == deliver.call_count == sent
    assert report.deferred_by_daily_limit == deferred_quota
    assert report.deferred_by_confirmation == deferred_confirmation
    assert sent + deferred_quota + deferred_confirmation == len(contacts)
    assert factory.call_count == int(sent > 0)


def test_stop_accounts_for_every_contact_even_after_skips_and_errors(monkeypatch):
    service = outreach_service.OutreachService(None, Mock(), Mock(), Mock())
    monkeypatch.setattr(service, "remaining_today", lambda _: 4)
    monkeypatch.setattr(service, "_deliver", Mock(side_effect=[
        outreach_db.STATUS_SENT, outreach_db.STATUS_EXISTING_CONVERSATION, outreach_db.STATUS_SEND_FAILED,
    ]))
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(5)]
    stop = threading.Event()
    report = service.send_campaign(
        42, contacts, "Hi", stop, on_progress=lambda done, *_: stop.set() if done == 3 else None,
    )
    assert report.sent == report.skipped_existing_conversation == report.failed == 1
    assert report.stop_reason == outreach_service.STOP_BY_USER
    assert report.unprocessed == 2


def test_lost_window_after_send_starts_does_not_replay_campaign(monkeypatch):
    driver = Mock()
    factory = Mock(return_value=driver)
    authenticate = Mock()
    service = outreach_service.OutreachService(Mock(), factory, authenticate, Mock(return_value={}))
    monkeypatch.setattr(service, "remaining_today", lambda _: 2)
    send = Mock(side_effect=[True, NoSuchWindowException()])
    monkeypatch.setattr(outreach_service, "send_message", send)
    record = Mock()
    monkeypatch.setattr(outreach_service, "record_outreach", record)
    contacts = [
        Contact("First Person", "https://linkedin.com/in/one"),
        Contact("Second Person", "https://linkedin.com/in/two"),
    ]

    with pytest.raises(NoSuchWindowException):
        service.send_campaign(42, contacts, "Hi", threading.Event())

    factory.assert_called_once()
    authenticate.assert_called_once_with(driver, 42)
    driver.quit.assert_called_once()
    assert [invocation.args[2] for invocation in send.call_args_list] == contacts
    record.assert_called_once_with(42, contacts[0], outreach_service.STATUS_SENT, verified=True)


def test_campaign_continues_until_successful_send_quota_is_met(monkeypatch):
    service = outreach_service.OutreachService(hr_filter=None)
    contacts = [
        Contact(f"Candidate {index}", f"https://linkedin.com/in/candidate-{index}")
        for index in range(4)
    ]
    outcomes = iter((
        outreach_service.STATUS_EXISTING_CONVERSATION,
        outreach_service.STATUS_SENT,
        outreach_service.STATUS_SEND_FAILED,
        outreach_service.STATUS_SENT,
    ))
    progress = []

    @contextmanager
    def fake_browser(_tg_id):
        yield object()

    monkeypatch.setattr(service, "remaining_today", lambda _tg_id: 2)
    monkeypatch.setattr(service, "_locators_loader", lambda: {})
    monkeypatch.setattr(service, "_browser", fake_browser)
    monkeypatch.setattr(
        service, "_deliver",
        lambda *_args: next(outcomes),
    )
    stop_event = Mock(wraps=threading.Event())
    stop_event.wait.side_effect = AssertionError("Campaign paused between contacts")
    report = service.send_campaign(
        42, contacts, "Hi {first_name}", stop_event,
        on_progress=lambda *args: progress.append(args),
    )

    assert report.sent == 2
    assert report.skipped_existing_conversation == 1
    assert report.failed == 1
    assert report.deferred_by_daily_limit == 0
    assert [item[0] for item in progress] == [1, 2, 3, 4]


def test_campaign_defers_all_candidates_when_daily_quota_is_exhausted(monkeypatch):
    service = outreach_service.OutreachService(hr_filter=None)
    monkeypatch.setattr(service, "remaining_today", lambda _tg_id: 0)

    report = service.send_campaign(
        42,
        [Contact("Nino Beridze", "https://linkedin.com/in/nino")],
        "Hi",
        threading.Event(),
    )

    assert report.sent == 0
    assert report.deferred_by_daily_limit == 1


def test_find_candidates_uses_saved_profiles_without_opening_browser(monkeypatch):
    cached = Contact("Cached Candidate", "https://linkedin.com/in/cached", "HR")
    monkeypatch.setattr(outreach_service, "get_cached_candidates", lambda _tg_id: [cached])

    def unexpected_browser():
        raise AssertionError("Browser opened with saved candidates available")

    service = outreach_service.OutreachService(hr_filter=None, driver_factory=unexpected_browser)

    assert service.find_candidates(42) == outreach_service.ScanResult(None, [cached])


def test_one_pass_skips_existing_and_unreadable_chats_and_keeps_unvisited_contacts(
    monkeypatch, capsys,
):
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(6)]
    factory, locators = Mock(), Mock()
    service = outreach_service.OutreachService(Mock(), factory, Mock(), locators)
    duplicate = Contact("Duplicate", contacts[0].profile_url + "/?id=1")
    collect = Mock(return_value=contacts + [duplicate])
    monkeypatch.setattr(outreach_service, "collect_connections", collect)
    send = Mock(side_effect=[
        True, False, outreach_service.ConversationCheckError("timeout"),
        outreach_service.MessageSendError("send failed"), True,
    ])
    monkeypatch.setattr(outreach_service, "send_message", send)
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        scan = service.find_candidates(42)
        assert scan.candidates == contacts
        locators.assert_not_called()
        send.assert_not_called()
        factory.return_value.get.assert_not_called()
        assert not outreach_db.get_contacted_statuses(42)

        report = service.send_campaign(
            42, scan.candidates, "Hi", threading.Event(), confirmed_limit=2,
        )
        assert [c.args[2] for c in send.call_args_list] == contacts[:5]
        assert report == outreach_service.CampaignReport(
            sent=2, failed=1, check_errors=1, skipped_existing_conversation=1,
            deferred_by_confirmation=1,
        )
        assert service.remaining_today(42) == 18
        assert service.recent_summary(42).check_errors == 1
        assert service.find_candidates(42).candidates == [contacts[5], contacts[2], contacts[3]]
        collect.assert_called_once()
        assert f"[OutreachService._deliver] Пропущен {contacts[2].profile_url}\n" in capsys.readouterr().out


def test_next_campaign_rechecks_failed_profiles_once_and_uses_new_template(monkeypatch):
    service = outreach_service.OutreachService(Mock(), Mock(), Mock(), Mock())
    contacts = [Contact(f"HR{i} Example", f"https://linkedin.com/in/test-{i}") for i in range(3)]
    send = Mock(side_effect=[
        outreach_service.ConversationCheckError("timeout"),
        outreach_service.MessageSendError("no confirmation"),
        outreach_service.MessageSendError("not sent"),
        True, False, outreach_service.MessageSendError("not sent again"),
    ])
    monkeypatch.setattr(outreach_service, "send_message", send)
    monkeypatch.setattr(outreach_service, "collect_connections", Mock(side_effect=AssertionError("scan")))
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        outreach_db.save_candidates(42, contacts)
        first = service.send_campaign(42, contacts, "First", threading.Event())
        assert first == outreach_service.CampaignReport(check_errors=1, failed=2)
        assert send.call_count == 3
        assert service.remaining_today(42) == outreach_service.DAILY_MESSAGE_LIMIT

        retry = service.find_candidates(42)
        assert retry.candidates == contacts
        assert send.call_count == 3
        second = service.send_campaign(42, retry.candidates, "New {first_name}", threading.Event())
        assert [call.args[3] for call in send.call_args_list[3:]] == ["New HR0", "New HR1", "New HR2"]
        assert second == outreach_service.CampaignReport(sent=1, skipped_existing_conversation=1, failed=1)
        assert service.find_candidates(42).candidates == contacts[2:]
        assert service.remaining_today(42) == outreach_service.DAILY_MESSAGE_LIMIT - 1

from contextlib import contextmanager
import threading

from HR import outreach_service
from HR.outreach_models import Contact


def test_campaign_continues_until_successful_send_quota_is_met(monkeypatch):
    service = outreach_service.OutreachService(hr_filter=None)
    contacts = [
        Contact(f"Candidate {index}", f"https://linkedin.com/in/candidate-{index}")
        for index in range(4)
    ]
    outcomes = iter((
        outreach_service.STATUS_EXISTING_CONVERSATION,
        outreach_service.STATUS_SENT,
        outreach_service.STATUS_FAILED,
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
    monkeypatch.setattr(service, "_interrupted_during_pause", lambda _event: False)

    report = service.send_campaign(
        42, contacts, "Hi {first_name}", threading.Event(),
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


def test_scan_reuses_cached_contacts_and_continues_after_profile_error(monkeypatch):
    cached = Contact("Cached Candidate", "https://linkedin.com/in/cached", "HR")
    failed = Contact("Broken Profile", "https://linkedin.com/in/broken", "HR")
    fresh = Contact("Fresh Candidate", "https://linkedin.com/in/fresh", "HR")
    service = outreach_service.OutreachService(hr_filter=object())
    recorded = []

    @contextmanager
    def fake_browser(_tg_id):
        yield object()

    class TargetFilter:
        @staticmethod
        def is_target(_contact):
            return True

    service._filter = TargetFilter()
    monkeypatch.setattr(service, "_locators_loader", lambda: {})
    monkeypatch.setattr(service, "_browser", fake_browser)
    monkeypatch.setattr(outreach_service, "get_cached_candidates", lambda _tg_id: [cached])
    monkeypatch.setattr(
        outreach_service, "collect_connections", lambda _driver: [cached, failed, fresh]
    )
    monkeypatch.setattr(outreach_service, "was_contacted", lambda *_args: False)

    def check_thread(_driver, _locators, contact):
        if contact is failed:
            raise outreach_service.MessageSendError("No composer on this profile")
        return False

    monkeypatch.setattr(outreach_service, "has_existing_conversation", check_thread)
    monkeypatch.setattr(
        outreach_service, "record_outreach",
        lambda _tg_id, contact, status: recorded.append((contact, status)),
    )

    result = service.find_candidates(42)

    assert result.candidates == [cached, fresh]
    assert [(contact, status) for contact, status in recorded] == [
        (failed, outreach_service.STATUS_FAILED),
        (fresh, outreach_service.STATUS_CANDIDATE),
    ]

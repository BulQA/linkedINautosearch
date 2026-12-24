"""Оркестрация рассылки: найти HR-контакты и разослать им сообщения с лимитами."""

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from HR.connections_parser import collect_connections
from core.browser_session import browser_sessions
from core.browser_tab import SearchStopped
from core.console import log
from core.driver_utils import authenticated_browser
from HR.hr_filter import HrContactFilter
from core.linkedin_parser import ensure_authenticated
from vacancies.locators import load_locators
from HR.message_sender import ConversationCheckError, MessageSendError, send_message
from HR.outreach_config import (
    DAILY_MESSAGE_LIMIT,
    ROLLING_WINDOW_SECONDS,
)
from HR.outreach_db import (
    STATUS_FAILED,
    STATUS_CANDIDATE,
    STATUS_EXISTING_CONVERSATION,
    STATUS_SEND_FAILED,
    STATUS_SENT,
    count_sent_since,
    get_cached_candidates,
    get_contacted_statuses,
    get_profile_counts,
    record_outreach,
    save_candidates,
)
from HR.outreach_models import Contact, normalize_profile_url, render_message
from core.page_guard import SessionBlockedError

STOP_BY_USER = "stopped_by_user"
STOP_BLOCKED = "session_blocked"


def available_count(candidates: int, remaining: int) -> int:
    """Сколько отправок можно предложить пользователю для данного списка."""
    return max(0, min(candidates, remaining))


@dataclass(frozen=True)
class OutreachSummary:
    sent: int
    previous_conversations: int
    check_errors: int
    available: int
    remaining: int


@dataclass(frozen=True)
class ScanResult:
    total_connections: int | None
    candidates: list
    previously_sent: int = 0
    previous_conversations: int = 0


@dataclass
class CampaignReport:
    sent: int = 0
    failed: int = 0
    check_errors: int = 0
    skipped_existing_conversation: int = 0
    deferred_by_daily_limit: int = 0
    stop_reason: Optional[str] = None
    deferred_by_confirmation: int = 0
    unprocessed: int = 0


class OutreachService:
    def __init__(
            self,
            hr_filter: HrContactFilter,
            driver_factory: Callable | None = None,
            authenticate: Callable = ensure_authenticated,
            locators_loader: Callable = load_locators,
            *, sessions=browser_sessions,
    ):
        self._filter = hr_filter
        self._sessions = sessions
        self._driver_factory = driver_factory
        self._authenticate = authenticate
        self._locators_loader = locators_loader

    @staticmethod
    def _quota(tg_id: int) -> tuple[int, int]:
        now = time.time()
        sent = count_sent_since(tg_id, now - ROLLING_WINDOW_SECONDS, until=now)
        return sent, max(0, DAILY_MESSAGE_LIMIT - sent)

    def remaining_today(self, tg_id: int) -> int:
        _, remaining = self._quota(tg_id)
        return remaining

    def recent_summary(self, tg_id: int) -> OutreachSummary | None:
        """Отправки за период лимита и текущее состояние HR по всей истории."""
        sent, remaining = self._quota(tg_id)
        if not sent:
            return None

        counts = get_profile_counts(tg_id)
        return OutreachSummary(
            sent=sent,
            previous_conversations=counts[STATUS_EXISTING_CONVERSATION],
            check_errors=counts[STATUS_FAILED],
            available=available_count(counts[STATUS_CANDIDATE], remaining),
            remaining=remaining,
        )

    def find_candidates(self, tg_id: int, *, stop_event=None) -> ScanResult:
        """Подготовить очередь по контактам и журналу, не открывая диалоги."""
        candidates = get_cached_candidates(tg_id)
        if candidates:
            return ScanResult(total_connections=None, candidates=candidates)

        try:
            with self._browser(tg_id, stop_event=stop_event) as driver:
                connections = collect_connections(driver, stop_event=stop_event)
        except SearchStopped:
            return ScanResult(total_connections=None, candidates=[])
        if stop_event and stop_event.is_set():
            return ScanResult(total_connections=None, candidates=[])

        history = get_contacted_statuses(tg_id)
        previously_sent = previous_conversations = 0
        seen = set()
        for contact in connections:
            url = normalize_profile_url(contact.profile_url)
            if not url or url in seen or not self._filter.is_target(contact):
                continue
            seen.add(url)
            status = history.get(url)
            if status == STATUS_SENT:
                previously_sent += 1
            elif status == STATUS_EXISTING_CONVERSATION:
                previous_conversations += 1
            else:
                candidates.append(contact)

        if candidates:
            save_candidates(tg_id, candidates)
        return ScanResult(
            total_connections=len(connections),
            candidates=candidates,
            previously_sent=previously_sent,
            previous_conversations=previous_conversations,
        )

    def send_campaign(
            self,
            tg_id: int,
            candidates: list,
            template: str,
            stop_event: threading.Event,
            on_progress: Optional[Callable] = None,
            *,
            confirmed_limit: int | None = None,
    ) -> CampaignReport:
        report = CampaignReport()
        remaining = self.remaining_today(tg_id)
        confirmed = len(candidates) if confirmed_limit is None else confirmed_limit
        allowed = available_count(confirmed, remaining)

        def defer(count):
            if remaining <= confirmed:
                report.deferred_by_daily_limit = count
            else:
                report.deferred_by_confirmation = count

        if not candidates:
            return report
        if allowed == 0:
            defer(len(candidates))
            return report

        locators = self._locators_loader()

        with self._browser(tg_id) as driver:
            for position, contact in enumerate(candidates, start=1):
                if report.sent >= allowed:
                    defer(len(candidates) - position + 1)
                    break

                if stop_event.is_set():
                    report.stop_reason = STOP_BY_USER
                    report.unprocessed = len(candidates) - position + 1
                    break

                try:
                    status = self._deliver(driver, locators, tg_id, contact, template)
                except SessionBlockedError:
                    report.stop_reason = STOP_BLOCKED
                    report.unprocessed = len(candidates) - position + 1
                    break

                self._count(report, status)

                if on_progress:
                    on_progress(position, len(candidates), contact, status)

        return report

    @staticmethod
    def _count(report: CampaignReport, status: str) -> None:
        if status == STATUS_SENT:
            report.sent += 1
        elif status == STATUS_EXISTING_CONVERSATION:
            report.skipped_existing_conversation += 1
        elif status == STATUS_FAILED:
            report.check_errors += 1
        else:
            report.failed += 1

    @staticmethod
    def _deliver(driver, locators, tg_id: int, contact: Contact, template: str) -> str:
        try:
            sent = send_message(driver, locators, contact, render_message(template, contact))
        except ConversationCheckError:
            log(f"Пропущен {contact.profile_url}")
            record_outreach(tg_id, contact, STATUS_FAILED)
            return STATUS_FAILED
        except MessageSendError as error:
            log(f"Не отправлено {error}")
            record_outreach(tg_id, contact, STATUS_SEND_FAILED)
            return STATUS_SEND_FAILED

        if not sent:
            record_outreach(tg_id, contact, STATUS_EXISTING_CONVERSATION)
            return STATUS_EXISTING_CONVERSATION

        record_outreach(tg_id, contact, STATUS_SENT, verified=True)
        log(
            f"LinkedIn подтвердил отправку: {contact.profile_url}",
            flush=True,
        )
        return STATUS_SENT

    def _browser(self, tg_id: int, *, stop_event=None):
        if self._driver_factory is None:
            return self._sessions.tab(tg_id, stop_event=stop_event)
        return authenticated_browser(self._driver_factory, self._authenticate, tg_id)

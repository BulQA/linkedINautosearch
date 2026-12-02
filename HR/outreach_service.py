"""Оркестрация рассылки: найти HR-контакты и разослать им сообщения с лимитами."""

import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Optional

from HR.connections_parser import collect_connections
from core.driver_utils import init_driver
from HR.hr_filter import HrContactFilter
from core.linkedin_parser import ensure_authenticated
from vacancies.locators import load_locators
from HR.message_sender import MessageSendError, send_message
from HR.outreach_config import (
    DAILY_MESSAGE_LIMIT,
    MAX_DELAY_BETWEEN_MESSAGES,
    MIN_DELAY_BETWEEN_MESSAGES,
    ROLLING_WINDOW_SECONDS,
)
from HR.outreach_db import (
    STATUS_FAILED,
    STATUS_SENT,
    count_sent_since,
    record_outreach,
    was_contacted,
)
from HR.outreach_models import Contact, render_message
from core.page_guard import SessionBlockedError

STOP_BY_USER = "stopped_by_user"
STOP_BLOCKED = "session_blocked"


@dataclass(frozen=True)
class ScanResult:
    total_connections: int
    candidates: list


@dataclass
class CampaignReport:
    sent: int = 0
    failed: int = 0
    deferred_by_daily_limit: int = 0
    stop_reason: Optional[str] = None


class OutreachService:
    def __init__(
            self,
            hr_filter: HrContactFilter,
            driver_factory: Callable = init_driver,
            authenticate: Callable = ensure_authenticated,
            locators_loader: Callable = load_locators,
    ):
        self._filter = hr_filter
        self._driver_factory = driver_factory
        self._authenticate = authenticate
        self._locators_loader = locators_loader

    def remaining_today(self, tg_id: int) -> int:
        window_start = time.time() - ROLLING_WINDOW_SECONDS
        return max(0, DAILY_MESSAGE_LIMIT - count_sent_since(tg_id, window_start))

    def find_candidates(self, tg_id: int) -> ScanResult:
        with self._browser(tg_id) as driver:
            connections = collect_connections(driver)

        not_contacted_yet = [
            contact for contact in connections
            if self._filter.is_target(contact)
            and not was_contacted(tg_id, contact.profile_url)
        ]
        return ScanResult(len(connections), not_contacted_yet)

    def send_campaign(
            self,
            tg_id: int,
            candidates: list,
            template: str,
            stop_event: threading.Event,
            on_progress: Optional[Callable] = None,
    ) -> CampaignReport:
        report = CampaignReport()
        allowed = self.remaining_today(tg_id)
        batch = candidates[:allowed]
        report.deferred_by_daily_limit = len(candidates) - len(batch)

        if not batch:
            return report

        locators = self._locators_loader()

        with self._browser(tg_id) as driver:
            for position, contact in enumerate(batch, start=1):
                if stop_event.is_set():
                    report.stop_reason = STOP_BY_USER
                    break

                try:
                    status = self._deliver(driver, locators, tg_id, contact, template)
                except SessionBlockedError:
                    report.stop_reason = STOP_BLOCKED
                    break

                self._count(report, status)

                if on_progress:
                    on_progress(position, len(batch), contact)

                is_last = position == len(batch)
                if not is_last and self._interrupted_during_pause(stop_event):
                    report.stop_reason = STOP_BY_USER
                    break

        return report

    @staticmethod
    def _count(report: CampaignReport, status: str) -> None:
        if status == STATUS_SENT:
            report.sent += 1
        else:
            report.failed += 1

    @staticmethod
    def _interrupted_during_pause(stop_event: threading.Event) -> bool:
        pause = random.uniform(MIN_DELAY_BETWEEN_MESSAGES, MAX_DELAY_BETWEEN_MESSAGES)
        return stop_event.wait(pause)

    @staticmethod
    def _deliver(driver, locators, tg_id: int, contact: Contact, template: str) -> str:
        try:
            send_message(driver, locators, contact, render_message(template, contact))
        except MessageSendError as error:
            print(f"[OUTREACH] Не отправлено {contact.profile_url}: {error}")
            record_outreach(tg_id, contact, STATUS_FAILED)
            return STATUS_FAILED

        record_outreach(tg_id, contact, STATUS_SENT)
        return STATUS_SENT

    @contextmanager
    def _browser(self, tg_id: int):
        driver = self._driver_factory()
        try:
            self._authenticate(driver, tg_id)
            yield driver
        finally:
            try:
                driver.quit()
            except Exception as error:
                print(f"[OUTREACH] Ошибка закрытия драйвера: {error}")

"""Поиск получателей в сетях знакомых HR и проверка перед приглашением."""

import random
from collections import deque
from dataclasses import dataclass, field
from itertools import chain
from threading import Event

from selenium.common.exceptions import (
    ElementNotInteractableException, NoSuchElementException, StaleElementReferenceException, TimeoutException,
)

from core.browser_session import browser_sessions
from core.browser_tab import SearchStopped
from core.console import log
from core.driver_utils import authenticated_browser
from core.linkedin_parser import ensure_authenticated
from core.page_guard import SessionBlockedError, ensure_not_blocked
from HR.connections_parser import collect_connections
from HR.hr_filter import HrContactFilter
from HR.invitations.cache import Candidate, CandidateCache
from HR.invitations.cards import Member, profile_url
from HR.invitations.history import DAILY_INVITATION_LIMIT, confirm, history, reserve
from HR.invitations.linkedin import (
    InvitationLimitError, NextPageTimeout, Page, RecipientError, ResultsUnavailable, SearchError,
    connect_button, network_id, next_page, open_network, read_results, recheck_invitation, send_invitation,
)
from HR.outreach_db import get_network_sources
from HR.outreach_models import Contact


RECIPIENT_ERRORS = (
    RecipientError, ResultsUnavailable, ElementNotInteractableException,
    NoSuchElementException, StaleElementReferenceException, TimeoutException,
)


@dataclass
class SearchState:
    """Остаток поиска после предпросмотра. Элементы закрытого браузера не сохраняем."""
    pools: deque[deque[Contact]]
    excluded: set[str]
    known: set[str]
    cache: CandidateCache
    ready: deque[Candidate] = field(default_factory=deque)
    next_after: tuple[str, str] | None = None
    seen_pages: set[frozenset[str]] = field(default_factory=set)


@dataclass
class Scan:
    remaining: int
    networks: dict[str, Contact] = field(default_factory=dict)
    candidates: list[Candidate] = field(default_factory=list)
    pages: int = 0
    warning: str = ""
    profiles: int = 0
    search: SearchState | None = field(default=None, repr=False)
    cached: int = 0
    saved: int = 0

    def save_pending(self, selected):
        if not self.search:
            return
        self.saved = 0
        try:
            self.saved = self.search.cache.save(
                chain(selected, self.search.ready), self.networks, self.search.next_after,
            )
        except OSError as error:
            log(f"Не удалось сохранить кэш приглашений. {type(error).__name__}")

    @property
    def source(self) -> Contact | None:
        """Общий контакт, если просмотрели только одну сеть."""
        return next(iter(self.networks.values())) if len(self.networks) == 1 else None


@dataclass
class Report:
    sent: int = 0
    skipped: int = 0
    unconfirmed: list[Contact] = field(default_factory=list)
    replacements: int = 0
    stop_reason: str = ""

    @property
    def checked(self):
        return self.sent + self.skipped + len(self.unconfirmed)


def error_message(error: Exception) -> str:
    if isinstance(error, SessionBlockedError):
        return "LinkedIn запросил проверку входа. Подтвердите вход вручную."
    if isinstance(error, InvitationLimitError):
        return "LinkedIn ограничил отправку приглашений."
    if isinstance(error, SearchError):
        return str(error)
    return "Не удалось завершить операцию. Проверьте подключение LinkedIn."


def _recipient_reason(error: Exception) -> str:
    # Наши ошибки описывают этап. В тексте ошибок Selenium могут оказаться данные профиля.
    return str(error) if isinstance(error, SearchError) else type(error).__name__


class InvitationService:
    def __init__(self, hr_filter: HrContactFilter, driver_factory=None, authenticate=ensure_authenticated,
                 *, sessions=browser_sessions):
        self._filter = hr_filter
        self._sessions = sessions
        self._driver_factory = driver_factory
        self._authenticate = authenticate

    def _browser(self, tg_id: int, *, stop_event=None):
        if self._driver_factory is None:
            return self._sessions.tab(tg_id, stop_event=stop_event)
        return authenticated_browser(self._driver_factory, self._authenticate, tg_id)

    @staticmethod
    def remaining_today(tg_id: int) -> int:
        return history(tg_id)[1]

    def _select_sources(self, *groups):
        """Перемешиваем очередь и резерв отдельно, один профиль проверяем один раз."""
        known = set()
        pools = deque()
        for contacts in groups:
            eligible = {}
            group_urls = set()
            for contact in contacts:
                url = profile_url(contact.profile_url).casefold()
                if not url or url in known:
                    continue
                group_urls.add(url)
                if self._filter.has_hr_title(contact.headline):
                    eligible.setdefault(url, contact)
            known.update(group_urls)
            if eligible:
                pools.append(deque(random.sample(list(eligible.values()), len(eligible))))
        return pools, known

    @staticmethod
    def _networks(driver, stop, scan, progress):
        state = scan.search
        if state.next_after and not stop.is_set():
            scope, url = state.next_after
            if not scope or network_id(url) != scope or scope not in scan.networks:
                raise SearchError("Не удалось подтвердить владельца списка контактов.")
            driver.get(url)
            try:
                previous = read_results(driver, scope)
            except ResultsUnavailable:
                state.next_after = None
                scan.warning = "Не удалось продолжить поиск в предыдущей сети."
            else:
                yield scope, previous
        while state.pools:
            sources = state.pools[0]
            while sources:
                if stop.is_set():
                    return
                source = sources.popleft()
                scan.profiles += 1
                try:
                    page = open_network(driver, source)
                except ResultsUnavailable:
                    page = None
                if stop.is_set():
                    return
                if page is None:
                    progress()
                    continue
                scope = network_id(page.url)
                if not scope:
                    raise SearchError("Не удалось подтвердить владельца списка контактов.")
                if scope in scan.networks:
                    continue
                scan.networks[scope] = source
                state.seen_pages.clear()
                yield scope, page
            state.pools.popleft()
            # История нужна только при отсутствии доступных сетей в очереди.
            if scan.networks:
                state.pools.clear()
                return
        if not stop.is_set() and not scan.networks:
            raise SearchError("У сохранённых HR список контактов недоступен.")

    @staticmethod
    def _pages(driver, page: Page, scope: str, stop: Event, scan: Scan):
        state = scan.search
        while not stop.is_set():
            if network_id(page.url) != scope:
                raise SearchError("LinkedIn открыл список контактов другого человека.")
            # При возобновлении последняя прочитанная страница нужна только для кнопки «Далее».
            if not state.next_after:
                key = frozenset(page.result_ids)
                if key in state.seen_pages:
                    scan.warning = "LinkedIn повторно показал уже проверенную страницу."
                    return
                state.seen_pages.add(key)
                scan.pages += 1
                state.next_after = (scope, page.url) if page.next_button else None
                yield page
            if stop.is_set():
                return
            state.next_after = None
            if not page.next_button:
                return
            try:
                following = next_page(driver, page)
            except NextPageTimeout as error:
                scan.warning = str(error)
                log(f"Проверено страниц: {scan.pages}. {scan.warning}")
                return
            if stop.is_set():
                state.next_after = (scope, page.url)
                return
            page = following

    def _remember(self, state: SearchState, member: Member) -> bool:
        url = member.contact.profile_url.casefold()
        if member.member_id in state.excluded or member.result_id in state.excluded or url in state.known:
            return False
        if not self._filter.has_hr_title(member.contact.headline):
            return False
        state.excluded.add(member.member_id)
        if member.result_id:
            state.excluded.add(member.result_id)
        if url:
            state.known.add(url)
        return True

    def _restore(self, scan: Scan, target: int):
        state = scan.search
        saved = state.cache.load()
        for candidate in saved.candidates:
            if not self._remember(state, candidate.member):
                continue
            scan.networks[candidate.scope] = saved.networks[candidate.scope]
            state.ready.append(candidate)
        scan.cached = min(target, len(state.ready))
        if saved.next_after and saved.next_after[0] in scan.networks:
            state.next_after = saved.next_after
        # Не открываем заново профили, от которых уже есть результаты.
        visited = {profile_url(c.profile_url).casefold() for c in scan.networks.values()}
        if visited:
            for group in state.pools:
                remaining = [c for c in group if profile_url(c.profile_url).casefold() not in visited]
                group.clear()
                group.extend(remaining)
            state.pools = deque(group for group in state.pools if group)

    def _collect(self, driver, scan, stop, target, progress):
        state = scan.search
        for scope, first in self._networks(driver, stop, scan, progress):
            for page in self._pages(driver, first, scope, stop, scan):
                # Сохраняем и остальные подходящие карточки этой страницы для возможной замены.
                for card in page.cards:
                    if connect_button(page, card.member) is None:
                        continue
                    if self._remember(state, card.member):
                        state.ready.append(Candidate(card.member, page.url, scope))
                if len(state.ready) >= target:
                    return
                progress()

    def find_candidates(
        self, tg_id: int, stop: Event, *, requested: int = DAILY_INVITATION_LIMIT,
        load_contacts: bool = False, on_progress=None,
    ) -> Scan:
        if type(requested) is not int or not 1 <= requested <= DAILY_INVITATION_LIMIT:
            raise ValueError("Количество приглашений вне допустимого диапазона.")
        excluded, remaining = history(tg_id)
        scan = Scan(remaining)
        target = min(remaining, requested)
        if not target or stop.is_set():
            return scan

        def progress():
            if on_progress:
                on_progress(scan.pages, len(scan.search.ready), target, scan.profiles)

        pools, known = self._select_sources(*get_network_sources(tg_id)) if not load_contacts else (deque(), set())
        state = scan.search = SearchState(pools, excluded, known, CandidateCache(tg_id))
        self._restore(scan, target)
        try:
            if len(state.ready) < target and (load_contacts or state.next_after or any(state.pools)):
                with self._browser(tg_id, stop_event=stop) as driver:
                    if load_contacts:
                        connections = collect_connections(driver, stop_event=stop)
                        if stop.is_set():
                            return scan
                        state.pools, state.known = self._select_sources(connections)
                        if not state.pools:
                            raise SearchError("В ваших контактах не нашёл HR с доступной ссылкой на профиль.")
                    self._collect(driver, scan, stop, target, progress)
            for _ in range(min(target, len(state.ready))):
                scan.candidates.append(state.ready.popleft())
        except SearchStopped:
            return scan
        finally:
            scan.save_pending(scan.candidates)
        return scan

    @staticmethod
    def _invite(driver, tg_id, page, member, stop, report):
        button = connect_button(page, member)
        record_id = None if button is None else reserve(tg_id, member.member_id)
        if record_id is None:
            report.skipped += 1
            return False

        # При обрыве связи после клика сохраняем попытку и не приглашаем этого HR повторно.
        report.unconfirmed.append(member.contact)
        try:
            delivered = send_invitation(driver, page, member, button, stop=stop)
        except RECIPIENT_ERRORS as error:
            log(f"Не удалось подтвердить приглашение с первого раза. {_recipient_reason(error)}")
            delivered = False
        if not delivered and not stop.is_set():
            try:
                delivered = recheck_invitation(driver, page, member)
            except RECIPIENT_ERRORS as error:
                ensure_not_blocked(driver)
                log(f"Повторная проверка приглашения не удалась. {_recipient_reason(error)}")
        if not delivered:
            return False
        confirm(record_id)
        report.unconfirmed.pop()
        report.sent += 1
        return True

    def _replacement(self, driver, scan, stop, progress):
        if scan is None or scan.search is None:
            return None
        if not scan.search.ready:
            self._collect(driver, scan, stop, 1, progress)
        if stop.is_set() or not scan.search.ready:
            return None
        return scan.search.ready[0]

    def send(
        self, tg_id: int, candidates: list[Candidate], stop: Event, on_progress, *, scan: Scan | None = None,
    ) -> Report:
        report = Report()
        if not candidates or stop.is_set():
            return report
        target = len(candidates)
        selected = deque(candidates)
        current_page = None

        def progress():
            on_progress(report.checked, target, report)

        try:
            with self._browser(tg_id) as driver:
                while report.sent < target and not stop.is_set():
                    if not self.remaining_today(tg_id):
                        report.stop_reason = "Лимит приглашений за 24 часа исчерпан."
                        break
                    replacement = not selected
                    if replacement:
                        candidate = self._replacement(driver, scan, stop, progress)
                        if candidate is None:
                            break
                        if driver.current_url != current_page:
                            current_page = None
                    else:
                        candidate = selected[0]
                    if not candidate.scope or network_id(candidate.page_url) != candidate.scope:
                        raise SearchError("Не удалось подтвердить принадлежность списка выбранному HR.")
                    try:
                        if candidate.page_url != current_page:
                            driver.get(candidate.page_url)
                            current_page = candidate.page_url
                        page = read_results(driver, candidate.scope)
                    except RECIPIENT_ERRORS as error:
                        ensure_not_blocked(driver)
                        if stop.is_set():
                            break
                        report.skipped += 1
                        current_page = None
                        log(f"Перехожу к следующему HR. {_recipient_reason(error)}")
                    else:
                        if stop.is_set():
                            break
                        delivered = self._invite(driver, tg_id, page, candidate.member, stop, report)
                        if not delivered:
                            current_page = None
                        elif replacement:
                            report.replacements += 1
                    # При остановке до проверки карточки она остаётся первой в очереди.
                    (scan.search.ready if replacement else selected).popleft()
                    progress()
        except Exception as error:
            report.stop_reason = error_message(error)
            log(f"Приглашения остановлены: {type(error).__name__} — {report.stop_reason}")
        finally:
            if scan:
                scan.save_pending(selected)
        return report

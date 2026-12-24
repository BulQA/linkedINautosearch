"""Реальный Chrome, все URL перехватываются Playwright до первого перехода."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from core import browser_session, db, linkedin_parser, locator_watchdog
from core.browser_tab import SearchStopped
from core.playwright_auth import authenticate
from HR import connections_parser, message_sender, outreach_db
from HR.hr_filter import HrContactFilter, load_filter_config
from HR.invitations import cache, history
from HR.invitations.service import InvitationService
from HR.outreach_models import Contact
from HR.outreach_service import OutreachService
from vacancies.live_jobs import LiveSessionManager
from vacancies.locators import DEFAULT_LOCATORS


FIXTURES = Path(__file__).parent / "fixtures"
ORIGIN = "https://www.linkedin.com"
JOBS = ORIGIN + "/jobs/search/"
CARD = """<main><div componentkey="job-card-component-ref-101">
    <div><p>QA Engineer</p><p>Studio</p><p>Tbilisi</p></div>
</div></main>"""


@pytest.fixture
def chrome(pytestconfig, monkeypatch):
    if not pytestconfig.getoption("--real-chrome"):
        pytest.skip("Добавьте --real-chrome для тестов Playwright.")
    manager = browser_session.BrowserSessionManager(headless=True, action_interval=0)
    network = (FIXTURES / "network.html").read_text(encoding="utf-8")
    compose = (FIXTURES / "compose.html").read_text(encoding="utf-8")
    logins = []
    requests = []
    # Требуем, чтобы два запроса были в полёте одновременно.
    jobs_pending, people_pending = asyncio.Event(), asyncio.Event()

    async def route_request(route):
        path = urlsplit(route.request.url).path
        requests.append((path, route.request.frame.page))
        if path == "/feed/":
            body = "<title>Feed</title>"
        elif path.startswith("/jobs/"):
            jobs_pending.set()
            await asyncio.wait_for(people_pending.wait(), 8)
            body = CARD
        elif path.startswith(("/in/", "/search/", "/mynetwork/")):
            people_pending.set()
            await asyncio.wait_for(jobs_pending.wait(), 8)
            body = network + "<script>window.useShadow = true; render(location.pathname + location.search)</script>"
        elif path.startswith("/messaging/"):
            body = compose
        else:
            return await route.abort()
        await route.fulfill(content_type="text/html; charset=utf-8", body=body)

    async def local_auth(page, site):
        logins.append(site["login"])
        await page.context.route("**/*", route_request)
        await authenticate(page, site)

    def account(tg_id, _):
        return {"login": f"user-{tg_id}", "is_linked": True,
                "cookies": [{"name": "li_at", "value": str(tg_id), "domain": ".linkedin.com"}]}

    monkeypatch.setattr(browser_session, "authenticate", local_auth)
    monkeypatch.setattr(db, "get_site", account)
    monkeypatch.setattr(cache, "get_site", account)
    monkeypatch.setattr(db, "update_cookies", Mock())
    monkeypatch.setattr(connections_parser, "random_sleep", lambda *_: None)
    monkeypatch.setattr(linkedin_parser, "random_sleep", lambda *_: None)
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    with TinyDB(storage=MemoryStorage) as memory:
        monkeypatch.setattr(history, "invitation_log", memory.table("invitations"))
        monkeypatch.setattr(cache, "cache_table", memory.table("cache"))
        monkeypatch.setattr(outreach_db, "outreach_table", memory.table("outreach"))
        try:
            yield manager, logins, requests
        finally:
            manager.close()


def test_searches_overlap_in_one_authenticated_context(chrome, monkeypatch):
    manager, logins, requests = chrome
    hr_filter = HrContactFilter(load_filter_config())
    invitations = InvitationService(hr_filter, sessions=manager)
    outreach = OutreachService(hr_filter, sessions=manager)
    monkeypatch.setattr(locator_watchdog, "_last_check_ts", 0)
    monkeypatch.setattr(locator_watchdog, "get_test_search_url", lambda: JOBS)
    monkeypatch.setattr(linkedin_parser, "generate_search_urls", lambda: [
        dict(url=JOBS, position="QA", region="GE", tpr="r3600"),
    ])
    allow_finish = threading.Event()
    barrier = threading.Barrier(3, timeout=10)

    def jobs():
        barrier.wait()
        with manager.tab(42) as tab:
            assert locator_watchdog.check_and_fix_locators(tab)
            assert allow_finish.wait(15)
            result = linkedin_parser.run_linkedin_job_search(42, LiveSessionManager(), tab=tab)
            return result["items"]

    def people():
        barrier.wait()
        return invitations.find_candidates(42, threading.Event(), requested=2, load_contacts=True)

    def connections():
        barrier.wait()
        return outreach.find_candidates(42)

    with ThreadPoolExecutor(max_workers=3) as pool:
        vacancies, network, existing = [pool.submit(work) for work in (jobs, people, connections)]
        try:
            assert existing.result(timeout=20).total_connections == 2
            scan = network.result(timeout=20)
            assert [r.member.member_id for r in scan.candidates] == ["2", "5"]
            assert logins == ["user-42"]
            pages = {p for _, p in requests}
            assert len(pages) == 3
            assert len({p.context for p in pages}) == 1
            assert not vacancies.done()
            db.update_cookies.assert_not_called()
        finally:
            allow_finish.set()
        assert [item["job_id"] for item in vacancies.result(timeout=15)] == ["101"]
    assert len([p for path, p in requests if path == "/jobs/search/"]) == 1
    db.update_cookies.assert_called_once()
    assert not manager._sessions and manager._browser is None

    # Кнопки локального диалога живут в Shadow DOM.
    report = invitations.send(42, scan.candidates, threading.Event(), lambda *_: None, scan=scan)
    assert report.sent == 2 and not report.unconfirmed


def test_failure_and_reopen_are_local_to_one_tab(chrome):
    manager, logins, _ = chrome
    with manager.tab(1) as first:
        first.execute_script("window.marker = 'original'")
        with pytest.raises(ValueError):
            with manager.tab(1) as second:
                assert second.page.context is first.page.context
                second.reopen()
                assert second.page is not first.page
                raise ValueError("test")
        with manager.tab(2) as other:
            assert other.page.context is not first.page.context
            assert other.page.context.browser is first.page.context.browser
            assert other.call(other.page.context.cookies, ORIGIN)[0]["value"] == "2"
        assert first.execute_script("return window.marker") == "original"
        assert first.call(first.page.context.cookies, ORIGIN)[0]["value"] == "1"
        assert first.execute_script("return document.cookie") == ""
    assert logins == ["user-1", "user-2"]


def test_stop_closes_only_the_slow_tab(chrome):
    manager, logins, _ = chrome
    stop, loading = threading.Event(), threading.Event()

    async def hang(route):
        loading.set()
        await route.request.frame.page.wait_for_event("close", timeout=5000)

    def wait_for_page():
        with manager.tab(42, stop_event=stop) as tab:
            tab.call(tab.page.route, "**/slow", hang)
            tab.get(ORIGIN + "/slow")

    with manager.tab(42) as jobs, ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(wait_for_page)
        assert loading.wait(5)
        stop.set()
        with pytest.raises(SearchStopped):
            waiting.result(timeout=3)
        assert jobs.title == "Feed"
        assert logins == ["user-42"]


def test_unlink_closes_all_tabs_but_only_for_the_selected_account(chrome):
    manager, _, _ = chrome
    with manager.tab(42) as jobs, manager.tab(42) as contacts, manager.tab(17) as other:
        manager.disconnect(42)
        assert jobs.page.is_closed() and contacts.page.is_closed()
        assert other.title == "Feed"
    db.update_cookies.assert_called_once()
    assert db.update_cookies.call_args.args[0] == 17


def test_local_message_composer(chrome, monkeypatch):
    manager, _, _ = chrome
    monkeypatch.setattr(message_sender, "COMPOSE_URL", ORIGIN + "/messaging/compose/?campaign")
    contact = Contact("First Example", ORIGIN + "/in/first-example")
    with manager.tab(42) as tab:
        assert message_sender.send_message(tab, DEFAULT_LOCATORS, contact, "Hi First")
        assert tab.execute_script("return JSON.parse(sessionStorage.campaign)") == [
            "open", "select First Example", "send Hi First",
        ]

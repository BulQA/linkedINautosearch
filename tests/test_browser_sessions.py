import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error

from core import browser_session, db, playwright_auth
from core.browser_tab import SearchStopped
from core.page_guard import SessionBlockedError


@pytest.fixture
def sessions(monkeypatch):
    manager = browser_session.BrowserSessionManager(action_interval=0)
    site = {"is_linked": True, "login": "test@example.org", "cookies": []}
    monkeypatch.setattr(db, "get_site", lambda *_: site.copy())
    monkeypatch.setattr(db, "update_cookies", Mock())
    monkeypatch.setattr(browser_session, "authenticate", AsyncMock())

    def context(**options):
        ctx = Mock(close=AsyncMock(), cookies=AsyncMock(return_value=[{"name": "li_at", "value": "fake"}]))
        ctx.new_page = AsyncMock(side_effect=lambda: Mock(
            context=ctx, close=AsyncMock(), is_closed=Mock(return_value=False),
        ))
        return ctx

    browser = Mock(is_connected=Mock(return_value=True), close=AsyncMock(),
                   new_context=AsyncMock(side_effect=context))
    playwright = Mock(stop=AsyncMock())
    playwright.chromium.launch = AsyncMock(return_value=browser)
    monkeypatch.setattr(browser_session, "async_playwright", lambda: Mock(start=AsyncMock(return_value=playwright)))
    try:
        yield manager, browser, site
    finally:
        manager.close()


def test_cancelling_waiter_does_not_cancel_shared_login(sessions):
    manager, browser, _ = sessions
    login, resume, stop = threading.Event(), threading.Event(), threading.Event()

    async def hold_login(page, site):
        login.set()
        assert await asyncio.to_thread(resume.wait, 5)

    def search(event=None):
        with manager.tab(42, stop_event=event) as tab:
            return tab.page

    async def two_waiters():
        async with asyncio.timeout(3):
            while manager._sessions[42].users != 2:
                await asyncio.sleep(0.01)

    browser_session.authenticate.side_effect = hold_login
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(search, stop)
        assert login.wait(3)
        second = workers.submit(search)
        try:
            manager._run(two_waiters)
            stop.set()
            with pytest.raises(SearchStopped):
                first.result(timeout=2)
            browser.close.assert_not_awaited()
        finally:
            resume.set()
        page = second.result(timeout=3)
    page.close.assert_awaited_once()
    browser_session.authenticate.assert_awaited_once()
    browser.new_context.assert_awaited_once()
    browser.close.assert_awaited_once()
    assert not manager._sessions


def test_invalid_login_releases_context_without_storing_or_retrying(sessions):
    manager, browser, _ = sessions
    browser_session.authenticate.side_effect = SessionBlockedError("challenge")
    with pytest.raises(SessionBlockedError):
        with manager.tab(42):
            pytest.fail("Неавторизованная вкладка выдана поиску")
    browser_session.authenticate.assert_awaited_once()
    browser_session.authenticate.call_args.args[0].context.close.assert_awaited_once()
    browser.close.assert_awaited_once()
    db.update_cookies.assert_not_called()
    assert not manager._sessions


def test_rejected_tab_creation_retries_before_work_only(sessions):
    manager, browser, _ = sessions
    factory = browser.new_context.side_effect
    browser.new_context.side_effect = [Error("lost"), factory()]
    with pytest.raises(RuntimeError, match="operation"):
        with manager.tab(42):
            raise RuntimeError("operation")
    assert browser.new_context.await_count == 2
    browser_session.authenticate.assert_awaited_once()
    assert not manager._sessions


def test_changed_linkedin_account_does_not_receive_old_cookies(sessions):
    manager, _, site = sessions
    with manager.tab(42):
        site["login"] = "new@example.org"
    db.update_cookies.assert_not_called()


def test_account_change_during_login_does_not_dispatch_work(sessions):
    manager, _, site = sessions

    async def change_account(*_):
        site["login"] = "new@example.org"

    browser_session.authenticate.side_effect = change_account
    with pytest.raises(SessionBlockedError):
        with manager.tab(42):
            pytest.fail("Вкладка от старого аккаунта")
    assert not manager._sessions


def test_shutdown_closes_active_tabs_and_is_idempotent(sessions):
    manager, browser, _ = sessions
    with manager.tab(42) as tab:
        manager.close()
        manager.close()
        tab.page.context.close.assert_awaited_once()
        assert not manager._thread.is_alive()
    browser.close.assert_awaited_once()
    with pytest.raises(RuntimeError):
        with manager.tab(42):
            pytest.fail("Браузер перезапущен после остановки")


def test_import_skips_foreign_domains_and_preserves_expiration():
    saved = {"name": "li_at", "value": "test", "domain": ".linkedin.com", "expiry": "2050000000"}
    cookie, session = playwright_auth.import_cookies([
        dict(saved, domain="notlinkedin.com"), dict(saved, domain="linkedin.com.example.org"),
        saved, {"name": "JSESSIONID", "value": "test", "expires": -1},
    ])
    assert cookie["expires"] == 2050000000 and "expiry" not in cookie
    assert "expires" not in session and session["domain"] == ".linkedin.com"
    assert "expires" not in saved


@pytest.mark.parametrize("url", ["https://example.org/login", "https://www.linkedin.com/checkpoint/challenge/"])
def test_unsafe_redirect_never_starts_password_login(url):
    page = Mock(url=url, goto=AsyncMock())
    page.context.add_cookies = AsyncMock()
    site = {"login": "test", "password": "example", "cookies": [{"name": "li_at", "value": "old"}]}
    with pytest.raises(SessionBlockedError):
        asyncio.run(playwright_auth.authenticate(page, site))
    page.locator.assert_not_called()
    page.goto.assert_awaited_once()

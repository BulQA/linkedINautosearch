"""Один цикл Playwright для синхронных рабочих потоков Telegram."""

import asyncio
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field

from playwright.async_api import BrowserContext, Error, Page, async_playwright

from core import db
from core.browser_tab import PlaywrightTab, SearchStopped
from core.console import log
from core.page_guard import SessionBlockedError
from core.playwright_auth import FEED, authenticate, has_session


@dataclass
class _Session:
    login: str
    ready: asyncio.Task | None = None
    context: BrowserContext | None = None
    first_page: Page | None = None
    users: int = 0
    next_action: float = 0
    pacing: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def wait_turn(self, interval):
        # Ограничиваем частоту начала переходов и кликов, не время загрузки страниц.
        async with self.pacing:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self.next_action - loop.time()))
            self.next_action = loop.time() + interval


def _save_cookies(tg_id, login, cookies):
    if not has_session(cookies):
        return
    with db.db_lock:
        site = db.get_site(tg_id, "linkedin")
        if site and site["is_linked"] and site["login"] == login:
            db.update_cookies(tg_id, "linkedin", cookies)


class BrowserSessionManager:
    """Сессия живёт от первого запроса вкладки до освобождения последней."""

    def __init__(self, *, headless=False, action_interval=1.0):
        self._headless = headless
        self._interval = action_interval
        self._guard = threading.Lock()
        self._thread = None
        self._closed = False
        self._playwright = None
        self._browser = None
        self._sessions = {}

    def _run(self, fn, *args):
        # Блокируется только вызывающий рабочий поток. Все Page и ElementHandle
        # создаются и используются на одном и том же asyncio loop.
        with self._guard:
            if self._closed:
                raise RuntimeError("Менеджер браузера остановлен.")
            if self._thread is None:
                started = threading.Event()
                self._thread = threading.Thread(
                    target=lambda: asyncio.run(self._serve(started)), name="playwright", daemon=True,
                )
                self._thread.start()
                started.wait()
            future = asyncio.run_coroutine_threadsafe(fn(*args), self._loop)
        return future.result()

    async def _serve(self, started):
        self._loop = asyncio.get_running_loop()
        self._shutdown = asyncio.Event()
        self._launch_lock = asyncio.Lock()
        started.set()
        await self._shutdown.wait()
        try:
            for key in list(self._sessions):
                await self._invalidate(key)
            await self._close_if_idle()
        finally:
            if self._playwright is not None:
                await self._playwright.stop()

    def close(self):
        with self._guard:
            if self._closed:
                return
            self._closed = True
            if self._thread is None:
                return
            self._loop.call_soon_threadsafe(self._shutdown.set)
        self._thread.join()

    async def _get_browser(self):
        async with self._launch_lock:
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            if self._browser is None or not self._browser.is_connected():
                self._browser = await self._playwright.chromium.launch(channel="chrome", headless=self._headless)
            return self._browser

    async def _close_if_idle(self):
        async with self._launch_lock:
            if not self._sessions and self._browser is not None:
                browser, self._browser = self._browser, None
                with suppress(Error):
                    await browser.close()

    async def _start_session(self, session, site):
        # Повторный запуск допустим только до начала работы с аккаунтом.
        for attempt in range(2):
            try:
                browser = await self._get_browser()
                context = await browser.new_context(viewport={"width": 1387, "height": 882})
                session.context = context
                context.set_default_timeout(10_000)
                context.set_default_navigation_timeout(30_000)
                session.first_page = await context.new_page()
                break
            except Error as error:
                if session.context:
                    with suppress(Error):
                        await session.context.close()
                if attempt:
                    raise RuntimeError("Не удалось запустить Google Chrome через Playwright.") from error
        try:
            await authenticate(session.first_page, site)
        except Error as error:
            raise RuntimeError("Не удалось загрузить страницу входа LinkedIn.") from error

    async def _open(self, key, credentials=None, stop_event=None):
        if stop_event and stop_event.is_set():
            raise SearchStopped
        site = credentials or await asyncio.to_thread(db.get_site, key, "linkedin")
        if not site or (credentials is None and not site.get("is_linked")):
            raise SessionBlockedError("Сначала подключите LinkedIn.")
        session = self._sessions.get(key)
        if session and (session.login != site["login"] or
                        (session.ready.done() and self._browser and not self._browser.is_connected())):
            await self._invalidate(key)
            session = self._sessions.get(key)
        if session is None:
            session = self._sessions[key] = _Session(site["login"])
            session.ready = asyncio.create_task(self._start_session(session, site))
        session.users += 1
        try:
            # Одновременный старт двух поисков ждёт одной и той же авторизации.
            while stop_event and not session.ready.done():
                if stop_event.is_set():
                    raise SearchStopped
                await asyncio.wait([session.ready], timeout=0.2)
            await asyncio.shield(session.ready)
            if stop_event and stop_event.is_set():
                raise SearchStopped
            if credentials is None:
                site = await asyncio.to_thread(db.get_site, key, "linkedin")
                if not site or not site.get("is_linked"):
                    raise SessionBlockedError("Аккаунт LinkedIn отключён.")
            if session.login != site["login"] or self._sessions.get(key) is not session:
                raise SessionBlockedError("Аккаунт LinkedIn изменился.")
            page, session.first_page = session.first_page, None
            if page is None or page.is_closed():
                page = await session.context.new_page()
            return session, page
        except BaseException:
            await self._release(key, session, None)
            raise

    async def _release(self, key, session, page):
        if page is not None:
            with suppress(Error):
                await page.close()
        if (page is not None and session.users == 1 and self._sessions.get(key) is session
                and isinstance(key, int)):
            try:
                cookies = await session.context.cookies(FEED)
                await asyncio.to_thread(_save_cookies, key, session.login, cookies)
            except Exception as error:
                log(f"Не удалось сохранить сессию LinkedIn. {type(error).__name__}")
        session.users -= 1
        if session.users == 0 and self._sessions.get(key) is session:
            await self._invalidate(key)

    async def _invalidate(self, key):
        session = self._sessions.pop(key, None)
        if session is None:
            return
        if not session.ready.done():
            session.ready.cancel()
            await asyncio.gather(session.ready, return_exceptions=True)
        if session.context is not None:
            with suppress(Error):
                await session.context.close()
        await self._close_if_idle()

    def disconnect(self, tg_id):
        """Отзыв доступа при удалении привязки в Telegram."""
        self._run(self._invalidate, tg_id)

    @contextmanager
    def tab(self, tg_id, *, stop_event=None):
        session, page = self._run(self._open, tg_id, None, stop_event)
        tab = PlaywrightTab(self._run, page, lambda: session.wait_turn(self._interval), stop_event)
        try:
            yield tab
        finally:
            if not self._closed:
                self._run(self._release, tg_id, session, tab.page)

    def auth_site(self, login, password):
        """Первая привязка всегда выполняется в отдельном чистом контексте."""
        key = object()
        try:
            session, page = self._run(self._open, key, {"login": login, "password": password})
        except SessionBlockedError:
            return False, []
        try:
            cookies = self._run(session.context.cookies, FEED)
            return has_session(cookies), cookies
        finally:
            self._run(self._release, key, session, page)


browser_sessions = BrowserSessionManager()

"""Доступ существующих синхронных парсеров к одной вкладке Playwright Async."""

import asyncio
import json

from playwright.async_api import Error, Page, TimeoutError as PlaywrightTimeout
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys


class SearchStopped(Exception):
    """Остановлен только текущий поиск. Другие вкладки могут продолжать работу."""


def _selector(by, value):
    if by == By.XPATH:
        return "xpath=" + value
    if by in (By.CSS_SELECTOR, By.TAG_NAME):
        return "css=" + value
    raise ValueError(f"Неизвестный способ поиска элемента: {by}")


class _Scope:
    def find_elements(self, by, value):
        return self.parent.call(self._find, _selector(by, value))

    def find_element(self, by, value):
        matches = self.find_elements(by, value)
        if not matches:
            raise NoSuchElementException(value)
        return matches[0]

    async def _find(self, selector):
        handles = await self._root.query_selector_all(selector)
        return [_Element(self.parent, handle) for handle in handles]


class _Element(_Scope):
    """Фиксируем конкретный узел, чтобы после перерисовки не выбрать другого HR."""

    def __init__(self, tab, handle):
        self.parent = tab
        self._root = handle

    def _evaluate(self, expression, arg=None):
        return self.parent.call(self._root.evaluate, expression, arg)

    @property
    def tag_name(self):
        return self._evaluate("el => el.localName")

    @property
    def text(self):
        return self.parent.call(self._root.inner_text)

    def is_displayed(self):
        return self.parent.call(self._root.is_visible)

    def is_enabled(self):
        return self.parent.call(self._root.is_enabled)

    def get_dom_attribute(self, name):
        return self.parent.call(self._root.get_attribute, name)

    def get_attribute(self, name):
        return self._evaluate("(el, name) => name === 'href' ? el.href : el.getAttribute(name)", name)

    def get_property(self, name):
        return self._evaluate("(el, name) => el[name]", name)

    def click(self):
        self.parent.call(self.parent.wait_turn)
        self.parent.call(self._root.click)

    def clear(self):
        self.parent.call(self._root.fill, "")

    def send_keys(self, *keys):
        if keys == (Keys.SHIFT, Keys.ENTER):
            self.parent.call(self._root.press, "Shift+Enter")
        elif keys == (Keys.ENTER,):
            self.parent.call(self._root.press, "Enter")
        else:
            async def insert():
                await self._root.focus()
                await self.parent.page.keyboard.insert_text("".join(keys))

            self.parent.call(insert)


def _script(body):
    return "args => (function() {\n" + body + "\n}).apply(null, args)"


class PlaywrightTab(_Scope):
    """Не переключает фокус и не владеет браузером или cookies."""

    def __init__(self, run, page: Page, wait_turn, stop_event=None):
        self._run = run
        self.page = page
        self._wait_turn = wait_turn
        self._stop = stop_event
        self._controls = None

    @property
    def parent(self):
        return self

    @property
    def _root(self):
        return self.page

    def call(self, fn, *args):
        if self._stop and self._stop.is_set():
            raise SearchStopped
        try:
            return self._run(fn, *args)
        except PlaywrightTimeout as error:
            raise TimeoutException("Страница LinkedIn не ответила вовремя.") from error
        except Error as error:
            if "not attached" in str(error) or "Execution context was destroyed" in str(error):
                raise StaleElementReferenceException("Страница обновилась.") from error
            raise RuntimeError("Ошибка при работе с вкладкой LinkedIn.") from error

    async def wait_turn(self):
        await self._wait_turn()
        if self._stop and self._stop.is_set():
            raise SearchStopped

    async def _navigate(self, url):
        await self.wait_turn()
        self._controls = None
        load = asyncio.create_task(self.page.goto(url, wait_until="domcontentloaded"))
        while self._stop and not load.done():
            if self._stop.is_set():
                await self.page.close()
                await asyncio.gather(load, return_exceptions=True)
                raise SearchStopped
            await asyncio.wait([load], timeout=0.2)
        await load

    def get(self, url):
        self.call(self._navigate, url)

    async def _reopen(self):
        old = self.page
        self.page = await old.context.new_page()
        self._controls = None
        await old.close()

    def reopen(self):
        self.call(self._reopen)

    @property
    def current_url(self):
        async def read_url():
            return self.page.url

        return self.call(read_url)

    @property
    def title(self):
        return self.call(self.page.title)

    @property
    def page_source(self):
        return self.call(self.page.content)

    def save_screenshot(self, path):
        async def save():
            await self.page.screenshot(path=path)

        self.call(save)

    def get_log(self, kind):
        async def read_console():
            return [{"level": "SEVERE" if msg.type == "error" else msg.type, "message": msg.text}
                    for msg in await self.page.console_messages()]

        return self.call(read_console)

    def execute_script(self, script, *args):
        values = [arg._root if isinstance(arg, _Element) else arg for arg in args]
        return self.call(self.page.evaluate, _script(script), values)

    def find_editor(self, script, root):
        async def find():
            handle = await self.page.evaluate_handle(_script(script), [root._root if root else None])
            if handle.as_element():
                return _Element(self, handle.as_element())
            await handle.dispose()

        return self.call(find)

    def read_controls(self, script):
        """Сохраняем ссылки на кнопки из одного снимка DOM, включая Shadow DOM."""
        async def snapshot():
            if self._controls is not None:
                await self._controls.dispose()
            self._controls = await self.page.evaluate_handle("""() => {
                const nodes = [];
                const result = (function() {""" + script + """})();
                const data = JSON.stringify(result, (_, value) =>
                    value instanceof Element ? {nodeIndex: nodes.push(value) - 1} : value);
                return {data, nodes};
            }""")
            data = await self._controls.evaluate("snapshot => snapshot.data")
            return json.loads(data, object_hook=lambda row: (
                _Button(self, self._controls, row["nodeIndex"]) if "nodeIndex" in row else row
            ))

        return self.call(snapshot)


class _Button:
    def __init__(self, tab, snapshot, index):
        self._tab = tab
        self._snapshot = snapshot
        self._index = index

    def click(self):
        async def click_once():
            await self._tab.wait_turn()
            await self._snapshot.evaluate("""({nodes}, index) => {
                const node = nodes[index];
                if (!node?.isConnected || node.disabled) throw Error('Control not attached');
                node.click();
            }""", self._index)

        self._tab.call(click_once)

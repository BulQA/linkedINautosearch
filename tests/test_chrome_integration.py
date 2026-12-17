"""Запуск из корня проекта: python -m pytest tests/test_chrome_integration.py --real-chrome -v"""

import threading
from contextlib import ExitStack, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from core import driver_utils, linkedin_parser


class LocalSite(BaseHTTPRequestHandler):
    def handle(self):
        # При закрытии вкладки Chrome может сбросить предварительно открытый сокет.
        with suppress(ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            super().handle()

    def do_GET(self):
        if self.path.startswith("/messaging/compose/"):
            body = (Path(__file__).parent / "fixtures" / "compose.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # Страница подтверждает получение cookie сервером после реальной навигации.
        signed_in = "li_at=local-test" in self.headers.get("Cookie", "").split("; ")
        title = "signed-in" if signed_in else "anonymous"
        body = f"<html><head><title>{title}</title></head><body>Test</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site(pytestconfig):
    if not pytestconfig.getoption("--real-chrome"):
        pytest.skip("Для запуска реального Chrome добавьте --real-chrome")
    with ThreadingHTTPServer(("127.0.0.1", 0), LocalSite) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def launch(site):
    # Закрываем только созданные тестом экземпляры, в том числе при падении assert.
    with ExitStack() as cleanup:
        def start():
            driver = driver_utils.init_driver(headless=False)
            cleanup.callback(driver.quit)
            assert driver.current_url == "about:blank"
            assert len(driver.window_handles) >= 2
            return driver

        yield start


def test_quit_then_immediate_restart_uses_clean_profile(site, launch):
    first = launch()
    first.get(site + "/")
    first.add_cookie({"name": "li_at", "value": "local-test"})
    first.refresh()
    assert first.title == "signed-in"
    first.quit()

    second = launch()
    assert second.session_id != first.session_id
    assert second.user_data_dir != first.user_data_dir
    first.service.process.wait(timeout=5)
    second.get(site + "/")
    assert second.title == "anonymous"
    assert second.get_cookie("li_at") is None


@pytest.fixture
def local_login(site, launch, monkeypatch):
    """Подменяем адреса и хранилище аккаунтов. Вкладки и cookies обрабатывает Chrome."""
    routes = {
        "https://www.linkedin.com/": site + "/",
        "https://www.linkedin.com/feed/": site + "/feed/",
    }
    account = {"login": "", "password": "", "cookies": [{"name": "li_at", "value": "local-test"}]}
    monkeypatch.setattr(linkedin_parser, "get_site", lambda *_: account)
    monkeypatch.setattr(linkedin_parser, "update_cookies", lambda **kwargs: None)
    monkeypatch.setattr(linkedin_parser, "random_sleep", lambda *_: None)
    monkeypatch.setattr(
        linkedin_parser, "login_linkedin", lambda *_: pytest.fail("Неожиданный вход по паролю")
    )

    def run(interrupt):
        launches = []
        interrupted = False

        def factory():
            driver = launch()
            launches.append(driver)
            navigate = driver.get

            def local_get(url):
                nonlocal interrupted
                if url not in routes:
                    pytest.fail(f"Неожиданный переход: {url}")
                navigate(routes[url])
                if not interrupted:
                    interrupted = True
                    # Следующая команда WebDriver столкнётся с реально закрытой вкладкой.
                    interrupt(driver)

            monkeypatch.setattr(driver, "get", local_get)
            return driver

        active, cookies = driver_utils.open_authenticated_browser(
            factory, linkedin_parser.ensure_authenticated, 42
        )
        assert interrupted
        assert active is launches[-1]
        assert active.current_url == site + "/feed/"
        assert active.title == "signed-in"
        assert any(c["name"] == "li_at" and c["value"] == "local-test" for c in cookies)
        return launches

    return run


def test_closed_working_tab_recovers_without_restarting_chrome(local_login):
    closed = reserve = session = None

    def close_tab(driver):
        nonlocal closed, reserve, session
        session = driver.session_id
        closed = driver.current_window_handle
        reserve = set(driver.window_handles) - {closed}
        driver.close()

    (driver,) = local_login(close_tab)
    assert driver.session_id == session
    assert closed not in driver.window_handles
    assert set(driver.window_handles) == reserve | {driver.current_window_handle}
    assert driver.current_window_handle not in reserve


def test_last_tab_closed_restarts_driver_once(local_login):
    def close_all(driver):
        for handle in driver.window_handles:
            driver.switch_to.window(handle)
            driver.close()

    first, second = local_login(close_all)
    first.service.process.wait(timeout=5)
    assert second.session_id != first.session_id
    assert second.user_data_dir != first.user_data_dir


def test_messaging_recipient_and_history_in_chrome(site, launch, monkeypatch):
    from HR import message_sender
    from HR.outreach_models import Contact
    from vacancies.locators import DEFAULT_LOCATORS

    driver = launch()
    contact = Contact("Mariam Example", "https://www.linkedin.com/in/mariam-example")
    implicit_wait = driver.timeouts.implicit_wait

    def scan(mode):
        monkeypatch.setattr(message_sender, "COMPOSE_URL", f"{site}/messaging/compose/?{mode}")
        return message_sender.has_existing_conversation(driver, DEFAULT_LOCATORS, contact)

    assert scan("empty") is False
    assert scan("card") is False
    assert scan("delayed") is True
    with pytest.raises(message_sender.MessageSendError, match="другой профиль"):
        scan("wrong")
    assert driver.timeouts.implicit_wait == implicit_wait


def test_hr_campaign_opens_each_dialog_once_and_sends_before_selecting_next(site, launch, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from tinydb import TinyDB
    from tinydb.storages import MemoryStorage

    from HR import message_sender, outreach_db, outreach_service
    from HR.outreach_models import Contact
    from vacancies.locators import DEFAULT_LOCATORS

    driver = launch()
    driver.get(site + "/")
    contacts = [
        Contact(f"{name} Example", f"https://www.linkedin.com/in/{name.lower()}-example")
        for name in ("First", "Existing", "Third", "Deferred")
    ]
    monkeypatch.setattr(message_sender, "COMPOSE_URL", site + "/messaging/compose/?campaign")
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(outreach_service, "collect_connections", lambda _: contacts)
    service = outreach_service.OutreachService(Mock(), locators_loader=lambda: DEFAULT_LOCATORS)
    monkeypatch.setattr(service, "_browser", lambda _: nullcontext(driver))
    with TinyDB(storage=MemoryStorage) as memory:
        monkeypatch.setattr(outreach_db, "outreach_table", memory.table("outreach_log"))
        scan = service.find_candidates(42)
        assert driver.execute_script("return sessionStorage.getItem('campaign')") is None
        report = service.send_campaign(
            42, scan.candidates, "Hi {first_name}", threading.Event(), confirmed_limit=2,
        )
        assert driver.execute_script("return JSON.parse(sessionStorage.getItem('campaign'))") == [
            "open", "select First Example", "send Hi First",
            "open", "select Existing Example",
            "open", "select Third Example", "send Hi Third",
        ]
        assert report.sent == 2
        assert report.skipped_existing_conversation == 1
        assert report.failed == report.check_errors == 0
        assert outreach_db.get_cached_candidates(42) == contacts[3:]


def test_job_card_counts_from_chrome_to_fresh_list(site, launch, monkeypatch):
    from tinydb import TinyDB
    from tinydb.storages import MemoryStorage

    from core import db

    driver = launch()
    driver.implicitly_wait(0)
    driver.get(site + "/")
    cards = [
        ("QA Engineer", "Studio", 101),
        ("QA Engineer", "Studio", 101),
        ("QA Tester", "Other", 102),
        ("Product Manager", "Other", 103),
    ]
    markup = "".join(
        '<div class="job-card-container">'
        f'<a href="https://www.linkedin.com/jobs/view/{number}/?ref={i}">{title}</a>'
        f'<span class="company">{company}</span></div>'
        for i, (title, company, number) in enumerate(cards)
    )
    driver.execute_script("document.body.innerHTML = arguments[0]", f"<main>{markup}</main>")
    locators = {
        "job_card": {"active": "main"},
        "card_container": {"active": ".job-card-container"},
        "title_link": {"active": "a"},
        "company": {"active": ".company"},
    }
    parsed = linkedin_parser.parse_job_cards(driver, locators)
    assert [j["job_id"] for j in parsed] == ["101", "101", "102"]
    with TinyDB(storage=MemoryStorage) as memory:
        monkeypatch.setattr(db, "fresh_vacancies_table", memory.table("fresh"))
        monkeypatch.setattr(db, "archive_vacancies_table", memory.table("archive"))
        assert len(db.save_fresh_vacancies(parsed)) == 2
        assert len(db.matching_fresh_vacancies(parsed)) == db.get_fresh_vacancies_count() == 2
        assert db.save_fresh_vacancies(parsed) == []


def test_linkedin_component_cards_and_empty_search_in_chrome(site, launch):
    from core import locator_watchdog
    from vacancies.locators import load_locators

    driver = launch()
    driver.implicitly_wait(0)
    driver.get(site + "/")
    locators = load_locators()

    def show(markup):
        driver.execute_script("document.body.innerHTML = arguments[0]", f"<main>{markup}</main>")

    # Ссылка относится к отдельной панели. В списке ID повторяется на двух уровнях.
    card = """
        <div componentkey="job-card-component-ref-101" role="button">
          <div componentkey="job-card-component-ref-101">
            <div>
              <div><p><span>Выбрано, «QA Engineer»</span><span aria-hidden="true">QA Engineer</span></p></div>
              <div><p>Studio</p></div><p>Тбилиси</p>
            </div>
            <div><p>Просмотрена</p><p>2 часа назад</p></div>
          </div>
        </div>
    """
    other = card.replace("101", "102").replace("QA Engineer", "Product Manager")
    show(card + other + '<aside><a href="/jobs/view/999/">Внешняя панель</a></aside>')
    assert linkedin_parser.wait_for_job_signal(driver, locators, timeout=1)
    assert locator_watchdog._can_read_jobs(driver, locators)
    assert [r["job_id"] for r in linkedin_parser.read_job_cards(driver, locators)] == ["101", "102"]
    assert linkedin_parser.parse_job_cards(driver, locators) == [{
        "job_id": "101", "title": "QA Engineer", "company": "Studio",
        "location": "Тбилиси", "posted": "2 часа назад",
        "link": "https://www.linkedin.com/jobs/view/101/",
    }]

    show(other)
    assert locator_watchdog._can_read_jobs(driver, locators)
    assert linkedin_parser.parse_job_cards(driver, locators) == []
    show("<h2>Поиск не дал результатов</h2>" + card)
    assert linkedin_parser.has_no_results(driver, locators)
    assert linkedin_parser.parse_job_cards(driver, locators) == []
    show('<div componentkey="job-card-component-ref-103"></div>')
    assert not locator_watchdog._can_read_jobs(driver, locators)
    with pytest.raises(LookupError):
        linkedin_parser.parse_job_cards(driver, locators)

from unittest.mock import Mock, call

import pytest
from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, TimeoutException
from urllib3.exceptions import MaxRetryError, ProtocolError, ReadTimeoutError

from core import driver_utils, linkedin_parser as parser
from core.driver_utils import open_authenticated_browser


@pytest.fixture
def cookie_login(monkeypatch):
    cookies = [{"name": "li_at", "value": "test"}]
    monkeypatch.setattr(parser, "get_site", lambda *_: dict(login="x", password="y", cookies=cookies))
    monkeypatch.setattr(parser, "random_sleep", Mock())
    login = Mock()
    monkeypatch.setattr(parser, "login_linkedin", login)
    monkeypatch.setattr(parser, "update_cookies", Mock())
    return login


def browser():
    driver = Mock(window_handles=["reserve"], current_url="https://www.linkedin.com/feed/")
    driver.execute_script.side_effect = ["complete", "about:blank"]
    driver.get_cookies.return_value = [{"name": "li_at", "value": "test"}]
    return driver


def test_lost_tab_restarts_cookie_application_in_the_same_session(cookie_login):
    driver = browser()
    driver.window_handles = ["gone", "reserve"]
    driver.switch_to.window.side_effect = [NoSuchWindowException(), None]
    driver.add_cookie.side_effect = [NoSuchWindowException(), None]
    factory = Mock(return_value=driver)

    active, cookies = open_authenticated_browser(factory, parser.ensure_authenticated, 1)

    assert active is driver and cookies == driver.get_cookies.return_value
    factory.assert_called_once()
    assert driver.switch_to.window.call_args_list == [call("gone"), call("reserve")]
    driver.switch_to.new_window.assert_called_once_with("tab")
    assert driver.delete_all_cookies.call_count == driver.add_cookie.call_count == 2
    driver.quit.assert_not_called()
    cookie_login.assert_not_called()


@pytest.mark.parametrize("failure", [NoSuchWindowException, InvalidSessionIdException, TimeoutException])
def test_browser_failure_skips_password_and_retries_cookies(cookie_login, failure):
    first, second = browser(), browser()
    first.get.side_effect = failure()
    factory = Mock(side_effect=[first, second])
    driver, _ = open_authenticated_browser(factory, parser.ensure_authenticated, 1)
    assert driver is second
    first.quit.assert_called_once()
    second.quit.assert_not_called()
    assert first.get.call_count == (2 if failure is NoSuchWindowException else 1)
    cookie_login.assert_not_called()


def test_failed_initial_tab_is_cleaned_up_before_restart(monkeypatch):
    first, second = browser(), browser()
    first.switch_to.new_window.side_effect = NoSuchWindowException()
    factory = Mock(side_effect=[first, second])
    monkeypatch.setattr(driver_utils, "_ChromeDriver", factory)
    monkeypatch.setattr(driver_utils, "get_chrome_major_version", lambda: 159)
    monkeypatch.setattr(driver_utils, "resolve_driver_path", lambda version: "test.exe")
    authenticate = Mock()

    driver, _ = open_authenticated_browser(driver_utils.init_driver, authenticate, 1)

    assert driver is second
    first.quit.assert_called_once()
    second.quit.assert_not_called()
    authenticate.assert_called_once_with(second, 1)
    second.set_page_load_timeout.assert_called_once_with(driver_utils.PAGE_TIMEOUT)
    for invocation in factory.call_args_list:
        arguments = invocation.kwargs["options"].arguments
        assert [arg for arg in arguments if not arg.startswith("--")] == ["about:blank"]


def test_no_windows_does_not_wait_forever():
    with pytest.raises(TimeoutException):
        driver_utils.open_working_tab(Mock(window_handles=[]), timeout=0)


def test_repeated_window_loss_has_a_hard_stop(cookie_login):
    first, second = browser(), browser()
    for driver in (first, second):
        driver.get.side_effect = NoSuchWindowException()
    factory = Mock(side_effect=[first, second])
    with pytest.raises(RuntimeError, match="Обе попытки") as failure:
        open_authenticated_browser(factory, parser.ensure_authenticated, 1)
    assert isinstance(failure.value.__cause__, NoSuchWindowException)
    assert factory.call_count == 2
    for driver in (first, second):
        driver.quit.assert_called_once()
        driver.switch_to.new_window.assert_called_once_with("tab")
    cookie_login.assert_not_called()


@pytest.mark.parametrize("error, attempts", [(InvalidSessionIdException, 2), (RuntimeError, 1)])
def test_retry_limit_and_cleanup(error, attempts):
    factory = Mock()
    with pytest.raises(RuntimeError) as failure:
        open_authenticated_browser(factory, Mock(side_effect=error()), 1)
    if attempts > 1:
        assert isinstance(failure.value.__cause__, error)
    assert factory.call_count == factory.return_value.quit.call_count == attempts


@pytest.mark.parametrize("error", [
    ProtocolError("connection closed"),
    ReadTimeoutError(None, "/session", "timeout"),
    MaxRetryError(None, "/session"),
])
def test_transport_error_during_cookie_cleanup_restarts_without_password(cookie_login, error):
    first, second = browser(), browser()
    first.delete_all_cookies.side_effect = error
    first.quit.side_effect = OSError("already stopped")
    factory = Mock(side_effect=[first, second])

    active, _ = open_authenticated_browser(factory, parser.ensure_authenticated, 42, headless=True)

    assert active is second
    assert factory.call_args_list == [call(headless=True), call(headless=True)]
    first.add_cookie.assert_not_called()
    first.quit.assert_called_once()
    second.quit.assert_not_called()
    cookie_login.assert_not_called()


def test_failure_before_driver_exists_reports_startup_and_does_not_authenticate():
    final = TimeoutException("no response", stacktrace=["internal stack trace"])
    factory = Mock(side_effect=[InvalidSessionIdException(), final])
    authenticate = Mock()

    with pytest.raises(RuntimeError, match="запуск Chrome") as failure:
        open_authenticated_browser(factory, authenticate, 42)

    assert factory.call_count == 2
    authenticate.assert_not_called()
    assert failure.value.__cause__ is final
    assert "internal stack trace" not in str(failure.value)


def test_non_browser_error_survives_cleanup_failure():
    driver = browser()
    driver.quit.side_effect = OSError("cleanup failed")
    factory = Mock(return_value=driver)
    original = ValueError("invalid account")

    with pytest.raises(ValueError) as failure:
        open_authenticated_browser(factory, Mock(side_effect=original), 42)

    assert failure.value is original
    factory.assert_called_once()
    driver.quit.assert_called_once()


def test_non_blank_working_tab_is_rejected():
    driver = browser()
    driver.execute_script.side_effect = ["interactive", "https://example.org/"]
    with pytest.raises(NoSuchWindowException):
        driver_utils.open_working_tab(driver, timeout=0)
    driver.switch_to.new_window.assert_called_once_with("tab")


def test_loading_tab_is_skipped_when_another_is_ready():
    driver = browser()
    driver.window_handles = ["loading", "ready"]
    driver.execute_script.side_effect = ["loading", "interactive", "about:blank"]
    driver_utils.open_working_tab(driver, timeout=0)
    assert driver.switch_to.window.call_args_list == [call("loading"), call("ready")]
    driver.switch_to.new_window.assert_called_once_with("tab")


def test_missing_account_does_not_start_password_login(monkeypatch, cookie_login):
    monkeypatch.setattr(parser, "get_site", lambda *_: None)
    factory = Mock(return_value=browser())
    with pytest.raises(RuntimeError, match="не найден аккаунт"):
        open_authenticated_browser(factory, parser.ensure_authenticated, 42)
    factory.assert_called_once()
    factory.return_value.get.assert_not_called()
    factory.return_value.quit.assert_called_once()
    cookie_login.assert_not_called()
    parser.update_cookies.assert_not_called()


def test_rejected_credentials_are_not_retried_or_saved(cookie_login):
    driver = browser()
    driver.current_url = "https://www.linkedin.com/login"
    cookie_login.return_value = False
    factory = Mock(return_value=driver)

    with pytest.raises(RuntimeError, match="Не удалось выполнить вход"):
        open_authenticated_browser(factory, parser.ensure_authenticated, 42)

    cookie_login.assert_called_once_with(driver, "x", "y")
    factory.assert_called_once()
    driver.quit.assert_called_once()
    parser.update_cookies.assert_not_called()


def test_lost_session_during_cookie_refresh_only_saves_second_session(cookie_login):
    first, second = browser(), browser()
    first.get_cookies.side_effect = [first.get_cookies.return_value, InvalidSessionIdException()]
    fresh = [{"name": "li_at", "value": "new"}]
    second.get_cookies.return_value = fresh
    factory = Mock(side_effect=[first, second])

    assert open_authenticated_browser(factory, parser.ensure_authenticated, 42) == (second, fresh)
    parser.update_cookies.assert_called_once_with(tg_id=42, site_name="linkedin", cookies=fresh)
    first.quit.assert_called_once()
    cookie_login.assert_not_called()


def test_cookie_storage_failure_does_not_repeat_successful_login(cookie_login):
    driver = browser()
    parser.update_cookies.side_effect = OSError("storage unavailable")
    factory = Mock(return_value=driver)
    active, cookies = open_authenticated_browser(factory, parser.ensure_authenticated, 42)
    assert active is driver and cookies == driver.get_cookies.return_value
    factory.assert_called_once()
    cookie_login.assert_not_called()
    driver.quit.assert_not_called()


def test_cookie_import_skips_other_domains_and_preserves_saved_fields(monkeypatch):
    monkeypatch.setattr(parser, "random_sleep", Mock())
    driver = browser()
    saved = {"name": "li_at", "value": "test", "domain": ".linkedin.com",
             "expiry": "2000000000", "hostOnly": False, "storeId": "1"}
    original = saved.copy()
    other = {"name": "other", "value": "test", "domain": "example.org"}

    assert parser.apply_cookies(driver, [other, saved]) is True
    driver.add_cookie.assert_called_once_with({
        "name": "li_at", "value": "test", "domain": ".linkedin.com", "expiry": 2000000000,
    })
    assert saved == original


@pytest.mark.parametrize("url, cookies", [
    ("https://www.linkedin.com/checkpoint/challenge/", [{"name": "li_at", "value": "old"}]),
    ("https://www.linkedin.com/feed/", [{"name": "lang", "value": "en"}]),
])
def test_rejected_session_is_not_reported_as_authenticated(monkeypatch, url, cookies):
    monkeypatch.setattr(parser, "random_sleep", Mock())
    driver = browser()
    driver.current_url = url
    driver.get_cookies.return_value = cookies
    assert parser.apply_cookies(driver, [{"name": "li_at", "value": "old"}]) is False
    driver.switch_to.new_window.assert_not_called()


def test_explicit_quit_and_finalizer_only_close_the_driver_once(monkeypatch):
    def fake_init(self):
        self.debug = False

    original_quit = Mock()
    monkeypatch.setattr(driver_utils.uc.Chrome, "__init__", fake_init)
    monkeypatch.setattr(driver_utils.uc.Chrome, "quit", original_quit)
    driver = driver_utils._ChromeDriver()
    driver.quit()
    driver.quit()
    driver_utils._ChromeDriver._ensure_close(driver)
    original_quit.assert_called_once()

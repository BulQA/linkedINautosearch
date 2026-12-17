from copy import deepcopy
from unittest.mock import Mock

import pytest

from core import locator_watchdog as watchdog
from vacancies.locators import DEFAULT_LOCATORS


@pytest.fixture
def check(monkeypatch):
    driver = Mock()
    saved = Mock()
    recover = Mock(return_value={"title_text": ".replacement"})
    read = Mock()
    monkeypatch.setattr(watchdog, "_last_check_ts", 0)
    monkeypatch.setattr(watchdog, "init_driver", lambda: driver)
    monkeypatch.setattr(watchdog, "apply_cookies", lambda *_: True)
    monkeypatch.setattr(watchdog, "get_test_search_url", lambda: "offline")
    monkeypatch.setattr(watchdog, "load_locators", lambda: deepcopy(DEFAULT_LOCATORS))
    monkeypatch.setattr(watchdog, "wait_for_job_signal", lambda *_: True)
    monkeypatch.setattr(watchdog, "is_session_invalid", lambda _: False)
    monkeypatch.setattr(watchdog, "has_no_results", lambda *_: False)
    monkeypatch.setattr(watchdog, "read_job_cards", read)
    monkeypatch.setattr(watchdog, "verify_known_selectors",
                        lambda *_: {"job_card": True, "title_text": False})
    monkeypatch.setattr(watchdog, "auto_discover_selectors", recover)
    monkeypatch.setattr(watchdog, "save_locators", saved)
    yield read, recover, saved
    driver.quit.assert_called()


def test_empty_search_does_not_change_or_confirm_locators(check, monkeypatch):
    read, recover, saved = check
    monkeypatch.setattr(watchdog, "has_no_results", lambda *_: True)
    assert watchdog.check_and_fix_locators([])
    assert watchdog._last_check_ts == 0
    read.assert_not_called()
    recover.assert_not_called()
    saved.assert_not_called()


def test_card_wrapper_alone_cannot_pass_or_overwrite_config(check):
    read, recover, saved = check
    read.side_effect = LookupError("no title")
    assert not watchdog.check_and_fix_locators([])
    assert read.call_count == 2
    assert watchdog._last_check_ts == 0
    recover.assert_called_once()
    saved.assert_not_called()


def test_recovered_selector_must_produce_a_record_before_saving(check):
    read, recover, saved = check
    read.side_effect = [LookupError("no title"), [
        {"title": "Product Manager", "link": "https://www.linkedin.com/jobs/view/1/"},
    ]]
    assert watchdog.check_and_fix_locators([])
    assert saved.call_args.args[0]["title_text"]["active"] == ".replacement"
    assert watchdog.check_and_fix_locators([])
    assert read.call_count == 2
    recover.assert_called_once()
    saved.assert_called_once()

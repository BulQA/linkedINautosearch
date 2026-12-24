import threading
from dataclasses import replace
from unittest.mock import Mock

import pytest
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from core.page_guard import SessionBlockedError
from HR import outreach_db
from HR.hr_filter import HrContactFilter, load_filter_config
from HR.invitations import cache, history, linkedin, service
from HR.invitations.cards import parse_card, profile_url
from HR.outreach_models import Contact


URL = "https://www.linkedin.com/search/results/people/?connectionOf=%5B%22ACoSource%22%5D"
SOURCE = Contact("Sample Source", "https://www.linkedin.com/in/source", "HR Manager")


def row(number=1, title="IT Recruiter", degree="2-й", action="Установить контакт"):
    return {
        "title": f"Person {number} • {degree}",
        "headline": title, "location": "Россия", "url": "",
        "resultId": f"SearchResultsACoExample{number}",
        "buttons": [{
            "element": Mock(), "text": action,
            "label": f"Пригласить участника Person {number} установить контакт",
            "key": f"ConnectButtonstate:invitation:urn:li:member:{number}_connect",
        }],
    }


def page(*rows):
    return linkedin.Page(URL, [parse_card(r) for r in rows], None, None, "")


def network(number, *rows, next_button=None):
    return replace(page(*rows), url=URL.replace("ACoSource", f"ACo{number}"), next_button=next_button)


def queue_sources(count):
    contacts = [
        Contact(f"Recruiter {n}", f"https://www.linkedin.com/in/queued-{n}", "IT Recruiter")
        for n in range(1, count + 1)
    ]
    outreach_db.save_candidates(42, contacts)
    return contacts


@pytest.fixture
def empty_sender(monkeypatch):
    driver = Mock(current_url=URL)
    driver.execute_script.return_value = {
        "rows": [row()], "dialog": None, "empty": False, "alerts": "", "next": None,
    }

    def execute_script(script, *elements):
        if script == "arguments[0].click()":
            elements[0].click()
            return None
        assert script == linkedin.READ_PAGE
        return driver.execute_script.return_value

    driver.execute_script.side_effect = execute_script
    invitations = service.InvitationService(HrContactFilter(load_filter_config()), lambda: driver, Mock())
    monkeypatch.setattr(service, "collect_connections", Mock(return_value=[SOURCE]))
    monkeypatch.setattr(service, "open_network", Mock(return_value=page(row())))
    with TinyDB(storage=MemoryStorage) as memory:
        monkeypatch.setattr(cache, "cache_table", memory.table("invitation_cache"))
        monkeypatch.setattr(cache, "get_site", lambda *_: None)
        monkeypatch.setattr(history, "invitation_log", memory.table("invites"))
        monkeypatch.setattr(outreach_db, "outreach_table", memory.table("outreach_log"))
        yield invitations, driver


@pytest.fixture
def sender(empty_sender):
    for user in (42, 43):
        outreach_db.record_outreach(user, SOURCE, outreach_db.STATUS_SENT, verified=True)
    return empty_sender


@pytest.fixture
def cached_sender(sender, monkeypatch):
    account = {"is_linked": True, "login": "first@example.org"}
    monkeypatch.setattr(cache, "get_site", lambda *_: account)
    return *sender, account


def test_cancelled_preview_and_surplus_survive_restart_without_opening_chrome(cached_sender, monkeypatch):
    invitations, driver, _ = cached_sender
    service.open_network.return_value = page(row(1), row(2), row(3))
    first = invitations.find_candidates(42, threading.Event(), requested=2)
    assert first.saved == 3 and first.cached == 0
    assert "Person 1" not in str(cache.cache_table.all())
    assert "first@example.org" not in str(cache.cache_table.all())
    monkeypatch.setattr(service, "get_network_sources", lambda _: ([], []))
    restarted = service.InvitationService(HrContactFilter(load_filter_config()), Mock(side_effect=AssertionError))
    smaller = restarted.find_candidates(42, threading.Event(), requested=1)
    assert smaller.cached == 1 and smaller.saved == 3 and smaller.candidates == first.candidates[:1]
    restored = restarted.find_candidates(42, threading.Event(), requested=3)
    assert restored.source == SOURCE and restored.pages == restored.profiles == 0
    assert restored.cached == 3
    assert [c.member.member_id for c in restored.candidates] == ["1", "2", "3"]
    service.open_network.assert_called_once()
    service.collect_connections.assert_not_called()
    driver.quit.assert_called_once()
    assert not history.invitation_log.all()


def test_stop_mid_search_then_resume_at_next_page_without_rescanning_source(cached_sender, monkeypatch):
    invitations, driver, _ = cached_sender
    first = replace(page(row(1), row(2)), next_button=Mock())
    second = replace(page(row(2), row(3)), url=URL + "&page=2")
    service.open_network.return_value = first
    more = Mock(return_value=second)
    monkeypatch.setattr(service, "next_page", more)
    stop = threading.Event()
    partial = invitations.find_candidates(42, stop, requested=3, on_progress=lambda *_: stop.set())
    assert partial.saved == 2 and not more.called
    monkeypatch.setattr(service, "read_results", Mock(return_value=first))
    resumed = invitations.find_candidates(42, threading.Event(), requested=3)
    assert resumed.cached == 2 and resumed.pages == 1
    assert [c.member.member_id for c in resumed.candidates] == ["1", "2", "3"]
    service.open_network.assert_called_once()
    driver.get.assert_called_once_with(URL)
    more.assert_called_once_with(driver, first)


def test_partial_cache_fills_from_other_network_and_excludes_known_and_attempted(cached_sender):
    invitations, _, _ = cached_sender
    known = "https://www.linkedin.com/in/now-connected"
    service.open_network.return_value = page(row(1), row(2), row(3), dict(row(4), url=known))
    invitations.find_candidates(42, threading.Event(), requested=3)
    history.reserve(42, "1")
    history.confirm(history.reserve(42, "2"))
    other = replace(SOURCE, profile_url="https://www.linkedin.com/in/other")
    outreach_db.save_candidates(42, [other, Contact("Person 4", known, "QA")])
    service.open_network.return_value = network(2, row(1), row(3), row(5))
    scan = invitations.find_candidates(42, threading.Event(), requested=2)
    assert scan.cached == 1 and scan.saved == 2 and scan.profiles == 1
    assert [c.member.member_id for c in scan.candidates] == ["3", "5"]
    assert [call.args[1] for call in service.open_network.call_args_list] == [SOURCE, other]
    assert scan.remaining == 348


@pytest.mark.parametrize("phase", ["before_click", "after_send", "unconfirmed"])
def test_stop_sending_keeps_only_not_attempted_and_unused_backups(cached_sender, monkeypatch, phase):
    invitations, driver, _ = cached_sender
    service.open_network.return_value = page(*[row(n) for n in range(1, 5)])
    driver.execute_script.return_value["rows"] = [row(n) for n in range(1, 5)]
    scan = invitations.find_candidates(42, threading.Event(), requested=3)
    stop = threading.Event()
    if phase == "before_click":
        driver.get.side_effect = lambda *_: stop.set()
    send = Mock(return_value=phase != "unconfirmed")
    monkeypatch.setattr(service, "send_invitation", send)
    monkeypatch.setattr(service, "recheck_invitation", Mock(return_value=False))
    # Третий HR снят пользователем, четвёртый остался в резерве.
    report = invitations.send(42, scan.candidates[:2], stop, lambda *_: stop.set(), scan=scan)
    assert send.call_count == int(phase != "before_click")
    assert report.sent == int(phase == "after_send")
    expected = ["1", "2", "4"] if phase == "before_click" else ["2", "4"]
    assert scan.saved == len(expected)
    restored = invitations.find_candidates(42, threading.Event(), requested=len(expected))
    assert [c.member.member_id for c in restored.candidates] == expected
    assert restored.cached == len(expected) and not restored.pages
    service.open_network.assert_called_once()


def test_stale_cached_card_is_replaced_only_after_current_card_check(cached_sender, monkeypatch):
    invitations, driver, _ = cached_sender
    service.open_network.return_value = page(row(1), row(2))
    invitations.find_candidates(42, threading.Event(), requested=1)
    fresh = invitations.find_candidates(42, threading.Event(), requested=1)
    assert fresh.cached == 1
    driver.execute_script.return_value["rows"] = [row(1, action="На рассмотрении"), row(2)]
    send = Mock(return_value=True)
    monkeypatch.setattr(service, "send_invitation", send)
    report = invitations.send(42, fresh.candidates, threading.Event(), Mock(), scan=fresh)
    assert report.sent == report.replacements == report.skipped == 1
    assert [call.args[2].member_id for call in send.call_args_list] == ["2"]
    assert not cache.cache_table.all()


@pytest.mark.parametrize("reason", ["account", "telegram", "unlink", "expired", "invalid"])
def test_cache_is_private_and_old_or_damaged_results_are_ignored(cached_sender, monkeypatch, reason):
    invitations, _, account = cached_sender
    invitations.find_candidates(42, threading.Event(), requested=1)
    assert cache.cache_table.all()
    if reason == "account":
        account["login"] = "second@example.org"
    elif reason == "unlink":
        account["is_linked"] = False
    elif reason == "expired":
        monkeypatch.setattr(cache, "CACHE_TTL", 0)
    elif reason == "invalid":
        cache.cache_table.update({"payload": "bad"})
    service.open_network.return_value = page(row(2))
    scan = invitations.find_candidates(43 if reason == "telegram" else 42, threading.Event(), requested=1)
    assert scan.cached == 0 and scan.candidates[0].member.member_id == "2"
    assert service.open_network.call_count == 2


def test_cyrillic_profile_and_scoped_network_only():
    assert profile_url("https://www.linkedin.com/in/тест-1/?ref=x") == "https://www.linkedin.com/in/%D1%82%D0%B5%D1%81%D1%82-1"
    assert not profile_url("https://invalid.example/in/abc")
    assert not linkedin.network_id(URL.split("?")[0] + "?network=S")
    assert not linkedin.network_id(URL.replace("www.linkedin.com", "other.example"))


@pytest.mark.parametrize("filter_value", [
    "%5B%22ACoSource%22%5D", "%22ACoSource%22", '"ACoSource"', "ACoSource",
])
def test_profile_link_and_landed_people_search_refer_to_the_same_network(filter_value):
    target = (
        "https://www.linkedin.com/search/results/people/?origin=MEMBER_PROFILE_CANNED_SEARCH"
        "&network=%5B%22F%22%2C%22S%22%5D&connectionOf=" + filter_value
    )
    assert linkedin.network_id(target) == linkedin.network_id(URL) == "ACoSource"


@pytest.mark.parametrize("filter_value", [
    '["ACoSource","ACoOther"]', "ACoSource&connectionOf=ACoOther", "ACoSource&facetConnectionOf=ACoOther",
    "ACoSource&connectionOf=", '""', '[]', '[""]', '["ACoSource"', '[null]', '[["ACoSource"]]',
])
def test_ambiguous_or_missing_source_is_not_a_network(filter_value):
    assert not linkedin.network_id(URL.split("connectionOf=")[0] + "connectionOf=" + filter_value)


def test_read_results_waits_for_delayed_second_degree_actions(sender):
    _, driver = sender
    initial = dict(row(), buttons=[])
    ready = driver.execute_script.return_value
    driver.execute_script.side_effect = [dict(ready, rows=[initial]), ready]
    result = linkedin.read_results(driver, linkedin.network_id(URL))
    assert result.cards[0].member.member_id == "1"
    assert result.cards[0].connect is ready["rows"][0]["buttons"][0]["element"]


def test_unavailable_actions_do_not_discard_other_cards(sender, monkeypatch):
    _, driver = sender
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    driver.execute_script.return_value["rows"].append(dict(row(2), buttons=[]))
    result = linkedin.read_results(driver, linkedin.network_id(URL))
    assert result.cards[0].connect is not None
    assert result.cards[1].connect is None


@pytest.mark.parametrize("value,reason", [
    ("", "фильтр контактов"), ("ACoOther", "другого человека"),
])
def test_losing_network_scope_stops_before_reading_another_list(sender, monkeypatch, value, reason):
    invitations, driver = sender
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    service.open_network.return_value = replace(page(row()), next_button=Mock())
    driver.current_url = URL.split("connectionOf=")[0] + "connectionOf=" + value
    with pytest.raises(linkedin.SearchError, match=reason):
        invitations.find_candidates(42, threading.Event())
    assert all(call.args[0] != linkedin.READ_PAGE for call in driver.execute_script.call_args_list)
    assert not history.invitation_log.all()


def test_stuck_next_page_preserves_verified_candidates_and_warns(sender, monkeypatch):
    invitations, driver = sender
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    service.open_network.return_value = replace(page(row()), next_button=Mock())
    # Адрес обновился, но в выдаче осталась та же карточка с изменённой подписью.
    driver.current_url = URL + "&page=2"
    driver.execute_script.return_value["rows"][0]["location"] = "Тбилиси"
    scan = invitations.find_candidates(42, threading.Event())
    assert scan.pages == 1
    assert [c.member.member_id for c in scan.candidates] == ["1"]
    assert "следующую страницу" in scan.warning
    assert not history.invitation_log.all()


@pytest.mark.parametrize("degree,action", [
    ("1-й", "Установить контакт"), ("3rd", "Connect"), ("2nd", "Pending"),
    ("2-й", "В ожидании"), ("2-й", "Принять"), ("2-й", "Подписаться"),
])
def test_first_third_pending_and_other_actions_are_skipped(degree, action):
    assert parse_card(row(degree=degree, action=action)).connect is None


def test_mismatching_name_disabled_and_ambiguous_buttons_are_skipped():
    item = row()
    item["buttons"][0]["label"] = "Пригласить участника Person 10 установить контакт"
    assert parse_card(item).connect is None
    item = row()
    item["buttons"][0]["element"] = None
    assert parse_card(item).connect is None
    item = row()
    item["buttons"].extend(row(2)["buttons"])
    assert parse_card(item) is None


def test_random_sources_are_hr_only_with_fallback_for_hidden_network(sender, monkeypatch):
    invitations, driver = sender
    hidden = replace(SOURCE, profile_url="https://linkedin.com/in/hidden")
    service.collect_connections.return_value = [hidden, replace(SOURCE, headline="QA"), SOURCE]
    sample = Mock(return_value=[hidden, SOURCE])
    monkeypatch.setattr(service.random, "sample", sample)
    service.open_network.side_effect = [None, page(
        row(1, "QA"), row(2, "Рекрутер"), row(3, degree="1-й"), row(4, action="Pending"),
    )]
    scan = invitations.find_candidates(42, threading.Event(), load_contacts=True)
    sample.assert_called_once_with([hidden, SOURCE], 2)
    assert scan.source == SOURCE
    assert [c.member.member_id for c in scan.candidates] == ["2"]
    assert history.invitation_log.all() == []
    driver.quit.assert_called_once()


def test_uses_own_queued_hr_without_scanning_connections_or_changing_messages(empty_sender):
    invitations, driver = empty_sender
    queued = replace(SOURCE, profile_url="https://www.linkedin.com/in/queued")
    outreach_db.save_candidates(42, [queued, SOURCE])
    outreach_db.record_outreach(42, SOURCE, outreach_db.STATUS_SENT, verified=True)
    outreach_db.save_candidates(99, [replace(SOURCE, profile_url="https://linkedin.com/in/other")])
    before = outreach_db.outreach_table.all()

    scan = invitations.find_candidates(42, threading.Event())

    assert scan.source == queued
    service.open_network.assert_called_once_with(driver, queued)
    service.collect_connections.assert_not_called()
    assert outreach_db.outreach_table.all() == before
    assert outreach_db.get_cached_candidates(42) == [queued]


@pytest.mark.parametrize("status", [
    outreach_db.STATUS_SENT, outreach_db.STATUS_FAILED,
    outreach_db.STATUS_EXISTING_CONVERSATION, outreach_db.STATUS_SEND_FAILED,
])
def test_network_can_use_processed_profiles_and_preserves_retry_queue(empty_sender, status):
    invitations, driver = empty_sender
    outreach_db.save_candidates(42, [SOURCE])
    outreach_db.record_outreach(42, SOURCE, status, verified=status == outreach_db.STATUS_SENT)
    before = outreach_db.outreach_table.all()
    retries = [SOURCE] if status in (outreach_db.STATUS_FAILED, outreach_db.STATUS_SEND_FAILED) else []
    assert outreach_db.get_cached_candidates(42) == retries

    scan = invitations.find_candidates(42, threading.Event())

    assert scan.source == SOURCE
    service.open_network.assert_called_once_with(driver, SOURCE)
    service.collect_connections.assert_not_called()
    assert outreach_db.outreach_table.all() == before
    assert outreach_db.get_cached_candidates(42) == retries


def test_hidden_queued_profile_falls_back_to_history_without_reopening_same_profile(sender):
    invitations, driver = sender
    hidden = replace(SOURCE, profile_url="https://linkedin.com/in/hidden")
    outreach_db.save_candidates(42, [hidden])
    outreach_db.record_outreach(
        42, replace(hidden, profile_url="https://www.linkedin.com/in/hidden/?ref=1"), outreach_db.STATUS_FAILED,
    )
    service.open_network.side_effect = [None, page(row())]
    stop = threading.Event()

    scan = invitations.find_candidates(42, stop)

    assert scan.source == SOURCE
    service.collect_connections.assert_not_called()
    assert [call.args[1] for call in service.open_network.call_args_list] == [hidden, SOURCE]


def test_no_usable_saved_hr_requires_explicit_load_before_starting_browser(empty_sender):
    invitations, driver = empty_sender
    outreach_db.record_outreach(99, SOURCE, outreach_db.STATUS_SENT, verified=True)
    outreach_db.save_candidates(42, [
        replace(SOURCE, profile_url="https://invalid.example/in/bad"),
        replace(SOURCE, profile_url="https://linkedin.com/in/nonhr", headline="QA"),
    ])
    assert invitations.find_candidates(42, threading.Event()).source is None
    service.collect_connections.assert_not_called()
    service.open_network.assert_not_called()
    driver.quit.assert_not_called()
    scan = invitations.find_candidates(42, threading.Event(), load_contacts=True)
    assert scan.source == SOURCE
    service.collect_connections.assert_called_once()
    service.open_network.assert_called_once_with(driver, SOURCE)


def test_all_hidden_profiles_are_tried_once_without_loading_personal_connections(sender):
    invitations, _ = sender
    outreach_db.save_candidates(42, [
        replace(SOURCE, profile_url=f"https://www.linkedin.com/in/source-{i}")
        for i in range(5)
    ])
    service.open_network.return_value = None
    with pytest.raises(service.SearchError, match="список контактов недоступен"):
        invitations.find_candidates(42, threading.Event())
    assert len({call.args[1].profile_url for call in service.open_network.call_args_list}) == 6
    assert service.open_network.call_count == 6
    service.collect_connections.assert_not_called()
    service.collect_connections.assert_not_called()


def test_random_queue_continues_past_three_sources_until_exact_target(empty_sender, monkeypatch):
    invitations, driver = empty_sender
    sources = queue_sources(6)
    before = outreach_db.outreach_table.all()
    shuffled = list(reversed(sources))
    sample = Mock(return_value=shuffled)
    monkeypatch.setattr(service.random, "sample", sample)
    service.open_network.side_effect = [
        network(6, row(1), row(2, "Developer")),
        None,  # закрытая сеть
        network(4),  # пустая сеть
        network(3, row(1), row(3)),
        network(2, row(3), row(4), row(5), next_button=Mock()),
    ]
    more = Mock()
    monkeypatch.setattr(service, "next_page", more)
    progress = Mock()
    scan = invitations.find_candidates(42, threading.Event(), requested=3, on_progress=progress)
    sample.assert_called_once_with(sources, len(sources))
    assert [call.args[1] for call in service.open_network.call_args_list] == shuffled[:5]
    assert scan.profiles == 5 and scan.pages == 4
    assert [(c.member.member_id, c.scope) for c in scan.candidates] == [
        ("1", "ACo6"), ("3", "ACo3"), ("4", "ACo2"),
    ]
    assert scan.networks["ACo2"] == sources[1]
    assert progress.call_args.args == (3, 2, 3, 4)
    more.assert_not_called()
    service.collect_connections.assert_not_called()
    assert outreach_db.outreach_table.all() == before
    assert not history.invitation_log.all()
    driver.quit.assert_called_once()


def test_overlapping_networks_keep_distinct_pages_and_skip_duplicate_profiles(empty_sender, monkeypatch):
    invitations, _ = empty_sender
    queue_sources(2)
    same_url = "https://www.linkedin.com/in/shared"
    service.open_network.side_effect = [
        network(1, dict(row(1), url=same_url), row(2)),
        network(2, dict(row(1), url=same_url), row(2), next_button=Mock()),
    ]
    later = network(2, dict(row(8), url=same_url), dict(row(9), resultId=row(2)["resultId"]), row(3))
    monkeypatch.setattr(service, "next_page", Mock(return_value=later))
    scan = invitations.find_candidates(42, threading.Event(), requested=8)
    assert scan.pages == 3 and not scan.warning
    assert [c.member.member_id for c in scan.candidates] == ["1", "2", "3"]
    service.collect_connections.assert_not_called()


def test_timed_out_pagination_moves_on_but_wrong_network_stops_search(empty_sender, monkeypatch):
    invitations, _ = empty_sender
    queue_sources(3)
    first = network(1, row(1, "QA"), next_button=Mock())
    service.open_network.side_effect = [first, network(2, row(3)), first]
    more = Mock(side_effect=[linkedin.NextPageTimeout("Страница недоступна."), network(9, row(4))])
    monkeypatch.setattr(service, "next_page", more)
    scan = invitations.find_candidates(42, threading.Event(), requested=1)
    assert scan.warning == "Страница недоступна." and scan.candidates[0].scope == "ACo2"
    with pytest.raises(linkedin.SearchError, match="другого человека"):
        invitations.find_candidates(42, threading.Event(), requested=2)
    assert service.open_network.call_count == 3


def test_cancel_between_networks_does_not_visit_next_source(empty_sender):
    invitations, _ = empty_sender
    queue_sources(4)
    stop = threading.Event()
    invitations.find_candidates(42, stop, requested=3, on_progress=lambda *_: stop.set())
    service.open_network.assert_called_once()
    assert not history.invitation_log.all()


@pytest.mark.parametrize("error", [SessionBlockedError, linkedin.InvitationLimitError])
def test_login_or_platform_limit_stops_all_networks(empty_sender, error):
    invitations, _ = empty_sender
    queue_sources(4)
    service.open_network.side_effect = [network(1, row(1)), error()]
    with pytest.raises(error):
        invitations.find_candidates(42, threading.Event(), requested=2)
    assert service.open_network.call_count == 2
    assert not history.invitation_log.all()


def test_changed_page_of_selected_candidate_from_second_network_is_refused(empty_sender):
    invitations, driver = empty_sender
    queue_sources(2)
    service.open_network.side_effect = [network(1, row(1)), network(2, row(2))]
    scan = invitations.find_candidates(42, threading.Event(), requested=2)
    swapped = replace(scan.candidates[1], page_url=scan.candidates[0].page_url)
    report = invitations.send(42, [swapped], threading.Event(), Mock())
    assert "принадлежность" in report.stop_reason
    driver.get.assert_not_called()
    assert not history.invitation_log.all()


@pytest.mark.parametrize("count", [0, -1, 351, True, 1.5])
def test_invalid_target_never_starts_browser(sender, count):
    invitations, driver = sender
    with pytest.raises(ValueError):
        invitations.find_candidates(42, threading.Event(), requested=count)
    service.open_network.assert_not_called()
    driver.quit.assert_not_called()


def test_requested_count_stops_search_as_soon_as_enough_hr_are_found(sender, monkeypatch):
    invitations, _ = sender
    service.open_network.return_value = replace(page(
        row(1, "Developer"), row(2), row(3), row(4),
    ), next_button=Mock())
    more = Mock()
    monkeypatch.setattr(service, "next_page", more)
    scan = invitations.find_candidates(42, threading.Event(), requested=2)
    assert [c.member.member_id for c in scan.candidates] == ["2", "3"]
    more.assert_not_called()
    assert not history.invitation_log.all()


def test_350_unique_candidates_can_be_collected_beyond_five_pages(sender, monkeypatch):
    invitations, _ = sender
    def results(n):
        return replace(
            page(*(row(i) for i in range(10 * n + 1, 10 * n + 11))),
            url=f"{URL}&page={n + 1}", next_button=Mock(),
        )

    service.open_network.return_value = results(0)
    more = Mock(side_effect=(results(n) for n in range(1, 35)))
    monkeypatch.setattr(service, "next_page", more)
    progress = Mock()
    scan = invitations.find_candidates(42, threading.Event(), requested=350, on_progress=progress)
    assert scan.pages == 35 and more.call_count == 34
    assert [c.member.member_id for c in scan.candidates] == [str(n) for n in range(1, 351)]
    assert progress.call_args.args == (34, 340, 350, 1)
    assert not history.invitation_log.all()


def test_repeating_pages_and_stop_during_progress_end_scan(sender, monkeypatch):
    invitations, _ = sender
    first = replace(page(row()), next_button=Mock())
    second = replace(page(row(2)), next_button=Mock())
    service.open_network.return_value = first
    more = Mock(side_effect=[second, first])
    monkeypatch.setattr(service, "next_page", more)
    scan = invitations.find_candidates(42, threading.Event(), requested=20)
    assert scan.pages == len(scan.candidates) == 2 and scan.warning
    stop = threading.Event()
    invitations.find_candidates(42, stop, requested=20, on_progress=lambda *_: stop.set())
    assert more.call_count == 2


def test_350_per_user_rolling_day_includes_unconfirmed_and_clamps_changed_quota(sender, monkeypatch):
    invitations, driver = sender
    now = 100000
    clock = Mock()
    monkeypatch.setattr(history, "time", clock)
    clock.time.return_value = now
    assert invitations.remaining_today(42) == 350
    history.invitation_log.insert_multiple([
        {"tg_id": 42, "timestamp": now, "member_id": f"old-{i}", "status": "sent"}
        for i in range(349)
    ])
    service.open_network.return_value = page(row(), row(2))
    scan = invitations.find_candidates(42, threading.Event(), requested=350)
    assert scan.remaining == len(scan.candidates) == 1
    assert history.reserve(42, "last")
    assert history.reserve(42, "over-limit") is None
    assert invitations.remaining_today(42) == 0
    assert invitations.remaining_today(43) == 350
    assert not invitations.find_candidates(42, threading.Event(), requested=1).remaining
    driver.quit.assert_called_once()
    clock.time.return_value += 86400
    assert invitations.remaining_today(42) == 350
    assert history.reserve(42, "last") is None


def test_stop_after_cached_profile_does_not_start_live_scan(empty_sender):
    invitations, _ = empty_sender
    outreach_db.save_candidates(42, [SOURCE])
    stop = threading.Event()
    service.open_network.side_effect = lambda *_: stop.set()
    assert not invitations.find_candidates(42, stop).candidates
    service.collect_connections.assert_not_called()


def test_no_hr_or_private_network_never_falls_back_to_general_search(sender):
    invitations, driver = sender
    service.open_network.return_value = None
    with pytest.raises(service.SearchError, match="список контактов недоступен"):
        invitations.find_candidates(42, threading.Event())
    service.collect_connections.return_value = [replace(SOURCE, headline="QA")]
    with pytest.raises(service.SearchError, match="не нашёл HR"):
        invitations.find_candidates(42, threading.Event(), load_contacts=True)
    driver.get.assert_not_called()


def test_recheck_skips_changed_profile_and_never_substitutes_another(sender):
    invitations, driver = sender
    scan = invitations.find_candidates(42, threading.Event())
    driver.execute_script.return_value["rows"] = [row(1, "Developer"), row(2)]
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report == service.Report(skipped=1)
    assert not history.invitation_log.all()
    for item in driver.execute_script.return_value["rows"]:
        item["buttons"][0]["element"].click.assert_not_called()


def test_unknown_delivery_blocks_duplicates_but_continues_with_next_recipient(sender, monkeypatch, capsys):
    invitations, driver = sender
    service.open_network.return_value = page(row(), row(2))
    candidates = invitations.find_candidates(42, threading.Event()).candidates
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    rows = driver.execute_script.return_value["rows"]
    rows.append(row(2))
    button = rows[0]["buttons"][0]["element"]
    second = rows[1]["buttons"][0]
    second["element"].click.side_effect = lambda: second.update(text="В ожидании")
    report = invitations.send(42, candidates, threading.Event(), Mock())
    assert report.unconfirmed == [candidates[0].member.contact]
    assert report.sent == 1 and report.checked == 2 and not report.stop_reason
    logged = capsys.readouterr().out
    assert "не обнаружено ни окна приглашения, ни подтверждения" in logged
    assert "Person 1" not in logged
    assert [r["status"] for r in history.invitation_log.all()] == ["unconfirmed", "sent"]
    invitations.send(42, candidates[:1], threading.Event(), Mock())
    button.click.assert_called_once()
    second["element"].click.assert_called_once()
    assert not invitations.find_candidates(42, threading.Event()).candidates
    assert invitations.find_candidates(43, threading.Event()).candidates == candidates


def test_late_confirmation_on_reload_does_not_use_replacement(sender, monkeypatch):
    invitations, driver = sender
    service.open_network.return_value = page(row(), row(2))
    scan = invitations.find_candidates(42, threading.Event(), requested=1)
    raw = driver.execute_script.return_value
    raw["rows"].append(row(2))
    first, spare = [r["buttons"][0] for r in raw["rows"]]

    def refresh(_):
        if first["element"].click.called:
            first.update(text="В ожидании")

    driver.get.side_effect = refresh
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    report = invitations.send(42, scan.candidates, threading.Event(), Mock(), scan=scan)
    assert report == service.Report(sent=1)
    first["element"].click.assert_called_once()
    spare["element"].click.assert_not_called()
    assert driver.get.call_count == 2
    assert [r["status"] for r in history.invitation_log.all()] == ["sent"]


def test_refill_excludes_deselected_and_changed_cards_and_stops_at_selected_count(sender, monkeypatch):
    invitations, driver = sender
    service.open_network.return_value = page(*(row(n) for n in range(1, 6)))
    scan = invitations.find_candidates(42, threading.Event(), requested=2)
    driver.execute_script.return_value["rows"] = [
        row(1), row(2), row(3, "Developer"), row(4), row(5),
    ]
    send = Mock(side_effect=[linkedin.RecipientError("Не удалось отправить"), True])
    monkeypatch.setattr(service, "send_invitation", send)
    summary = invitations.send(42, scan.candidates[:1], threading.Event(), Mock(), scan=scan)
    assert [call.args[2].member_id for call in send.call_args_list] == ["1", "4"]
    assert summary.sent == summary.replacements == summary.skipped == 1
    assert len(summary.unconfirmed) == 1 and not summary.stop_reason
    service.open_network.assert_called_once()
    service.collect_connections.assert_not_called()


def test_refill_resumes_next_page_then_next_network_without_retries(empty_sender, monkeypatch):
    invitations, driver = empty_sender
    queue_sources(3)
    first = network(1, row(1), row(2), next_button=Mock())
    later = replace(network(1, row(1), row(3)), url=first.url + "&page=2")
    other = network(2, row(1), row(3), row(4), row(5))
    pages = {p.url: p for p in [first, later, other]}
    service.open_network.side_effect = [first, other]
    next_page = Mock(return_value=later)
    monkeypatch.setattr(service, "next_page", next_page)
    monkeypatch.setattr(service, "read_results", lambda browser, scope: pages[browser.current_url])
    driver.get.side_effect = lambda url: setattr(driver, "current_url", url)
    review = Mock(return_value=False)
    monkeypatch.setattr(service, "recheck_invitation", review)
    send = Mock(side_effect=[False, True, linkedin.RecipientError("Ошибка окна"), True])
    monkeypatch.setattr(service, "send_invitation", send)
    scan = invitations.find_candidates(42, threading.Event(), requested=2)
    next_page.assert_not_called()
    service.open_network.assert_called_once()
    progress = Mock()
    report = invitations.send(42, scan.candidates, threading.Event(), progress, scan=scan)
    assert report.sent == 2 and report.replacements == 1 and report.checked == 4
    assert not report.stop_reason and len(report.unconfirmed) == 2
    assert [call.args[2].member_id for call in send.call_args_list] == ["1", "2", "3", "4"]
    assert [r["status"] for r in history.invitation_log.all()] == ["unconfirmed", "sent", "unconfirmed", "sent"]
    assert progress.call_args.args[:2] == (4, 2)
    assert review.call_count == service.open_network.call_count == 2
    assert len({call.args[1] for call in service.open_network.call_args_list}) == 2
    next_page.assert_called_once()
    service.collect_connections.assert_not_called()


@pytest.mark.parametrize("end", ["cancel", "quota", "exhausted", "checkpoint", "limit"])
def test_replacements_respect_global_stops_and_exhaustion(sender, monkeypatch, end):
    invitations, driver = sender
    service.open_network.return_value = page(row(1), row(2))
    driver.execute_script.return_value["rows"].append(row(2))
    if end == "quota":
        monkeypatch.setattr(history, "DAILY_INVITATION_LIMIT", 1)
    stop = threading.Event()
    send = Mock(return_value=False)
    monkeypatch.setattr(service, "send_invitation", send)
    recheck = Mock(return_value=False)
    if end in ("checkpoint", "limit"):
        recheck.side_effect = SessionBlockedError() if end == "checkpoint" else linkedin.InvitationLimitError()
    monkeypatch.setattr(service, "recheck_invitation", recheck)
    scan = invitations.find_candidates(42, stop, requested=1)
    progress = (lambda *_: stop.set()) if end == "cancel" else Mock()
    report = invitations.send(42, scan.candidates, stop, progress, scan=scan)
    assert not report.sent and len(report.unconfirmed) == send.call_count == (2 if end == "exhausted" else 1)
    assert bool(report.stop_reason) == (end in ("quota", "checkpoint", "limit"))
    assert len(history.invitation_log.all()) == send.call_count


def test_quota_is_rechecked_after_preview_and_recovers_after_24_hours(sender, monkeypatch):
    invitations, driver = sender
    monkeypatch.setattr(history, "DAILY_INVITATION_LIMIT", 1)
    clock = Mock()
    monkeypatch.setattr(history, "time", clock)
    clock.time.return_value = 100
    scan = invitations.find_candidates(42, threading.Event())
    history.confirm(history.reserve(42, "another"))
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert not report.sent and "Лимит" in report.stop_reason
    driver.execute_script.return_value["rows"][0]["buttons"][0]["element"].click.assert_not_called()
    assert not invitations.find_candidates(42, threading.Event()).remaining
    assert history.history(43) == (set(), 1)
    clock.time.return_value += 86400
    assert history.history(42) == ({"another"}, 1)


def test_stop_after_first_confirmed_invitation(sender, monkeypatch):
    invitations, driver = sender
    service.open_network.return_value = page(row(), row(2))
    scan = invitations.find_candidates(42, threading.Event())
    driver.execute_script.return_value["rows"].append(row(2))
    send = Mock(return_value=True)
    monkeypatch.setattr(service, "send_invitation", send)
    stop = threading.Event()
    report = invitations.send(42, scan.candidates, stop, lambda *_: stop.set())
    assert report == service.Report(sent=1)
    assert history.invitation_log.all()[0]["status"] == "sent"
    send.assert_called_once()


def test_checkpoint_and_invitation_limit_stop_without_clicking(sender):
    invitations, driver = sender
    scan = invitations.find_candidates(42, threading.Event())
    driver.current_url = "https://www.linkedin.com/checkpoint/"
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report.stop_reason == service.error_message(SessionBlockedError())
    driver.current_url = URL
    driver.execute_script.return_value["alerts"] = "You've reached the weekly invitation limit"
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report.stop_reason == service.error_message(linkedin.InvitationLimitError())
    assert not history.invitation_log.all()


def test_wrong_recipient_in_dialog_cannot_be_confirmed(sender, monkeypatch, capsys):
    invitations, driver = sender
    scan = invitations.find_candidates(42, threading.Event())
    raw = driver.execute_script.return_value
    confirm = Mock()
    dialog = {"text": "Приглашение для Person 10", "buttons": [
        {"element": confirm, "text": "Отправить без заметки"},
    ]}
    raw["rows"][0]["buttons"][0]["element"].click.side_effect = lambda: raw.update(dialog=dialog)
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report.unconfirmed and not report.sent
    confirm.click.assert_not_called()
    logged = capsys.readouterr().out
    assert "Не удалось сверить имя получателя" in logged
    assert "Person 1" not in logged


def note_dialog(name="Person 1"):
    return {
        "text": (
            "Добавить заметку в приглашение?\n"
            f"Персонализируйте свое приглашение участнику {name}, добавив в него заметку. "
            "Участники LinkedIn чаще принимают приглашения, которые содержат заметку.\n"
            "Персонализировать\nОтправить без заметки"
        ),
        "buttons": [
            {"text": "Персонализировать", "element": Mock()},
            {"text": "Отправить\u00a0без заметки", "element": Mock()},
        ],
    }


@pytest.mark.parametrize("notice", [
    "Приглашение отправлено участнику Person 1.",
    "Приглашение участнику Person 1 отправлено.",
    "Your invitation to Person 1 has been sent.",
    "Invitation sent to Person 1",
])
def test_note_prompt_clicks_only_no_note_then_waits_for_recipient_notice(sender, monkeypatch, notice):
    invitations, driver = sender
    scan = invitations.find_candidates(42, threading.Event())
    raw = driver.execute_script.return_value
    invite = raw["rows"][0]["buttons"][0]["element"]
    dialog = note_dialog("Person\u200b\u00a01")
    personalize, send = [b["element"] for b in dialog["buttons"]]
    invite.click.side_effect = lambda: raw.update(dialog=dialog)
    send.click.side_effect = lambda: raw.update(dialog=None, rows=[], alerts=notice)
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report == service.Report(sent=1)
    invite.click.assert_called_once()
    personalize.click.assert_not_called()
    send.click.assert_called_once()
    assert history.invitation_log.all()[0]["status"] == "sent"


@pytest.mark.parametrize("problem", [
    "another", "longer", "missing", "ambiguous", "disabled", "multiple_windows", "stop",
])
def test_unsafe_or_cancelled_note_dialog_does_not_send(sender, monkeypatch, problem):
    invitations, driver = sender
    scan = invitations.find_candidates(42, threading.Event())
    raw = driver.execute_script.return_value
    stop = threading.Event()
    dialog = note_dialog({"another": "Person 10", "longer": "Person 1 Smith"}.get(problem, "Person 1"))
    if problem == "ambiguous":
        dialog["buttons"].append({"text": "Отправить без заметки", "element": Mock()})
    elif problem == "missing":
        dialog["buttons"].pop()
    elif problem == "disabled":
        dialog["buttons"][-1]["element"] = None
    elif problem == "multiple_windows":
        dialog["ambiguous"] = True

    def open_prompt():
        raw["dialog"] = dialog
        if problem == "stop":
            stop.set()

    raw["rows"][0]["buttons"][0]["element"].click.side_effect = open_prompt
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    report = invitations.send(42, scan.candidates, stop, Mock())
    assert bool(report.stop_reason) == (problem == "stop")
    assert report.unconfirmed and not report.sent
    for b in dialog["buttons"]:
        if b["element"] is not None:
            b["element"].click.assert_not_called()


@pytest.mark.parametrize("after", ["unchanged", "other", "no_evidence", "old_notice", "limit"])
def test_no_second_click_or_false_success_when_note_submission_is_uncertain(sender, monkeypatch, after):
    invitations, driver = sender
    service.open_network.return_value = page(row(1), row(2))
    scan = invitations.find_candidates(42, threading.Event())
    raw = driver.execute_script.return_value
    raw["rows"].append(row(2))
    driver.get.side_effect = lambda _: raw.update(dialog=None)
    second = raw["rows"][1]["buttons"][0]
    second["element"].click.side_effect = lambda: second.update(text="В ожидании")
    if after == "old_notice":
        raw["alerts"] = "Приглашение отправлено участнику Person 1."
    dialog = note_dialog()
    send = dialog["buttons"][-1]["element"]
    raw["rows"][0]["buttons"][0]["element"].click.side_effect = lambda: raw.update(dialog=dialog)

    def submit():
        if after != "unchanged":
            raw["dialog"] = None
        if after == "other":
            raw["alerts"] = "Приглашение отправлено участнику Person 10."
        if after == "old_notice":
            raw["alerts"] += "\nПостороннее уведомление"
        if after == "limit":
            raw["alerts"] = "Достигнут лимит приглашений"

    send.click.side_effect = submit
    monkeypatch.setattr(linkedin, "WAIT_SECONDS", 0)
    report = invitations.send(42, scan.candidates, threading.Event(), Mock())
    assert report.unconfirmed == [scan.candidates[0].member.contact]
    send.click.assert_called_once()
    if after == "limit":
        assert not report.sent and "ограничил" in report.stop_reason
        second["element"].click.assert_not_called()
        assert [r["status"] for r in history.invitation_log.all()] == ["unconfirmed"]
    else:
        assert report.sent == 1 and not report.stop_reason
        second["element"].click.assert_called_once()
        assert [r["status"] for r in history.invitation_log.all()] == ["unconfirmed", "sent"]

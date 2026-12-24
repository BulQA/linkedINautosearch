from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from core import callbacks, db, linkedin_parser, loading
from core.notifications import CB_DISMISS_INFO
from vacancies.job_viewer import JobViewer
from vacancies.live_jobs import LiveSessionManager
from vacancies.locators import canonical_job_link


def job(number, *, title=None, company="Studio"):
    return {
        "title": title or f"QA Engineer {number}",
        "company": company,
        "link": f"https://www.linkedin.com/jobs/view/{number}/?trackingId=abc",
        "location": "Remote",
        "posted": "Today",
    }


@pytest.fixture
def clock(monkeypatch):
    clock = Mock()
    clock.time.return_value = 1_800_000_000
    monkeypatch.setattr(db, "time", clock)
    with TinyDB(storage=MemoryStorage) as memory:
        for name in ("users", "fresh_vacancies", "archive_vacancies"):
            monkeypatch.setattr(db, name + "_table", memory.table(name))
        for tg_id in (42, 99):
            db.users_table.insert({
                "tg_id": tg_id, "sent_links": [],
                "sites": [{"site": "linkedin", "is_linked": True, "auto_search": True}],
            })
        yield clock


@pytest.fixture
def app(monkeypatch, clock):
    monkeypatch.setenv("BOT_TOKEN", "12345:offline")
    import bot

    monkeypatch.setattr(bot, "bot", Mock())
    monkeypatch.setattr(bot, "browser_sessions", MagicMock())
    monkeypatch.setattr(bot, "check_and_fix_locators", Mock(return_value=True))
    monkeypatch.setattr(bot, "time", clock)
    monkeypatch.setattr(bot, "live_session_manager", LiveSessionManager())
    monkeypatch.setattr(bot, "refresh_all_main_menus", Mock())
    return bot


def fake_search(*pages):
    def search(tg_id, live_session_manager, on_jobs, on_progress=None, **kwargs):
        live_session_manager.start(tg_id)
        for number, page in enumerate(pages, 1):
            if on_progress:
                on_progress(number, len(pages))
            on_jobs(page)
        live_session_manager.finish(tg_id)
        return {"items": [job for page in pages for job in page]}
    return search


def test_raw_cards_storage_menu_pages_and_personal_notifications(app, monkeypatch):
    # Старая запись без job_id, внесённая при другом поиске.
    db.fresh_vacancies_table.insert(dict(job(1), created_at=app.time.time()))
    same_id = dict(job(1, title="Renamed"), link="https://ge.linkedin.com/jobs/view/name-1/")
    repeated_title = job(22, title=job(2)["title"])
    monkeypatch.setattr(app, "run_linkedin_job_search", fake_search(
        [same_id, job(2), job(2)], [repeated_title, job(3)],
    ))
    app.run_search_async(42, 42, from_auto=True)
    assert app.live_session_manager.get_jobs_count(42) == 2
    assert len(db.get_sent_links(42)) == 3
    assert "для вас: 3" in app.bot.send_message.call_args.args[1]
    assert app.bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_DISMISS_INFO
    assert db.get_sent_links(99) == []
    assert db.get_fresh_vacancies_count() == 3

    menu = app.build_sites_keyboard(42)
    button = next(b for row in menu.keyboard for b in row if b.callback_data == "fresh_jobs")
    assert button.text == "🆕 Свежие вакансии (3)"
    viewer = JobViewer(app.bot, app.live_session_manager)
    viewer.open(42, 42, callbacks._fetch_fresh_jobs(42))
    page = app.bot.send_message.call_args
    assert "1/3" in page.args[1]
    assert page.kwargs["reply_markup"].keyboard[0][0].text == "1/3"

    db.reset_user_session(42)
    app.bot.send_message.reset_mock()
    app.run_search_async(42, 42, from_auto=True)
    app.bot.send_message.assert_not_called()
    assert app.live_session_manager.get_jobs_count(42) == 0
    assert db.get_fresh_vacancies_count() == 3
    monkeypatch.setattr(app, "run_linkedin_job_search", fake_search([job(1), job(2)]))
    app.run_search_async(99, 99, from_auto=True)
    app.bot.send_message.assert_called_once()
    assert "для вас: 2" in app.bot.send_message.call_args.args[1]
    assert len(db.get_sent_links(99)) == 2
    assert db.get_fresh_vacancies_count() == 3


def test_telegram_failure_does_not_consume_notifications(app, monkeypatch):
    monkeypatch.setattr(app, "run_linkedin_job_search", fake_search([job(1)]))
    app.bot.send_message.side_effect = ConnectionResetError()
    with pytest.raises(ConnectionResetError):
        app.run_search_async(42, 42, from_auto=True)
    assert db.get_sent_links(42) == []
    assert db.get_fresh_vacancies_count() == 1
    app.bot.send_message.side_effect = None
    app.run_search_async(42, 42, from_auto=True)
    assert len(db.get_sent_links(42)) == 1
    assert app.bot.send_message.call_count == 2


def test_search_info_can_be_dismissed_but_errors_have_no_buttons(app, monkeypatch):
    monkeypatch.setattr(app, "run_linkedin_job_search", fake_search([]))
    app.run_search_async(42, 42)
    start, empty = app.bot.send_message.call_args_list
    assert start.kwargs["reply_markup"].keyboard[0][0].callback_data.startswith(loading.STOP_SEARCH)
    assert empty.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_DISMISS_INFO

    monkeypatch.setattr(app, "run_linkedin_job_search", Mock(side_effect=RuntimeError("failed")))
    app.run_search_async(42, 42)
    assert "Ошибка работы парсера" in app.bot.send_message.call_args.args[1]
    assert "reply_markup" not in app.bot.send_message.call_args.kwargs


def test_manual_search_animates_from_locator_check_through_last_query(app, monkeypatch):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    checking, saved = Event(), Event()
    app.bot.send_message.return_value.message_id = 71

    def edit(text, *args, **kwargs):
        if "Проверяю страницу" in text:
            checking.set()
        if "запрос: 2 из 2" in text and "Добавлено в общую базу: 1" in text:
            saved.set()

    def search(tg_id, live_session_manager, on_jobs, on_progress, *, tab, stop_event):
        assert tab is app.browser_sessions.tab.return_value.__enter__.return_value
        assert not stop_event.is_set()
        result = fake_search([], [job(1), job(1)])(tg_id, live_session_manager, on_jobs, on_progress)
        assert saved.wait(2)
        return result

    app.bot.edit_message_text.side_effect = edit
    monkeypatch.setattr(app, "check_and_fix_locators", lambda tab: checking.wait(2))
    monkeypatch.setattr(app, "run_linkedin_job_search", search)
    app.run_search_async(42, 42)
    assert checking.is_set() and saved.is_set()
    assert all(edit.args[1:] == (42, 71) for edit in app.bot.edit_message_text.call_args_list)
    assert [call[0] for call in app.bot.method_calls][-2:] == ["delete_message", "send_message"]
    assert "для вас: 1" in app.bot.send_message.call_args.args[1]


def test_auto_search_has_no_animation_even_during_locator_check(app, monkeypatch):
    monkeypatch.setattr(app, "check_and_fix_locators", lambda tab: True)
    monkeypatch.setattr(app, "run_linkedin_job_search", fake_search([]))
    app.run_search_async(42, 42, from_auto=True)
    assert not app.bot.method_calls


def test_failed_locator_check_clears_animation_before_error(app, monkeypatch):
    monkeypatch.setattr(app, "check_and_fix_locators", lambda tab: False)
    search = Mock()
    monkeypatch.setattr(app, "run_linkedin_job_search", search)
    app.run_search_async(42, 42)
    search.assert_not_called()
    app.browser_sessions.tab.return_value.__exit__.assert_called_once()
    assert [c[0] for c in app.bot.method_calls][-2:] == ["delete_message", "send_message"]
    assert "изменил структуру" in app.bot.send_message.call_args.args[1]


def test_viewer_counter_does_not_advance_on_failed_edit_or_stale_click():
    bot = Mock()
    bot.send_message.return_value.message_id = 7
    viewer = JobViewer(bot, LiveSessionManager())
    viewer.open(42, 42, [job(1), job(2, title="QA <Web> & API")])
    handlers = []
    bot.callback_query_handler.side_effect = lambda **kwargs: handlers.append
    viewer.register_callbacks()
    click = Mock(data="job_next")
    click.from_user.id = click.message.chat.id = 42
    click.message.message_id = 6
    handlers[0](click)
    bot.edit_message_text.assert_not_called()
    click.message.message_id = 7
    bot.edit_message_text.side_effect = ConnectionResetError()
    handlers[0](click)
    assert viewer.sessions[42]["index"] == 0
    bot.edit_message_text.side_effect = None
    handlers[0](click)
    assert viewer.sessions[42]["index"] == 1
    page = bot.edit_message_text.call_args
    assert "QA &lt;Web&gt; &amp; API" in page.args[0]
    assert "2/2" in page.args[0]
    assert page.kwargs["reply_markup"].keyboard[0][-1].text == "2/2"


def test_link_history_uses_canonical_url_and_expires_on_boundary(app, clock):
    db.add_sent_links(42, [job(1)["link"]])
    other = dict(job(1), link="https://linkedin.com/jobs/view/qa-1?ref=xyz")
    assert canonical_job_link(other["link"]) == "https://www.linkedin.com/jobs/view/1/"
    clock.time.return_value += db.VACANCY_TTL - 1
    assert app.filter_unique_jobs(42, [other]) == []
    clock.time.return_value += 1
    assert app.filter_unique_jobs(42, [other, job(1)]) == [other]
    assert db.get_sent_links(42) == []


def test_fresh_archive_and_navigation_share_time_boundaries(clock):
    db.save_fresh_vacancies([job(1), job(2)])
    clock.time.return_value += db.FRESH_VACANCY_TTL - 1
    assert db.get_fresh_vacancies_count() == len(callbacks._fetch_fresh_jobs(42)) == 2
    clock.time.return_value += 1
    assert callbacks._fetch_fresh_jobs(42) == []
    assert db.get_fresh_vacancies_count() == 0
    assert len(callbacks._fetch_archive_jobs(42)) == 2
    clock.time.return_value += db.ARCHIVE_VACANCY_TTL - 1
    assert len(db.get_archive_vacancies()) == 2
    clock.time.return_value += 1
    assert db.get_archive_vacancies() == []


def test_expired_fresh_and_archive_do_not_hide_republication(clock):
    now = clock.time.return_value
    db.archive_vacancies_table.insert(dict(job(1), archived_at=now - db.ARCHIVE_VACANCY_TTL))
    db.fresh_vacancies_table.insert(dict(job(1), created_at=now - db.FRESH_VACANCY_TTL))
    assert len(db.save_fresh_vacancies([job(1), job(1)])) == 1
    assert db.get_fresh_vacancies_count() == 1
    assert [r["archived_at"] for r in db.get_archive_vacancies()] == [now]


def test_different_unknown_companies_are_not_merged(clock):
    saved = db.save_fresh_vacancies([
        job(1, title="QA", company="—"), job(2, title="QA", company="—"),
    ])
    assert [j["job_id"] for j in saved] == ["1", "2"]


def test_auto_search_uses_same_interval_at_startup_and_in_background(app, clock, monkeypatch):
    last = clock.time.return_value
    sites = {42: {"is_linked": True, "last_search_ts": last}, 99: {"is_linked": False}}
    monkeypatch.setattr(app, "get_site", lambda tg_id, _: sites[tg_id])
    enqueue = Mock()
    monkeypatch.setattr(app, "enqueue_parse_task", enqueue)
    clock.time.return_value += app.AUTO_SEARCH_INTERVAL - 1
    app.enqueue_due_auto_searches()
    enqueue.assert_not_called()
    clock.time.return_value += 1
    app.enqueue_due_auto_searches()
    enqueue.assert_called_once_with(42, 42, from_auto=True)


def test_search_deduplicates_urls_without_merging_time_periods(monkeypatch):
    monkeypatch.setattr(linkedin_parser, "REGIONS", {"ge": {"geoId": "1", "label": "GE"}})
    monkeypatch.setattr(linkedin_parser, "POSITIONS", {"ge": ["QA", "QA"], "other": ["QA"]})
    monkeypatch.setattr(linkedin_parser, "TIME_RANGES", ["r3600", "r86400"])
    urls = linkedin_parser.generate_search_urls()
    assert [r["tpr"] for r in urls] == ["r3600", "r86400"]
    assert len({r["url"] for r in urls}) == 2


@pytest.mark.parametrize("selector", ["[class*='jobs-search-result']", ".wrapper"])
def test_parser_counts_inner_cards_instead_of_wrapper(monkeypatch, selector):
    driver, wrapper = Mock(), Mock()
    driver.execute_script.return_value = []
    cards = [Mock(), Mock()]
    driver.find_elements.side_effect = lambda _, key: [wrapper] if key == selector else cards
    wrapper.find_elements.return_value = cards
    monkeypatch.setattr(linkedin_parser, "candidate_list", lambda *_: [selector])
    monkeypatch.setattr(linkedin_parser, "is_qa_job", lambda _: True)

    def find_first(card, _, key):
        if key == "title_link":
            link = Mock()
            fields = {"aria-label": "QA Engineer", "href": job(cards.index(card) + 1)["link"]}
            link.get_attribute.side_effect = fields.get
            return link
        return None

    monkeypatch.setattr(linkedin_parser, "find_first", find_first)
    items = linkedin_parser.parse_job_cards(driver, {})
    assert [item["job_id"] for item in items] == ["1", "2"]


@pytest.mark.parametrize("empty_banner", [True, False])
def test_empty_search_and_failed_request_have_different_totals(monkeypatch, empty_banner):
    driver = Mock()
    driver.find_elements.return_value = []
    driver.execute_script.return_value = []
    request = {"url": "offline", "position": "QA", "region": "GE", "tpr": "r3600"}
    monkeypatch.setattr(linkedin_parser, "load_locators", lambda: {})
    monkeypatch.setattr(linkedin_parser, "generate_search_urls", lambda: [request])
    monkeypatch.setattr(linkedin_parser, "has_no_results", lambda *_: empty_banner)
    monkeypatch.setattr(linkedin_parser, "candidate_list", lambda *_: [".card"])
    monkeypatch.setattr(linkedin_parser, "WebDriverWait", Mock())
    monkeypatch.setattr(linkedin_parser, "random_sleep", Mock())
    driver.current_url = "https://www.linkedin.com/jobs/search/"
    sessions = LiveSessionManager()
    progress = Mock()
    result = linkedin_parser.run_linkedin_job_search(42, sessions, tab=driver, max_retries=1, on_progress=progress)
    progress.assert_called_once_with(1, 1)
    assert sessions.is_finished(42)
    if empty_banner:
        assert result["requests_completed"] == result["requests_total"] == 1
        assert result["items"] == []
    else:
        assert "error" in result


def test_incomplete_search_shows_request_count_and_does_not_claim_full_results(app, monkeypatch):
    def partial(tg_id, live_session_manager, on_jobs, on_progress=None, **kwargs):
        on_jobs([job(1)])
        return {"items": [job(1)], "requests_completed": 2, "requests_total": 3}

    monkeypatch.setattr(app, "run_linkedin_job_search", partial)
    app.run_search_async(42, 42, from_auto=True)
    message = app.bot.send_message.call_args.args[1]
    assert "Выполнено запросов: 2/3" in message
    assert "для вас: 1" in message

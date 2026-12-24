"""Порядок подтверждений Telegram и работа кнопок при занятой базе. Без сети."""

from threading import Event, Lock, Thread
from unittest.mock import Mock

import pytest
from telebot import TeleBot, types

from core import callbacks, loading
from core.button_tasks import run_button_task
from core.notifications import CB_DISMISS_INFO
from HR import outreach_callbacks as outreach
from HR.invitations import callbacks as invitations
from vacancies.job_viewer import JobViewer


def tap(data, user=42, query="tap"):
    return types.CallbackQuery.de_json({
        "id": query, "data": data, "chat_instance": "test",
        "from": {"id": user, "is_bot": False, "first_name": "Test"},
        "message": {
            "message_id": 33, "date": 1, "chat": {"id": user, "type": "private"}, "text": "Меню",
        },
    })


def offline_bot(threaded=False):
    bot = TeleBot("12345:offline", threaded=threaded, num_threads=2)
    for method in ("answer_callback_query", "edit_message_text", "edit_message_reply_markup",
                   "send_message", "delete_message"):
        setattr(bot, method, Mock())
    bot.send_message.return_value.message_id = 33
    return bot


@pytest.mark.parametrize("data", [
    "site_linkedin", "site_hh", "cancel_login", "del_linkedin", "del_hh",
    "confirm_del_linkedin", "confirm_del_hh", "cancel_delete", "toggle_auto_linkedin",
    "start_search", "search_new_jobs", "fresh_jobs", "archive_jobs", "open_latest_jobs",
    "job_prev", "job_next", "job_pos", "job_close", invitations.CB_START, outreach.CB_START,
])
def test_button_acknowledged_once_before_io(monkeypatch, data):
    bot = offline_bot()
    order = []
    bot.answer_callback_query.side_effect = lambda *_: order.append("answer")
    for method in (bot.send_message, bot.edit_message_text, bot.edit_message_reply_markup, bot.delete_message):
        method.side_effect = lambda *a, **kw: order.append("telegram") or Mock(message_id=33)

    def operation(result=None):
        return lambda *a, **kw: order.append("work") or result

    site = {"site": "linkedin", "is_linked": True, "auto_search": True, "login": "test"}
    read_site = operation(site)
    read_user = operation({"sites": [] if data.startswith("site_") else [site]})
    monkeypatch.setattr(callbacks, "get_site", read_site)
    monkeypatch.setattr(callbacks, "get_user", read_user)
    monkeypatch.setattr(callbacks, "get_fresh_vacancies", operation([{}]))
    monkeypatch.setattr(callbacks, "get_archive_vacancies", operation([{}]))
    for name in ("clear_site_data", "remember_main_menu", "set_auto_search"):
        monkeypatch.setattr(callbacks, name, operation())
    callbacks.register_delete_callbacks(bot, operation())
    callbacks.register_auto_search_callbacks(bot, operation())
    callbacks.register_search_callbacks(bot, Mock(), operation(), read_user, operation(), operation(True))
    callbacks.register_new_jobs_callback(bot, operation(True), read_site)
    callbacks.register_fresh_jobs_callback(bot, operation())
    callbacks.register_archive_jobs_callback(bot, operation())
    callbacks.register_latest_jobs_callback(bot, operation())
    viewer = JobViewer(bot, Mock())
    viewer.sessions[42] = {"msg_id": 33, "jobs": [{}, {}, {}], "index": 1, "live": False}
    viewer.register_callbacks()
    monkeypatch.setattr(invitations, "get_site", read_site)
    monkeypatch.setattr(outreach, "get_site", read_site)
    service = Mock()
    service.remaining_today.side_effect = operation(10)
    service.recent_summary.side_effect = operation()
    invitations.InvitationFlow(bot, service, Lock()).register()
    outreach.register_outreach_callbacks(bot, service, Lock())

    bot.process_new_callback_query([tap(data)])
    assert order[0] == "answer"
    assert order.count("answer") == 1
    if data != "job_pos":
        assert len(order) > 1


def test_hh_shows_dismissible_notice_without_starting_login():
    bot = offline_bot()
    get_user = Mock(return_value={"sites": []})
    add_site = Mock()
    callbacks.register_search_callbacks(bot, Mock(), add_site, get_user, Mock(), Mock())

    bot.process_new_callback_query([tap("site_hh")])

    get_user.assert_not_called()
    add_site.assert_not_called()
    bot.send_message.assert_called_once()
    notice = bot.send_message.call_args
    assert notice.args == (42, "Эта функция в разработке.")
    [[button]] = notice.kwargs["reply_markup"].keyboard
    assert button.text == "ОК"
    assert button.callback_data == CB_DISMISS_INFO


def test_manual_search_stop_is_private_and_bound_to_one_run():
    bot = offline_bot()
    loading.register_search_stop_callback(bot)
    with loading.search_status(bot, 42, 42, "Вакансии") as (_, jobs):
        code = bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data
        with loading.search_status(bot, 42, 42, "Контакты") as (_, people):
            bot.process_new_callback_query([tap(code, user=43)])
            assert not jobs.is_set()
            bot.process_new_callback_query([tap(code)])
            assert jobs.is_set() and not people.is_set()
    with loading.search_status(bot, 42, 42, "Вакансии") as (_, later):
        bot.process_new_callback_query([tap(code)])
        assert not later.is_set()


@pytest.mark.parametrize("linked, jobs, warning", [
    (False, [{}], "подключите LinkedIn"),
    (True, [], "Нет свежих вакансий"),
])
def test_vacancy_warning_after_ack_does_not_open_viewer(monkeypatch, linked, jobs, warning):
    bot = offline_bot()
    viewer = Mock()
    monkeypatch.setattr(callbacks, "get_site", lambda *_: {"is_linked": linked, "auto_search": True})
    fetch = Mock(return_value=jobs)
    monkeypatch.setattr(callbacks, "get_fresh_vacancies", fetch)
    callbacks.register_fresh_jobs_callback(bot, viewer)
    bot.process_new_callback_query([tap("fresh_jobs")])
    bot.answer_callback_query.assert_called_once_with("tap")
    viewer.assert_not_called()
    assert fetch.called == linked
    notice = bot.send_message.call_args
    assert warning in notice.args[1]
    assert notice.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_DISMISS_INFO


@pytest.mark.parametrize("data", [
    invitations.CB_COUNT + "5", invitations.CB_LOAD_CONTACTS, invitations.CB_CANCEL,
    invitations.CB_PAGE + "2", invitations.CB_PICK + "1", invitations.CB_SEND + "0",
    outreach.CB_CONFIRM, outreach.CB_CANCEL_TEMPLATE, outreach.CB_CANCEL_DRAFT,
])
def test_hr_steps_answer_before_editing_or_launching_work(monkeypatch, data):
    bot = offline_bot()
    network = invitations.InvitationFlow(bot, Mock(), Lock())
    network.register()
    campaign = outreach.OutreachFlow(bot, Mock(), Lock())
    campaign.register()
    order = []
    bot.answer_callback_query.side_effect = lambda *_: order.append("answer")
    for method in (bot.edit_message_text, bot.edit_message_reply_markup):
        method.side_effect = lambda *a, **kw: order.append("edit")
    monkeypatch.setattr(network, "_launch", lambda *_: order.append("launch"))
    monkeypatch.setattr(campaign, "_start_campaign", lambda *_: order.append("launch"))
    campaign._template_prompts[42] = (42, 33)
    campaign._drafts[42] = outreach.Draft("text", [], 33)
    session = invitations.Session(42, "test", 10, 33)
    network._sessions[42] = session
    if data == invitations.CB_LOAD_CONTACTS:
        session.stage = invitations.Stage.OFFER
    elif not data.startswith(invitations.CB_COUNT):
        session.stage = invitations.Stage.PREVIEW
        session.requested = 6
        candidate = Mock(scope="source")
        candidate.member.contact.full_name = "Person"
        candidate.member.contact.profile_url = ""
        candidate.member.contact.headline = "HR"
        session.scan = invitations.Scan(10, {"source": candidate.member.contact}, [candidate] * 6)
        session.selected = set(range(1, 7))
        if data == invitations.CB_CANCEL:
            session.selected.remove(1)
            session.scan.save_pending = lambda _: order.append("cache")
    bot.process_new_callback_query([tap(data)])
    assert order[0] == "answer" and order.count("answer") == 1
    assert len(order) > 1
    if data == invitations.CB_CANCEL:
        assert order == ["answer", "cache", "edit"]


def test_both_stop_buttons_work_while_two_telegram_workers_would_be_busy():
    bot = offline_bot(threaded=True)
    started = {user: Event() for user in (42, 43)}
    answered = {query: Event() for query in ("invite", "outreach")}
    release = Event()
    finished = {user: Event() for user in started}

    def acknowledge(query, *_):
        if query in answered:
            answered[query].set()

    def slow_read(user):
        started[user].set()
        release.wait(5)
        finished[user].set()
        return [{}]

    bot.answer_callback_query.side_effect = acknowledge
    callbacks.register_jobs_source_callback(bot, Mock(), "archive_jobs", slow_read, "Нет вакансий")
    network = invitations.InvitationFlow(bot, Mock(), Lock())
    network.register()
    session = invitations.Session(42, "test", 10, 33, stage=invitations.Stage.WORKING)
    network._sessions[42] = session
    campaign = outreach.OutreachFlow(bot, Mock(), Lock())
    campaign.register()
    stop = Event()
    campaign._stop_events[43] = (stop, 33)
    try:
        bot.process_new_callback_query([tap("archive_jobs", uid, str(uid)) for uid in started])
        assert all(event.wait(2) for event in started.values())
        bot.process_new_callback_query([
            tap(invitations.CB_STOP, 42, "invite"), tap(outreach.CB_STOP, 43, "outreach"),
        ])
        assert all(event.wait(1) for event in answered.values())
        assert session.stop.is_set() and stop.is_set()
        assert not any(event.is_set() for event in finished.values())
    finally:
        release.set()
        bot.stop_bot()


@pytest.mark.parametrize("flow", ["search", "campaign"])
def test_stop_while_waiting_for_browser_ends_animation_without_starting_work(monkeypatch, flow):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    bot, service, browser = offline_bot(), Mock(), Lock()
    waiting = Event()

    def edit(text, *args, **kwargs):
        if "Жду освобождения браузера" in text:
            waiting.set()

    bot.edit_message_text.side_effect = edit
    if flow == "search":
        handler = invitations.InvitationFlow(bot, service, browser)
        session = invitations.Session(42, "test", 10, 33, stage=invitations.Stage.WORKING, requested=5)
        handler._sessions[42] = session
        task = Thread(target=handler._run, args=(42, session), daemon=True)
        stop = invitations.CB_STOP
    else:
        handler = outreach.OutreachFlow(bot, service, browser)
        draft = outreach.Draft("Hi", [Mock()], 32)
        task = Thread(target=handler._send, args=(42, 42, draft, 33), daemon=True)
        stop = outreach.CB_STOP
    handler.register()

    with browser:
        task.start()
        assert waiting.wait(2)
        assert bot.edit_message_text.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data == stop
        bot.process_new_callback_query([tap(stop)])
        task.join(timeout=2)
        assert not task.is_alive() and browser.locked()
    service.find_candidates.assert_not_called()
    service.send_campaign.assert_not_called()
    result = bot.edit_message_text.call_args
    assert "остановлен" in result.args[0].lower()
    assert result.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_DISMISS_INFO


def test_user_actions_stay_ordered_and_a_failure_does_not_block_the_next():
    bot = offline_bot(threaded=True)
    busy, release, done = Event(), Event(), Event()
    order = []

    def first():
        busy.set()
        release.wait(4)
        order.append(1)
        raise ConnectionError()

    def second():
        order.append(2)
        done.set()

    try:
        run_button_task(bot, 42, first)
        assert busy.wait(1)
        run_button_task(bot, 42, second)
        assert not done.is_set()
        release.set()
        assert done.wait(2) and order == [1, 2]
    finally:
        release.set()
        bot.stop_bot()


def test_double_confirmation_while_campaign_is_starting_accepts_only_one_draft(monkeypatch):
    bot = offline_bot(threaded=True)
    flow = outreach.OutreachFlow(bot, Mock(), Lock())
    flow.register()
    flow._drafts[42] = outreach.Draft("draft", [], 33)
    started, release, second_ack = Event(), Event(), Event()

    def answer(query, *_):
        if query == "second":
            second_ack.set()

    def launch(*_):
        started.set()
        release.wait(4)

    bot.answer_callback_query.side_effect = answer
    start = Mock(side_effect=launch)
    monkeypatch.setattr(flow, "_start_campaign", start)
    try:
        bot.process_new_callback_query([tap(outreach.CB_CONFIRM)])
        assert started.wait(1)
        bot.process_new_callback_query([tap(outreach.CB_CONFIRM, query="second")])
        assert second_ack.wait(1)
        assert 42 not in flow._drafts and flow._is_busy(42)
        assert bot.answer_callback_query.call_count == 2
        start.assert_called_once()
    finally:
        release.set()
        bot.stop_bot()

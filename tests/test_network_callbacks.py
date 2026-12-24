"""Права доступа и выбор получателей в Telegram без сетевых вызовов."""

import threading
from dataclasses import replace
from unittest.mock import ANY, Mock

import pytest
from telebot import TeleBot, types

from core import loading
from core.notifications import CB_DISMISS_INFO
from HR.invitations import callbacks
from HR.invitations.cards import Member
from HR.invitations.linkedin import SearchError
from HR.invitations.service import Candidate, Report, Scan
from HR.outreach_models import Contact


@pytest.mark.parametrize("linked,auto", [(False, False), (False, True), (True, False), (True, True)])
def test_network_menu_requires_linkedin_only(monkeypatch, linked, auto):
    monkeypatch.setenv("BOT_TOKEN", "12345:offline")
    import bot

    sites = [
        {"site": "linkedin", "is_linked": linked, "auto_search": auto},
        {"site": "hh", "is_linked": True},
    ]
    monkeypatch.setattr(bot, "get_user", lambda _: {"sites": sites})
    monkeypatch.setattr(bot, "get_fresh_vacancies_count", lambda: 0)
    buttons = {b.callback_data: b.text for row in bot.build_sites_keyboard(42).keyboard for b in row}
    assert buttons.get(callbacks.CB_START) == ("Расширить сеть контактов" if linked else None)
    assert (bot.HR_OUTREACH_CALLBACK in buttons) == linked


@pytest.fixture
def flow(monkeypatch):
    bot = TeleBot("12345:offline", threaded=False)
    for name in ("send_message", "answer_callback_query", "edit_message_text", "edit_message_reply_markup"):
        monkeypatch.setattr(bot, name, Mock())
    bot.send_message.return_value.message_id = 11
    account = {"is_linked": True, "login": "test"}
    monkeypatch.setattr(callbacks, "get_site", lambda *_: account)
    service = Mock()
    service.remaining_today.return_value = 350
    source = Contact("HR <Source>", "https://www.linkedin.com/in/source", "HR")
    candidates = [
        Candidate(Member(str(n), Contact(f"Test {n}", "", "People & Culture")), "page", "first")
        for n in (1, 2)
    ]
    service.find_candidates.return_value = Scan(350, {"first": source}, candidates, 1)
    service.send.return_value = Report(sent=1)
    handler = callbacks.InvitationFlow(bot, service, threading.Lock())
    monkeypatch.setattr(handler, "_launch", handler._run)
    handler.register()

    def click(data, message=11, user=42, chat=42):
        query = types.CallbackQuery.de_json({
            "id": "tap", "chat_instance": "a", "data": data,
            "from": {"id": user, "is_bot": False, "first_name": "Test"},
            "message": {
                "message_id": message, "date": 1, "chat": {"id": chat, "type": "private"},
                "text": "Сеть",
            },
        })
        bot.process_new_callback_query([query])

    return click, bot, service, account


def begin(click, amount=5):
    click(callbacks.CB_START)
    click(callbacks.CB_COUNT + str(amount))


def reply(bot, text, user=42, chat=42, message=12):
    bot.process_new_messages([types.Message.de_json({
        "message_id": message, "date": 1, "chat": {"id": chat, "type": "private"},
        "from": {"id": user, "is_bot": False, "first_name": "Test"}, "text": text,
    })])


def test_unlinked_account_cannot_use_old_menu(flow):
    click, bot, service, account = flow
    account["is_linked"] = False
    click(callbacks.CB_START)
    service.find_candidates.assert_not_called()
    service.remaining_today.assert_not_called()
    bot.answer_callback_query.assert_called_once_with("tap")
    assert "подключите LinkedIn" in bot.send_message.call_args.args[1]


def test_amount_prompt_and_cancel_before_starting_search(flow):
    click, bot, service, _ = flow
    click(callbacks.CB_START)
    prompt = bot.send_message.call_args
    assert "Скольким HR" in prompt.args[1] and "от 1 до 350" in prompt.args[1]
    buttons = {b.text: b.callback_data for row in prompt.kwargs["reply_markup"].keyboard for b in row}
    assert buttons["350"] == callbacks.CB_COUNT + "350"
    service.find_candidates.assert_not_called()
    click(buttons["Отмена"])
    assert "Отменено" in bot.edit_message_text.call_args.args[0]
    click(buttons["350"])
    reply(bot, "12")
    service.find_candidates.assert_not_called()
    service.send.assert_not_called()
    begin(click, 350)
    assert service.find_candidates.call_args.kwargs["requested"] == 350


def test_typed_amount_only_from_current_user_and_only_once(flow):
    click, bot, service, _ = flow
    click(callbacks.CB_START)
    reply(bot, "7", user=99)
    reply(bot, "7", chat=99)
    reply(bot, "7", message=9)
    click(callbacks.CB_LOAD_CONTACTS)
    click(callbacks.CB_COUNT + "5", message=9)
    service.find_candidates.assert_not_called()
    reply(bot, "  37 ")
    click(callbacks.CB_COUNT + "10")
    reply(bot, "6")
    service.find_candidates.assert_called_once()
    assert service.find_candidates.call_args.kwargs["requested"] == 37
    service.send.assert_not_called()


def test_count_cannot_be_used_as_an_outreach_template_and_cancel_leaves_later_input_alone(flow):
    click, bot, service, _ = flow
    previous, following = Mock(), Mock()
    bot.register_next_step_handler_by_chat_id(42, previous)
    click(callbacks.CB_START)
    reply(bot, "16")
    previous.assert_not_called()
    assert service.find_candidates.call_args.kwargs["requested"] == 16
    click(callbacks.CB_START)
    bot.register_next_step_handler_by_chat_id(42, following)
    click(callbacks.CB_CANCEL)
    reply(bot, "Новое сообщение")
    following.assert_called_once()
    service.find_candidates.assert_called_once()


@pytest.mark.parametrize("value", ["0", "-1", "12.5", "HR", "351", "9" * 4000])
def test_bad_amount_reprompts_and_cancel_still_works(flow, value):
    click, bot, service, _ = flow
    click(callbacks.CB_START)
    bot.send_message.return_value.message_id = 13
    reply(bot, value)
    assert "от 1 до 350" in bot.send_message.call_args.args[1]
    cancel = bot.send_message.call_args.kwargs["reply_markup"].keyboard[-1][0]
    assert cancel.callback_data == callbacks.CB_CANCEL
    click(callbacks.CB_COUNT + "10", message=11)
    click(cancel.callback_data, message=13)
    reply(bot, "2", message=14)
    service.find_candidates.assert_not_called()


def test_quota_shrinks_choices_and_can_be_exhausted(flow):
    click, bot, service, _ = flow
    service.remaining_today.return_value = 7
    click(callbacks.CB_START)
    prompt = bot.send_message.call_args
    assert "7 из 350" in prompt.args[1]
    assert [b.text for row in prompt.kwargs["reply_markup"].keyboard for b in row] == ["1", "5", "7", "Отмена"]
    click(callbacks.CB_COUNT + "8")
    reply(bot, "8")
    service.find_candidates.assert_not_called()
    reply(bot, "7", message=14)
    assert service.find_candidates.call_args.kwargs["requested"] == 7
    service.remaining_today.return_value = 0
    click(callbacks.CB_START)
    assert "исчерпан" in bot.send_message.call_args.args[1]
    click(callbacks.CB_COUNT + "1")
    service.find_candidates.assert_called_once()
    service.send.assert_not_called()


def test_linkedin_changed_while_waiting_for_count(flow):
    click, bot, service, account = flow
    click(callbacks.CB_START)
    account["login"] = "another"
    reply(bot, "20")
    assert "изменился" in bot.edit_message_text.call_args.args[0]
    service.find_candidates.assert_not_called()


def test_large_selection_is_paginated_and_one_confirmation_covers_all_pages(flow):
    click, bot, service, _ = flow
    scan = service.find_candidates.return_value
    scan.candidates = [
        Candidate(Member(str(n), Contact(f"Test {n}", "", "HR Manager")), "page", "first")
        for n in range(1, 351)
    ]
    begin(click, 350)
    preview = bot.edit_message_text.call_args
    assert "Страница 1 из 70" in preview.args[0] and "Test 6" not in preview.args[0]
    rows = preview.kwargs["reply_markup"].keyboard
    original = rows[-2][0].callback_data
    assert all(len(b.callback_data.encode()) <= 64 for row in rows for b in row)
    assert "(350)" in rows[-2][0].text
    click(callbacks.CB_PICK + "1")
    click(rows[1][0].callback_data)
    assert "Страница 2 из 70" in bot.edit_message_text.call_args.args[0]
    click(callbacks.CB_PICK + "1")  # Кнопка с предыдущей страницы.
    click(callbacks.CB_PICK + "7")
    click(callbacks.CB_PAGE + "1")
    rows = bot.edit_message_text.call_args.kwargs["reply_markup"].keyboard
    assert "✅" not in rows[0][0].text and "(348)" in rows[-2][0].text
    click(original)
    service.send.assert_not_called()
    click(rows[-2][0].callback_data)
    click(rows[-2][0].callback_data)
    service.send.assert_called_once()
    assert [int(c.member.member_id) for c in service.send.call_args.args[1]] == [
        n for n in range(1, 351) if n not in (1, 7)
    ]


def test_partial_preview_warns_and_waits_for_confirmation(flow):
    click, bot, service, _ = flow
    scan = service.find_candidates.return_value
    scan.warning = "Не удалось загрузить следующую страницу контактов."
    begin(click)
    preview = bot.edit_message_text.call_args
    assert scan.warning in preview.args[0] and "Test 1" in preview.args[0]
    assert preview.kwargs["reply_markup"].keyboard[1][0].callback_data.startswith(callbacks.CB_SEND)
    assert "Найдено HR: 2 из 5" in preview.args[0]
    service.send.assert_not_called()


def test_combined_preview_groups_by_mutual_contact_and_sends_only_selected(flow):
    click, bot, service, _ = flow
    scan = service.find_candidates.return_value
    scan.networks["second"] = Contact("Other & Co", "https://www.linkedin.com/in/other")
    scan.candidates[1] = replace(scan.candidates[1], scope="second")
    begin(click, 10)
    text = bot.edit_message_text.call_args.args[0]
    assert "Проверено сетей HR: 2" in text and "Найдено HR: 2 из 10" in text
    assert "профили для поиска закончились" in text
    assert text.index("HR &lt;Source&gt;") < text.index("Test 1") < text.index("Other &amp; Co") < text.index("Test 2")
    service.send.assert_not_called()
    click(callbacks.CB_PICK + "1")
    confirm = bot.edit_message_reply_markup.call_args.kwargs["reply_markup"].keyboard[-2][0]
    click(confirm.callback_data)
    assert service.send.call_args.args[1] == [scan.candidates[1]]
    assert service.find_candidates.call_count == 1


def test_no_matches_in_several_networks_never_triggers_personal_contacts_offer(flow):
    click, bot, service, _ = flow
    scan = service.find_candidates.return_value
    scan.networks["second"] = Contact("Other", "https://www.linkedin.com/in/other")
    scan.candidates.clear()
    begin(click)
    text = bot.edit_message_text.call_args.args[0]
    assert "Проверено сетей HR: 2" in text and "не нашёл" in text
    click(callbacks.CB_LOAD_CONTACTS)
    service.find_candidates.assert_called_once()
    service.send.assert_not_called()


def test_search_error_logs_reason_without_logging_raw_driver_errors(flow, monkeypatch):
    click, bot, service, _ = flow
    log = Mock()
    monkeypatch.setattr(callbacks, "log", log)
    reason = "Не удалось прочитать карточки в списке контактов HR."
    service.find_candidates.side_effect = [SearchError(reason), RuntimeError("private details")]
    begin(click)
    assert reason in log.call_args.args[0] and "SearchError" in log.call_args.args[0]
    assert bot.edit_message_text.call_args.args[0] == reason
    begin(click)
    assert "private details" not in log.call_args.args[0]
    assert "private details" not in bot.edit_message_text.call_args.args[0]


def test_preview_and_only_current_selection_can_send_once(flow):
    click, bot, service, _ = flow
    begin(click)
    preview = bot.edit_message_text.call_args
    assert "HR &lt;Source&gt;" in preview.args[0] and "People &amp; Culture" in preview.args[0]
    assert 'href=""' not in preview.args[0]
    confirm_both = preview.kwargs["reply_markup"].keyboard[1][0].callback_data
    click(callbacks.CB_PICK + "1")
    confirm_one = bot.edit_message_reply_markup.call_args.kwargs["reply_markup"].keyboard[1][0].callback_data
    click(confirm_both)
    click(confirm_one, message=99)
    click(confirm_one, user=99)
    click(confirm_one, chat=99)
    service.send.assert_not_called()
    click(confirm_one)
    click(confirm_one)
    service.send.assert_called_once()
    assert service.send.call_args.args[1] == service.find_candidates.return_value.candidates[1:]
    assert "отправлено: 1 из 1" in bot.edit_message_text.call_args.args[0]


def test_confirmation_explains_replacement_and_reports_successes_and_uncertain_attempts(flow):
    click, bot, service, _ = flow
    begin(click)
    preview = bot.edit_message_text.call_args
    assert "на замену" in preview.args[0] and "фактических отправок может быть больше" in preview.args[0]
    button = preview.kwargs["reply_markup"].keyboard[-2][0]
    assert "с заменой (2)" in button.text
    service.send.return_value = Report(
        sent=2, replacements=1, skipped=1, unconfirmed=[Contact("Test 1", ""), Contact("Test 3", "")],
    )
    click(button.callback_data)
    assert service.send.call_args.kwargs["scan"] is service.find_candidates.return_value
    result = bot.edit_message_text.call_args.args[0]
    assert "отправлено: 2 из 2" in result and "на замену: 1" in result
    assert "Без подтверждения: 2" in result and "Test 1, Test 3" in result
    assert "остановлена" not in result and "До цели осталось" not in result


def test_summary_never_subtracts_unsuccessful_replacements_from_goal():
    report = Report(sent=1, skipped=45, unconfirmed=[Contact("X" * 100, "") for _ in range(300)])
    summary = callbacks._summary(report, 5, False)
    assert "До цели осталось: 4" in summary and "Подходящие HR закончились" in summary
    assert "Без подтверждения: 300" in summary and len(summary) < 4096
    assert "закончились" not in callbacks._summary(report, 5, True)


@pytest.mark.parametrize("action", ["unlink", "switch", "cancel"])
def test_cancel_or_account_change_invalidates_confirmation(flow, action):
    click, bot, service, account = flow
    begin(click)
    confirm = bot.edit_message_text.call_args.kwargs["reply_markup"].keyboard[1][0].callback_data
    if action == "unlink":
        account["is_linked"] = False
    elif action == "switch":
        account["login"] = "other"
    else:
        click(callbacks.CB_CANCEL)
    click(confirm)
    service.send.assert_not_called()


def test_preview_cancel_keeps_selected_and_restored_list_requires_new_confirmation(flow):
    click, bot, service, _ = flow
    scan = service.find_candidates.return_value
    scan.save_pending = Mock(side_effect=lambda _: bot.answer_callback_query.assert_called_once_with("tap"))
    scan.saved = 1
    begin(click, 2)
    click(callbacks.CB_PICK + "1")
    bot.answer_callback_query.reset_mock()
    click(callbacks.CB_CANCEL)
    scan.save_pending.assert_called_once_with([scan.candidates[1]])
    assert "Сохранил HR для следующего запуска: 1" in bot.edit_message_text.call_args.args[0]
    scan.candidates = scan.candidates[1:]
    scan.cached, scan.pages = 1, 0
    bot.send_message.return_value.message_id = 20
    click(callbacks.CB_START)
    click(callbacks.CB_COUNT + "1", message=20)
    assert "Из сохранённого списка: 1" in bot.edit_message_text.call_args.args[0]
    click(callbacks.CB_SEND + "0", message=11)
    service.send.assert_not_called()
    click(callbacks.CB_SEND + "0", message=20)
    service.send.assert_called_once()


def test_user_can_stop_search_and_start_another(flow):
    click, bot, service, _ = flow

    def search(_uid, stop, *, requested, load_contacts, on_progress):
        assert not load_contacts and requested == 5
        click(callbacks.CB_START)
        click(callbacks.CB_STOP)
        assert stop.is_set()
        return Scan(10)

    service.find_candidates.side_effect = search
    begin(click)
    assert "Поиск остановлен" in bot.edit_message_text.call_args.args[0]
    service.find_candidates.side_effect = None
    begin(click)
    assert service.find_candidates.call_count == 2
    service.send.assert_not_called()


def test_animated_search_and_invites_keep_stop_until_preview_or_summary(flow, monkeypatch):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    click, bot, service, _ = flow
    searching, replacing = threading.Event(), threading.Event()

    def edit(text, *args, **kwargs):
        if "Найдено HR: 1 из 2" in text:
            searching.set()
        if "Ищу замену" in text:
            replacing.set()

    def search(uid, stop, *, requested, load_contacts, on_progress):
        on_progress(3, 1, requested, 2)
        assert searching.wait(2)
        return service.find_candidates.return_value

    def send(uid, recipients, stop, on_progress, *, scan):
        on_progress(2, 2, Report(sent=1, unconfirmed=[Contact("Test", "")]))
        assert replacing.wait(2)
        return Report(sent=2, replacements=1)

    bot.edit_message_text.side_effect = edit
    service.find_candidates.side_effect = search
    service.send.side_effect = send
    begin(click, 2)
    *frames, preview = bot.edit_message_text.call_args_list
    assert len(frames) >= 2
    assert "Проверено профилей: 2" in frames[-1].args[0]
    assert "Проверено страниц: 3" in frames[-1].args[0]
    assert "<code>" not in preview.args[0]
    service.send.assert_not_called()

    bot.edit_message_text.reset_mock()
    click(preview.kwargs["reply_markup"].keyboard[-2][0].callback_data)
    *sent, result = bot.edit_message_text.call_args_list
    assert len(sent) >= 2
    assert "Приглашений отправлено: 1 из 2" in sent[-1].args[0]
    assert "Без подтверждения: 1" in sent[-1].args[0]
    for frame in frames + sent:
        assert frame.args[1:] == (42, 11)
        assert frame.kwargs["reply_markup"].keyboard[0][0].callback_data == callbacks.CB_STOP
        assert frame.kwargs["parse_mode"] == "HTML" and "<code>" in frame.args[0]
    assert "Приглашений отправлено: 2 из 2" in result.args[0] and "<code>" not in result.args[0]
    assert result.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_DISMISS_INFO


def test_no_invites_when_telegram_cannot_show_stop_button(flow):
    click, bot, service, _ = flow
    begin(click)
    bot.edit_message_text.side_effect = [ConnectionResetError(), None]
    click(callbacks.CB_SEND + "0")
    service.send.assert_not_called()
    assert "Не удалось завершить" in bot.edit_message_text.call_args.args[0]


def test_personal_contacts_require_explicit_current_button(flow):
    click, bot, service, _ = flow
    service.find_candidates.side_effect = [Scan(10), service.find_candidates.return_value]
    begin(click, 25)
    assert service.find_candidates.call_args.kwargs == {"load_contacts": False, "requested": 25, "on_progress": ANY}
    button = bot.edit_message_text.call_args.kwargs["reply_markup"].keyboard[0][0]
    assert button.text == "Загрузить мои контакты"
    click(button.callback_data, message=99)
    click(button.callback_data, user=99)
    service.find_candidates.assert_called_once()
    click(button.callback_data)
    click(button.callback_data)
    assert service.find_candidates.call_count == 2
    assert service.find_candidates.call_args.kwargs == {"load_contacts": True, "requested": 25, "on_progress": ANY}
    service.send.assert_not_called()


def test_cancel_blocks_old_load_contacts_button(flow):
    click, _, service, _ = flow
    service.find_candidates.return_value = Scan(10)
    begin(click)
    click(callbacks.CB_CANCEL)
    click(callbacks.CB_LOAD_CONTACTS)
    service.find_candidates.assert_called_once()


def test_failed_preview_leaves_no_active_confirmation_and_can_be_retried(flow):
    click, bot, service, _ = flow
    bot.edit_message_text.side_effect = [None, ConnectionError(), None]
    begin(click)
    click(callbacks.CB_SEND + "0")
    service.send.assert_not_called()
    bot.edit_message_text.side_effect = None
    begin(click)
    assert service.find_candidates.call_count == 2

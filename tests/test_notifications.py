"""Проверки кнопки «ОК» через диспетчер pyTelegramBotAPI без сети."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import Mock, call

import pytest
from telebot import TeleBot, types
from telebot.apihelper import ApiTelegramException

from core import notifications
from core.notifications import CB_DISMISS_INFO, info_keyboard, register_info_callback, send_info
from HR.invitations.callbacks import InvitationFlow, Session, _summary
from HR.invitations.service import Report


@pytest.fixture
def removals(monkeypatch):
    jobs = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        executor = Mock()
        executor.submit.side_effect = lambda *args: jobs.append(pool.submit(*args))
        monkeypatch.setattr(notifications, "ThreadPoolExecutor", lambda **kwargs: executor)
        yield jobs
    for job in jobs:
        job.result()


@pytest.fixture
def bot(removals):
    bot = TeleBot("12345:offline", threaded=False)
    bot.send_message = Mock()
    bot.delete_message = Mock()
    bot.edit_message_text = Mock()
    bot.edit_message_reply_markup = Mock()
    bot.answer_callback_query = Mock()
    register_info_callback(bot)
    return bot


def click(markup):
    return types.CallbackQuery.de_json({
        "id": "tap",
        "from": {"id": 42, "is_bot": False, "first_name": "Test"},
        "chat_instance": "chat",
        "message": {
            "message_id": 77,
            "date": 100,
            "chat": {"id": 42, "type": "private"},
            "text": "Уведомление",
            "reply_markup": markup.to_dict(),
        },
        "data": CB_DISMISS_INFO,
    })


def test_ok_deletes_only_selected_notice_and_keeps_pending_input(bot, removals):
    send_info(bot, 42, "Сводка")
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    query = click(markup)
    on_template = Mock()
    bot.register_next_step_handler_by_chat_id(42, on_template)

    bot.process_new_callback_query([query])

    removals[0].result(timeout=2)
    bot.delete_message.assert_called_once_with(42, 77, timeout=notifications.NOTICE_TIMEOUT)
    bot.answer_callback_query.assert_called_once_with("tap")
    bot.send_message.assert_called_once()
    message = types.Message.de_json({
        "message_id": 79, "date": 101, "chat": {"id": 42, "type": "private"}, "text": "Hi",
    })
    bot.process_new_messages([message])
    on_template.assert_called_once_with(message)


@pytest.mark.parametrize("stale", ["other", "missing", "mixed"])
def test_outdated_or_unavailable_notice_cannot_delete_active_message(bot, removals, stale):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Остановить", callback_data="hr_outreach_stop"))
    if stale == "mixed":
        markup.add(types.InlineKeyboardButton("ОК", callback_data=CB_DISMISS_INFO))
    query = click(markup)
    if stale == "missing":
        query.message = None

    bot.process_new_callback_query([query])

    assert not removals
    bot.delete_message.assert_not_called()
    bot.answer_callback_query.assert_called_once()
    bot.send_message.assert_not_called()


def test_invitation_summary_answers_each_tap_before_slow_deletion_finishes(bot, removals):
    service = Mock()
    flow = InvitationFlow(bot, service, Lock())
    flow.register()
    flow._finish(Session(42, "test", 350, message_id=77), _summary(Report(sent=50), 50, False))
    summary = bot.edit_message_text.call_args
    markup = summary.kwargs["reply_markup"]
    assert "Приглашений отправлено: 50 из 50" in summary.args[0]
    assert markup.keyboard[0][0].text == "ОК"
    started, release = Event(), Event()

    def slow_delete(*args, **kwargs):
        bot.answer_callback_query.assert_called_once_with("tap")
        started.set()
        assert release.wait(3)

    bot.delete_message.side_effect = slow_delete
    try:
        bot.process_new_callback_query([click(markup)])
        assert started.wait(2) and not removals[0].done()
        second = click(markup)
        second.id = "tap-again"
        bot.process_new_callback_query([second])
        assert bot.answer_callback_query.call_args_list == [call("tap"), call("tap-again")]
        assert len(removals) == bot.delete_message.call_count == 1
        service.send.assert_not_called()
    finally:
        release.set()
    removals[0].result(timeout=2)
    bot.edit_message_reply_markup.assert_not_called()


def test_failed_deletion_offers_retry_on_the_same_notice(bot, removals):
    bot.delete_message.side_effect = RuntimeError("message can't be deleted")
    bot.process_new_callback_query([click(info_keyboard())])
    removals[0].result(timeout=2)

    bot.answer_callback_query.assert_called_once_with("tap")
    retry = bot.edit_message_reply_markup.call_args
    assert retry.args == (42, 77)
    markup = retry.kwargs["reply_markup"]
    assert "Повторить" in markup.keyboard[0][0].text
    bot.delete_message.side_effect = None
    bot.process_new_callback_query([click(markup)])
    removals[1].result(timeout=2)
    assert bot.delete_message.call_count == 2
    bot.edit_message_text.assert_not_called()
    bot.send_message.assert_not_called()


def test_late_callback_and_already_deleted_message_do_not_interrupt_polling(bot, removals, capsys):
    bot.answer_callback_query.side_effect = RuntimeError("private details")
    bot.delete_message.side_effect = ApiTelegramException("deleteMessage", None, {
        "error_code": 400, "description": "Bad Request: message to delete not found",
    })
    bot.process_new_callback_query([click(info_keyboard())])
    removals[0].result(timeout=2)
    bot.delete_message.assert_called_once_with(42, 77, timeout=notifications.NOTICE_TIMEOUT)
    bot.edit_message_reply_markup.assert_not_called()
    bot.send_message.assert_not_called()
    assert "private details" not in capsys.readouterr().out

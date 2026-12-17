"""Проверки кнопки «ОК» через диспетчер pyTelegramBotAPI без сети."""

from unittest.mock import Mock

import pytest
from telebot import TeleBot, types

from core.notifications import CB_DISMISS_INFO, info_keyboard, register_info_callback, send_info


@pytest.fixture
def bot():
    bot = TeleBot("12345:offline", threaded=False)
    bot.send_message = Mock()
    bot.delete_message = Mock()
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


def test_ok_deletes_only_selected_notice_and_keeps_pending_input(bot):
    send_info(bot, 42, "Сводка")
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    query = click(markup)
    on_template = Mock()
    bot.register_next_step_handler_by_chat_id(42, on_template)

    bot.process_new_callback_query([query])

    bot.delete_message.assert_called_once_with(42, 77)
    bot.answer_callback_query.assert_called_once_with("tap")
    bot.send_message.assert_called_once()
    message = types.Message.de_json({
        "message_id": 79, "date": 101, "chat": {"id": 42, "type": "private"}, "text": "Hi",
    })
    bot.process_new_messages([message])
    on_template.assert_called_once_with(message)


@pytest.mark.parametrize("stale", [True, False])
def test_outdated_or_unavailable_notice_cannot_delete_active_message(bot, stale):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Остановить", callback_data="hr_outreach_stop"))
    query = click(markup)
    if not stale:
        query.message = None

    bot.process_new_callback_query([query])

    bot.delete_message.assert_not_called()
    bot.answer_callback_query.assert_called_once()
    bot.send_message.assert_not_called()


def test_failed_deletion_only_shows_a_popup(bot):
    bot.delete_message.side_effect = RuntimeError("message can't be deleted")
    bot.process_new_callback_query([click(info_keyboard())])

    bot.delete_message.assert_called_once_with(42, 77)
    bot.answer_callback_query.assert_called_once_with("tap", "Не удалось удалить сообщение.")
    bot.send_message.assert_not_called()

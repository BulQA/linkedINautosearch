"""Информационные сообщения Telegram, которые можно убрать из чата."""

from telebot import types

from core.console import log


CB_DISMISS_INFO = "dismiss_info"


def info_keyboard() -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton("ОК", callback_data=CB_DISMISS_INFO))
    return keyboard


def send_info(bot, chat_id, text, **kwargs):
    return bot.send_message(chat_id, text, reply_markup=info_keyboard(), **kwargs)


def register_info_callback(bot):
    @bot.callback_query_handler(func=lambda call: call.data == CB_DISMISS_INFO)
    def dismiss_info(call):
        message = call.message
        # Устаревшее нажатие не должно удалять меню или активный шаг.
        markup = getattr(message, "reply_markup", None)
        if not markup or not any(
            button.callback_data == CB_DISMISS_INFO
            for row in markup.keyboard for button in row
        ):
            bot.answer_callback_query(call.id, "Эта кнопка уже недоступна.")
            return

        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception as error:
            log(f"Не удалось удалить уведомление: {error}")
            bot.answer_callback_query(call.id, "Не удалось удалить сообщение.")
            return

        bot.answer_callback_query(call.id)

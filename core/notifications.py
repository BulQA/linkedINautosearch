"""Информационные сообщения Telegram, которые можно убрать из чата."""

from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic

from telebot import types
from telebot.apihelper import ApiTelegramException

from core.console import log


CB_DISMISS_INFO = "dismiss_info"
NOTICE_TIMEOUT = 3


def info_keyboard(label: str = "ОК") -> types.InlineKeyboardMarkup:
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton(label, callback_data=CB_DISMISS_INFO))
    return keyboard


def send_info(bot, chat_id, text, **kwargs):
    return bot.send_message(chat_id, text, reply_markup=info_keyboard(), **kwargs)


def _answer(bot, query_id, *args):
    started = monotonic()
    try:
        bot.answer_callback_query(query_id, *args)
    except Exception as error:
        # Даже если Telegram уже закрыл запрос, уведомление всё ещё можно удалить.
        log(f"Не удалось подтвердить нажатие «ОК». {type(error).__name__}")
    elapsed = monotonic() - started
    if elapsed >= 1:
        log(f"Ответ Telegram на нажатие «ОК» занял {elapsed:.1f} с.")


def _delete_notice(bot, chat_id, message_id):
    started = monotonic()
    try:
        bot.delete_message(chat_id, message_id, timeout=NOTICE_TIMEOUT)
    except Exception as error:
        if (isinstance(error, ApiTelegramException) and error.error_code == 400
                and "message to delete not found" in error.description.lower()):
            return
        log(f"Не удалось удалить уведомление. {type(error).__name__}")
        # На нажатие уже ответили. Оставляем сводку и предлагаем повторить на месте.
        try:
            bot.edit_message_reply_markup(
                chat_id, message_id, reply_markup=info_keyboard("Не удалось удалить · Повторить"),
                timeout=NOTICE_TIMEOUT,
            )
        except Exception as error:
            log(f"Не удалось обновить кнопку «ОК». {type(error).__name__}")
        return
    elapsed = monotonic() - started
    if elapsed >= 1:
        log(f"Удаление уведомления Telegram заняло {elapsed:.1f} с.")


def register_info_callback(bot):
    workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="notice-delete")
    pending = set()
    lock = Lock()

    def remove(key):
        try:
            _delete_notice(bot, *key)
        finally:
            with lock:
                pending.discard(key)

    @bot.callback_query_handler(func=lambda call: call.data == CB_DISMISS_INFO)
    def dismiss_info(call):
        message = call.message
        # Устаревшее нажатие не должно удалять меню или активный шаг.
        markup = getattr(message, "reply_markup", None)
        if (not markup or len(markup.keyboard) != 1 or len(markup.keyboard[0]) != 1
                or markup.keyboard[0][0].callback_data != CB_DISMISS_INFO):
            _answer(bot, call.id, "Эта кнопка уже недоступна.")
            return

        key = (message.chat.id, message.message_id)
        with lock:
            first = key not in pending
            pending.add(key)
        _answer(bot, call.id)
        if first:
            workers.submit(remove, key)

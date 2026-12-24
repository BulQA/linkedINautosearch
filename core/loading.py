"""Один анимированный статус Telegram на всё время операции."""

import html
import threading
from contextlib import contextmanager
from time import monotonic
from uuid import uuid4

from telebot import types
from telebot.apihelper import ApiTelegramException

from core.console import log
from core.notifications import info_keyboard


FRAME_SECONDS = 1.5
REQUEST_TIMEOUT = 3
STOP_SEARCH = "stop_search:"
_searches = {}
_search_lock = threading.Lock()
FRAMES = tuple(
    " ".join("●" if i == position else "○" for i in range(5))
    for position in (0, 1, 2, 3, 4, 3, 2, 1)
)


def loading_frame(title, details="", *, step=0, elapsed=0):
    minutes, seconds = divmod(int(elapsed), 60)
    indicator = FRAMES[step % len(FRAMES)]
    text = f"<b>{html.escape(title)}</b>\n<code>{indicator}   {minutes:02d}:{seconds:02d}</code>"
    return text + (f"\n\n{html.escape(details)}" if details else "")


def register_search_stop_callback(bot):
    @bot.callback_query_handler(func=lambda call: call.data.startswith(STOP_SEARCH))
    def stop_search(call):
        key = (call.from_user.id, call.message.chat.id, call.data)
        with _search_lock:
            stop = _searches.get(key)
            if stop:
                stop.set()
        bot.answer_callback_query(call.id, "Останавливаю поиск…" if stop else "Поиск уже завершён.")


@contextmanager
def search_status(bot, chat_id, tg_id, title, details=""):
    """У каждой ручной операции своя кнопка. Старая не остановит следующий запуск."""
    code = STOP_SEARCH + uuid4().hex
    key = (tg_id, chat_id, code)
    stop = threading.Event()
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton("⏹ Остановить поиск", callback_data=code))
    with _search_lock:
        _searches[key] = stop
    try:
        with Loading(bot, chat_id, title, details=details, reply_markup=keyboard, stop_event=stop) as status:
            yield status, stop
    finally:
        with _search_lock:
            _searches.pop(key, None)


class Loading:
    """Временное сообщение удаляем. Существующее оставляем под результат и его кнопки."""

    def __init__(self, bot, chat_id, title, *, details="", message_id=None,
                 reply_markup=None, stop_event=None, already_shown=False):
        self._bot = bot
        self._chat_id = chat_id
        self._message_id = message_id
        self._temporary = message_id is None
        self._already_shown = already_shown
        self._options = dict(parse_mode="HTML", reply_markup=reply_markup, timeout=REQUEST_TIMEOUT)
        self._stop_event = stop_event
        self._done = threading.Event()
        self._worker = None
        self._content = (title, details)

    def update(self, details, *, title=None):
        # Браузер передаёт последний снимок прогресса без сетевого вызова.
        self._content = (title or self._content[0], details)

    @contextmanager
    def browser_slot(self, lock):
        """Показываем ожидание. При отмене возвращаем False, не занимая браузер."""
        if lock is None:
            yield self._stop_event is None or not self._stop_event.is_set()
            return
        active = self._content
        if lock.locked():
            self.update("Жду освобождения браузера…")
        while self._stop_event is None or not self._stop_event.is_set():
            if lock.acquire(timeout=0.25):
                try:
                    self._content = active
                    yield self._stop_event is None or not self._stop_event.is_set()
                finally:
                    lock.release()
                return
        yield False

    def __enter__(self):
        self._started = monotonic()
        if self._temporary:
            try:
                status = self._bot.send_message(self._chat_id, loading_frame(*self._content), **self._options)
                self._message_id = status.message_id
            except Exception as error:
                log(f"Не удалось показать индикатор. {type(error).__name__}")
                return self
        elif not self._already_shown:
            # До отправки приглашений обязательно показываем кнопку остановки.
            self._edit(0)
        self._worker = threading.Thread(target=self._animate, name="telegram-loading", daemon=True)
        self._worker.start()
        return self

    def _edit(self, step):
        text = loading_frame(*self._content, step=step, elapsed=monotonic() - self._started)
        self._bot.edit_message_text(text, self._chat_id, self._message_id, **self._options)

    def _animate(self):
        step = 0
        delay = FRAME_SECONDS
        while not self._done.wait(delay):
            if self._stop_event is not None and self._stop_event.is_set():
                return
            step += 1
            # На долгих рассылках обновляем сообщение реже.
            delay = FRAME_SECONDS * (2 if monotonic() - self._started >= 60 else 1)
            try:
                self._edit(step)
            except Exception as error:
                if isinstance(error, ApiTelegramException) and error.error_code == 429:
                    retry = error.result_json.get("parameters", {}).get("retry_after")
                    if isinstance(retry, int) and retry > 0:
                        delay = max(delay, retry)
                        continue
                log(f"Остановлено обновление индикатора. {type(error).__name__}")
                return

    def __exit__(self, *_):
        self._done.set()
        if self._worker is None:
            return
        # Последний кадр не должен затереть итог или новый набор кнопок.
        self._worker.join()
        if not self._temporary:
            return
        try:
            self._bot.delete_message(self._chat_id, self._message_id, timeout=REQUEST_TIMEOUT)
        except Exception as error:
            if (isinstance(error, ApiTelegramException) and error.error_code == 400
                    and "message to delete not found" in error.description.lower()):
                return
            try:
                self._bot.edit_message_text(
                    "Операция завершена.", self._chat_id, self._message_id,
                    reply_markup=info_keyboard(), timeout=REQUEST_TIMEOUT,
                )
            except Exception as cleanup_error:
                log(f"Не удалось скрыть индикатор. {type(cleanup_error).__name__}")

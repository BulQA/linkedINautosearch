"""Обработка нажатий без ожидания базы и обновлений сообщений в потоке Telegram."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial, wraps
from threading import Lock

from core.console import log


_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="button-action")
_queues = {}
_lock = Lock()


def _drain(key):
    while True:
        with _lock:
            if not _queues[key]:
                del _queues[key]
                return
            action = _queues[key].popleft()
        try:
            action()
        except Exception as error:
            name = getattr(action.func, "__name__", type(action.func).__name__)
            log(f"Ошибка обработки кнопки {name}. {type(error).__name__}")


def run_button_task(bot, tg_id, action, *args):
    """Выполняем действия одного пользователя по очереди, без общей блокировки на время работы."""
    if getattr(bot, "threaded", False) is not True:
        return action(*args)
    key = (bot, tg_id)
    task = partial(action, *args)
    with _lock:
        if key in _queues:
            _queues[key].append(task)
            return
        _queues[key] = deque([task])
        try:
            _workers.submit(_drain, key)
        except RuntimeError:
            del _queues[key]
            raise


def acknowledge_first(bot, *answer):
    """Для кнопок с фиксированным ответом. Проверки и работа с данными идут после него."""
    def decorate(handler):
        @wraps(handler)
        def dispatch(call):
            bot.answer_callback_query(call.id, *answer)
            return run_button_task(bot, call.from_user.id, handler, call)
        return dispatch
    return decorate

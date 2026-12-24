# ======================== job_viewer.py — Viewer Engine ========================
"""
Единый универсальный движок просмотра списков вакансий.

Движок ничего не знает о том, ОТКУДА взялся список вакансий (архив,
свежие, live-поиск, избранное, история поиска и т.п.) — он работает
только с уже готовым list[dict]. Источник данных и режим (обычный /
live) определяет вызывающий код.

Публичный API для вызывающего кода:

    job_viewer.open(chat_id, tg_id, jobs, live=False)
    job_viewer.close(chat_id, tg_id)
    job_viewer.refresh(chat_id, tg_id)
    job_viewer.register_callbacks()

Всё остальное (навигация ◀️/▶️, закрытие ❌, live-автообновление,
отрисовка карточки, состояние просмотра) — забота этого класса.
"""

import html
import threading
import time

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.button_tasks import acknowledge_first
from core.console import log
from core.notifications import send_info


class JobViewer:
    def __init__(self, bot, live_session_manager):
        self.bot = bot
        self.live_session_manager = live_session_manager
        self.sessions = {}
        self.live_viewers = {}

    # ======================== ПУБЛИЧНЫЙ API ========================

    def open(self, chat_id, tg_id, jobs, live=False):
        """
        Открывает вьювер для ЛЮБОГО источника вакансий — архив, свежие,
        избранное, live-поиск и т.д. Вызывающему коду достаточно передать
        готовый список и признак live; сам движок не спрашивает и не знает,
        откуда jobs взялись.
        """
        if not jobs:
            send_info(self.bot, chat_id, "⚠️ Вакансий нет.")
            return

        self.sessions[tg_id] = {
            "jobs": jobs,
            "live": live,
            "index": 0,
            "msg_id": None,
        }

        self._send_job_page(chat_id, tg_id, 0)

        if live:

            if tg_id not in self.live_viewers:
                self.live_viewers[tg_id] = True

                threading.Thread(
                    target=self._live_viewer_loop,
                    args=(chat_id, tg_id),
                    daemon=True,
                ).start()

    def close(self, chat_id, tg_id, delete_message=False):
        data = self.sessions.get(tg_id)

        if delete_message and data:
            try:
                self.bot.delete_message(
                    chat_id,
                    data["msg_id"],
                )
            except Exception:
                pass

        self.live_viewers.pop(
            tg_id,
            None,
        )
        self.sessions.pop(
            tg_id,
            None,
        )

    def refresh(self, chat_id, tg_id, index=None):
        data = self.sessions.get(tg_id)

        if not data:
            return

        if index is None:
            index = data["index"]

        self._send_job_page(chat_id, tg_id, index)

    def register_callbacks(self):
        """
        Регистрирует обработку кнопок ◀️/▶️/❌ — общую для любого источника
        вакансий, т.к. к этому моменту вьювер уже открыт через open()
        и не важно, откуда взялись jobs.
        """

        @self.bot.callback_query_handler(
            func=lambda c: c.data in (
                "job_prev",
                "job_next",
                "job_pos",
                "job_close",
            )
        )
        @acknowledge_first(self.bot)
        def viewer_nav(call):

            tg_id = call.from_user.id
            chat_id = call.message.chat.id

            data = self.sessions.get(tg_id)

            if not data or data["msg_id"] != call.message.message_id or call.data == "job_pos":
                return

            # В live-режиме data["jobs"] обновляется фоновым _live_viewer_loop
            # не чаще раза в секунду. Если пользователь нажал ◀️/▶️ в этом
            # окне — total тут ещё старый, и переход на уже существующую
            # следующую страницу может быть заблокирован. Поэтому перед
            # расчётом границ подтягиваем актуальный список тем же способом,
            # что и _send_job_page().
            if data.get("live"):
                data["jobs"] = self.live_session_manager.get_jobs(tg_id)

            idx = data["index"]
            total = len(data["jobs"])

            if call.data == "job_prev" and idx > 0:
                idx -= 1

            elif call.data == "job_next" and idx < total - 1:
                idx += 1

            elif call.data == "job_close":
                self.close(
                    chat_id,
                    tg_id,
                    delete_message=True,
                )
                return

            self._send_job_page(
                chat_id,
                tg_id,
                idx,
            )

    # ======================== ВНУТРЕННЯЯ ЛОГИКА ========================

    def _format_job(self, job, pos):
        def field(name):
            return html.escape(str(job.get(name) or "—"))

        return (
            f"💼 <b>{field('title')}</b>\n\n"
            f"🏢 <b>{field('company')}</b>\n\n"
            f"📍 {field('location')}\n\n"
            f"🕒 {field('posted')}\n\n"
            f"🔗 <a href=\"{field('link')}\">Открыть вакансию</a>\n"
            f"📄 <i>{pos}</i>"
        )

    def _build_jobs_keyboard(self, index, total):
        kb = InlineKeyboardMarkup()
        row = []

        if index > 0:
            row.append(InlineKeyboardButton("◀️", callback_data="job_prev"))

        row.append(InlineKeyboardButton(f"{index + 1}/{total}", callback_data="job_pos"))

        if index < total - 1:
            row.append(InlineKeyboardButton("▶️", callback_data="job_next"))

        kb.add(*row)
        kb.add(InlineKeyboardButton("❌ Закрыть", callback_data="job_close"))
        return kb

    def _send_job_page(self, chat_id, tg_id, index):
        """
        Отрисовывает (или обновляет уже отправленное) сообщение вьювера
        для текущей страницы. Пересчитывает список/кол-во страниц/клавиатуру
        из актуальных данных при каждом вызове — ничего не кэширует.
        """
        data = self.sessions.get(tg_id)

        if not data:
            return

        if data.get("live"):
            # live-режим: источник правды — live-сессия парсера, а не то,
            # что было передано в open() при открытии.
            jobs = self.live_session_manager.get_jobs(tg_id)
            data["jobs"] = jobs
        else:
            jobs = data["jobs"]

        if not jobs:
            send_info(self.bot, chat_id, "⚠️ Вакансий нет.")
            return

        total = len(jobs)

        if index >= total:
            index = total - 1

        if index < 0:
            index = 0

        job = jobs[index]

        text = self._format_job(job, f"{index + 1}/{total}")
        kb = self._build_jobs_keyboard(index, total)

        if data["msg_id"] is None:

            msg = self.bot.send_message(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML",
            )

            data["msg_id"] = msg.message_id

        else:

            try:
                self.bot.edit_message_text(
                    text,
                    chat_id,
                    data["msg_id"],
                    reply_markup=kb,
                    parse_mode="HTML",
                )

            except Exception as e:
                log("Ошибка обновления страницы:", e)
                return

        data["index"] = index

    def _live_viewer_loop(self, chat_id, tg_id):
        """
        Пока открыт live-вьювер, следит за ростом live-сессии
        и перерисовывает страницу при изменениях.
        """

        last_count = -1

        while True:

            if tg_id not in self.live_viewers:
                break

            data = self.sessions.get(tg_id)

            if not data:
                break

            if not data.get("live"):
                break

            jobs = self.live_session_manager.get_jobs(tg_id)

            if len(jobs) != last_count:

                last_count = len(jobs)

                try:
                    self._send_job_page(
                        chat_id,
                        tg_id,
                        data["index"],
                    )
                except Exception as e:
                    log(f"{e}")

            if self.live_session_manager.is_finished(tg_id):
                break

            time.sleep(1)

        self.live_viewers.pop(tg_id, None)

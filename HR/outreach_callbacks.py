"""Telegram-сценарий рассылки HR: текст -> скан сети -> превью -> подтверждение -> отправка."""

import html
import threading
from dataclasses import dataclass

from telebot import types

from core.db import get_site
from HR.outreach_config import DAILY_MESSAGE_LIMIT, PREVIEW_CONTACTS_COUNT
from HR.outreach_models import render_message, validate_template
from HR.outreach_service import STOP_BLOCKED, STOP_BY_USER

CB_START = "hr_outreach_start"
CB_CONFIRM = "hr_confirm"
CB_CANCEL = "hr_cancel"
CB_STOP = "hr_stop"

TEMPLATE_PROMPT = (
    "✍️ Отправьте текст сообщения для HR.\n\n"
    "Можно использовать {first_name} — подставится имя получателя.\n"
    "Эмодзи использовать нельзя."
)

STOP_NOTES = {
    STOP_BY_USER: "⏹ Остановлено вами.",
    STOP_BLOCKED: (
        "⚠️ LinkedIn запросил проверку входа — рассылка остановлена. "
        "Откройте LinkedIn вручную и подтвердите вход."
    ),
}


@dataclass(frozen=True)
class Draft:
    template: str
    candidates: list


class OutreachFlow:
    def __init__(self, bot, service, browser_lock):
        self._bot = bot
        self._service = service
        self._browser_lock = browser_lock
        self._drafts = {}
        self._stop_events = {}
        self._busy = set()
        self._state_lock = threading.Lock()

    def register(self) -> None:
        handlers = {
            CB_START: self._on_start,
            CB_CONFIRM: self._on_confirm,
            CB_CANCEL: self._on_cancel,
            CB_STOP: self._on_stop,
        }
        for callback_data, handler in handlers.items():
            self._bot.callback_query_handler(
                func=lambda c, expected=callback_data: c.data == expected
            )(handler)

    # ======================== ШАГ 1: текст сообщения ========================

    def _on_start(self, call):
        tg_id = call.from_user.id
        site = get_site(tg_id, "linkedin")

        if not site or not site.get("is_linked"):
            self._bot.answer_callback_query(call.id, "⚠️ Сначала подключите LinkedIn.")
            return

        if tg_id in self._busy:
            self._bot.answer_callback_query(call.id, "⏳ Рассылка уже выполняется.")
            return

        self._bot.answer_callback_query(call.id)
        self._ask_template(call.message.chat.id, TEMPLATE_PROMPT)

    def _ask_template(self, chat_id, text):
        prompt = self._bot.send_message(chat_id, text)
        self._bot.clear_step_handler_by_chat_id(chat_id)
        self._bot.register_next_step_handler(prompt, self._on_template)

    def _on_template(self, message):
        chat_id = message.chat.id
        tg_id = message.from_user.id

        is_plain_text = message.content_type == "text" and not message.text.startswith("/")
        error = validate_template(message.text) if is_plain_text else "Нужен обычный текст."

        if error:
            self._ask_template(chat_id, f"⚠️ {error} Отправьте текст ещё раз.")
            return

        if not self._try_lock(tg_id):
            self._bot.send_message(chat_id, "⏳ Рассылка уже выполняется.")
            return

        threading.Thread(
            target=self._scan, args=(chat_id, tg_id, message.text), daemon=True
        ).start()

    # ======================== ШАГ 2: скан сети и превью ========================

    def _scan(self, chat_id, tg_id, template):
        try:
            self._bot.send_message(
                chat_id, "🔎 Сканирую вашу сеть контактов. Это может занять несколько минут…"
            )
            with self._browser_lock:
                scan = self._service.find_candidates(tg_id)
        except Exception as error:
            self._report_error(chat_id, "Ошибка сканирования", error)
            return
        finally:
            self._unlock(tg_id)

        if not scan.candidates:
            self._bot.send_message(
                chat_id,
                f"Просмотрено контактов: {scan.total_connections}. "
                "Подходящих HR (ещё без вашего сообщения) не найдено.",
            )
            return

        self._drafts[tg_id] = Draft(template, scan.candidates)
        self._bot.send_message(
            chat_id,
            self._build_preview(tg_id, scan, template),
            parse_mode="HTML",
            reply_markup=self._confirm_keyboard(
                min(len(scan.candidates), self._service.remaining_today(tg_id))
            ),
        )

    def _build_preview(self, tg_id, scan, template) -> str:
        shown = scan.candidates[:PREVIEW_CONTACTS_COUNT]
        names = "\n".join(
            f"• {html.escape(c.full_name)} — {html.escape(c.headline)}" for c in shown
        )
        hidden = len(scan.candidates) - len(shown)
        more = f"\n…и ещё {hidden}" if hidden > 0 else ""
        sample = html.escape(render_message(template, scan.candidates[0]))

        return (
            f"✅ Контактов просмотрено: <b>{scan.total_connections}</b>\n"
            f"HR с грузинскими фамилиями: <b>{len(scan.candidates)}</b>\n\n"
            f"{names}{more}\n\n"
            f"📝 Так получит первый адресат:\n<i>{sample}</i>\n\n"
            f"Сегодня можно отправить ещё: <b>{self._service.remaining_today(tg_id)}</b> "
            f"(лимит {DAILY_MESSAGE_LIMIT} за 24 часа)."
        )

    @staticmethod
    def _confirm_keyboard(count) -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(
            types.InlineKeyboardButton(f"✅ Отправить ({count})", callback_data=CB_CONFIRM),
            types.InlineKeyboardButton("❌ Отмена", callback_data=CB_CANCEL),
        )
        return keyboard

    # ======================== ШАГ 3: отправка ========================

    def _on_confirm(self, call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        draft = self._drafts.pop(tg_id, None)

        if draft is None:
            self._bot.answer_callback_query(call.id, "⚠️ Черновик устарел. Начните заново.")
            return

        if not self._try_lock(tg_id):
            self._drafts[tg_id] = draft
            self._bot.answer_callback_query(call.id, "⏳ Рассылка уже выполняется.")
            return

        self._bot.answer_callback_query(call.id)
        self._bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)

        progress = self._bot.send_message(
            chat_id, "📨 Начинаю отправку…", reply_markup=self._stop_keyboard()
        )
        threading.Thread(
            target=self._send, args=(chat_id, tg_id, draft, progress.message_id), daemon=True
        ).start()

    def _send(self, chat_id, tg_id, draft, progress_message_id):
        stop_event = threading.Event()
        self._stop_events[tg_id] = stop_event

        def show_progress(done, total, contact):
            self._edit_quietly(
                f"📨 Отправлено {done}/{total}: {html.escape(contact.full_name)}",
                chat_id, progress_message_id, self._stop_keyboard(),
            )

        try:
            with self._browser_lock:
                report = self._service.send_campaign(
                    tg_id, draft.candidates, draft.template, stop_event, show_progress
                )
        except Exception as error:
            self._report_error(chat_id, "Ошибка рассылки", error)
            return
        finally:
            self._stop_events.pop(tg_id, None)
            self._unlock(tg_id)

        self._edit_quietly(self._build_summary(report), chat_id, progress_message_id, None)

    @staticmethod
    def _build_summary(report) -> str:
        lines = [
            "🏁 Рассылка завершена.",
            f"Отправлено: {report.sent}",
            f"Не удалось: {report.failed}",
        ]

        if report.stop_reason in STOP_NOTES:
            lines.append(STOP_NOTES[report.stop_reason])

        if report.deferred_by_daily_limit:
            lines.append(
                f"Отложено из-за суточного лимита: {report.deferred_by_daily_limit}. "
                "Запустите рассылку позже — уже написанным повторно писать не будем."
            )

        return "\n".join(lines)

    @staticmethod
    def _stop_keyboard() -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("⏹ Остановить", callback_data=CB_STOP))
        return keyboard

    # ======================== Отмена / остановка ========================

    def _on_cancel(self, call):
        self._drafts.pop(call.from_user.id, None)
        self._bot.answer_callback_query(call.id, "Отменено.")
        self._bot.edit_message_text(
            "❌ Рассылка отменена.", call.message.chat.id, call.message.message_id
        )

    def _on_stop(self, call):
        stop_event = self._stop_events.get(call.from_user.id)

        if stop_event is None:
            self._bot.answer_callback_query(call.id, "Рассылка уже завершена.")
            return

        stop_event.set()
        self._bot.answer_callback_query(call.id, "⏹ Остановлю после текущего сообщения.")

    # ======================== Служебное ========================

    def _try_lock(self, tg_id) -> bool:
        with self._state_lock:
            if tg_id in self._busy:
                return False
            self._busy.add(tg_id)
            return True

    def _unlock(self, tg_id) -> None:
        with self._state_lock:
            self._busy.discard(tg_id)

    def _report_error(self, chat_id, title, error) -> None:
        print(f"[OUTREACH] {title}: {error}")
        self._bot.send_message(
            chat_id, f"⚠️ {title}:\n<code>{html.escape(str(error))}</code>", parse_mode="HTML"
        )

    def _edit_quietly(self, text, chat_id, message_id, markup) -> None:
        try:
            self._bot.edit_message_text(
                text, chat_id, message_id, parse_mode="HTML", reply_markup=markup
            )
        except Exception as error:
            print(f"[OUTREACH] Не удалось обновить сообщение: {error}")


def register_outreach_callbacks(bot, service, browser_lock):
    OutreachFlow(bot, service, browser_lock).register()

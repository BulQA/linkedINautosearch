"""Telegram-сценарий рассылки HR: текст -> скан сети -> превью -> подтверждение -> отправка."""

import html
import threading
from dataclasses import dataclass

from telebot import types

from core.db import get_site
from HR.outreach_config import DAILY_MESSAGE_LIMIT, PREVIEW_CONTACTS_COUNT
from HR.outreach_db import STATUS_EXISTING_CONVERSATION, STATUS_SENT
from HR.outreach_models import render_message, validate_template
from HR.outreach_service import STOP_BLOCKED, STOP_BY_USER

CB_START = "hr_outreach_start"
CB_CONFIRM = "hr_outreach_confirm"
CB_CANCEL_TEMPLATE = "hr_outreach_cancel_template"
CB_CANCEL_DRAFT = "hr_outreach_cancel_draft"
CB_STOP = "hr_outreach_stop"

TEMPLATE_PROMPT = (
    "✍️ Пришлите текст сообщения для HR.\n\n"
    "Можно использовать {first_name} — подставится имя получателя.\n"
    "Длина — до 1000 символов. Эмодзи использовать нельзя."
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
    preview_message_id: int
    skipped_existing_conversation: int = 0


class OutreachFlow:
    def __init__(self, bot, service, browser_lock, build_main_menu, remember_main_menu):
        self._bot = bot
        self._service = service
        self._browser_lock = browser_lock
        self._build_main_menu = build_main_menu
        self._remember_main_menu = remember_main_menu
        self._drafts = {}
        self._stop_events = {}
        self._template_prompts = {}
        self._busy = set()
        self._state_lock = threading.Lock()

    def register(self) -> None:
        handlers = {
            CB_START: self._on_start,
            CB_CONFIRM: self._on_confirm,
            CB_CANCEL_TEMPLATE: self._on_cancel_template,
            CB_CANCEL_DRAFT: self._on_cancel_draft,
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

        if self._is_busy(tg_id):
            self._bot.answer_callback_query(call.id, "⏳ Рассылка уже выполняется.")
            return

        self._drafts.pop(tg_id, None)
        self._bot.answer_callback_query(call.id)
        self._ask_template(tg_id, call.message.chat.id, TEMPLATE_PROMPT)

    def _ask_template(self, tg_id, chat_id, text):
        previous_prompt = self._template_prompts.get(tg_id)
        if previous_prompt:
            self._remove_inline_keyboard(*previous_prompt)

        prompt = self._bot.send_message(
            chat_id,
            text,
            reply_markup=self._template_keyboard(),
        )
        self._template_prompts[tg_id] = (chat_id, prompt.message_id)
        self._bot.clear_step_handler_by_chat_id(chat_id)
        self._bot.register_next_step_handler(prompt, self._on_template)

    def _on_template(self, message):
        chat_id = message.chat.id
        tg_id = message.from_user.id

        is_plain_text = message.content_type == "text" and not message.text.startswith("/")
        error = validate_template(message.text) if is_plain_text else "Нужен обычный текст."

        if error:
            self._ask_template(tg_id, chat_id, f"⚠️ {error} Пришлите текст ещё раз.")
            return

        prompt = self._template_prompts.pop(tg_id, None)
        if prompt:
            self._remove_inline_keyboard(*prompt)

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
                chat_id,
                "🔎 Готовлю список HR-кандидатов для рассылки…",
            )
            with self._browser_lock:
                scan = self._service.find_candidates(tg_id)
        except Exception as error:
            self._unlock(tg_id)
            self._report_error(chat_id, "Ошибка сканирования", error, tg_id)
            return

        try:
            if not scan.candidates:
                result = self._bot.send_message(
                    chat_id,
                    f"Просмотрено контактов: {scan.total_connections}.\n"
                    "Новых HR-кандидатов без переписки не найдено.\n"
                    f"Переписка обнаружена при этой проверке: "
                    f"{scan.skipped_existing_conversation}.\n"
                    "Ранее обработано (отправлено или уже была переписка): "
                    f"{scan.skipped_previously_processed}.",
                    reply_markup=self._main_menu_keyboard(tg_id),
                )
                self._remember_menu(tg_id, chat_id, result.message_id)
                return

            preview = self._bot.send_message(
                chat_id,
                self._build_preview(tg_id, scan, template),
                parse_mode="HTML",
                reply_markup=self._confirm_keyboard(
                    min(len(scan.candidates), self._service.remaining_today(tg_id))
                ),
            )
            self._drafts[tg_id] = Draft(
                template,
                scan.candidates,
                preview.message_id,
                scan.skipped_existing_conversation,
            )
        except Exception as error:
            self._report_error(chat_id, "Не удалось показать результаты сканирования", error, tg_id)
        finally:
            self._unlock(tg_id)

    def _build_preview(self, tg_id, scan, template) -> str:
        shown = scan.candidates[:PREVIEW_CONTACTS_COUNT]
        remaining_today = self._service.remaining_today(tg_id)
        names = "\n".join(
            f"• {html.escape(c.full_name)} — {html.escape(c.headline)}" for c in shown
        )
        hidden = len(scan.candidates) - len(shown)
        more = f"\n…и ещё {hidden}" if hidden > 0 else ""
        sample = html.escape(render_message(template, scan.candidates[0]))

        if scan.total_connections is None:
            scan_details = f"✅ Сохранённых HR-кандидатов: <b>{len(scan.candidates)}</b>\n\n"
        else:
            scan_details = (
                f"✅ Контактов просмотрено: <b>{scan.total_connections}</b>\n"
                f"HR-кандидатов без переписки: <b>{len(scan.candidates)}</b>\n"
                f"Переписка обнаружена при этой проверке: "
                f"<b>{scan.skipped_existing_conversation}</b>\n"
                f"Ранее обработано (отправлено/переписка): "
                f"<b>{scan.skipped_previously_processed}</b>\n\n"
            )

        return (
            scan_details
            + f"{names}{more}\n\n"
            f"📝 Так получит первый адресат:\n<i>{sample}</i>\n\n"
            f"Сегодня можно отправить ещё: <b>{remaining_today}</b> "
            f"(лимит {DAILY_MESSAGE_LIMIT} за 24 часа)."
            + ("\n⏳ Суточный лимит исчерпан." if remaining_today == 0 else "")
        )

    @staticmethod
    def _confirm_keyboard(count) -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        if count > 0:
            keyboard.add(
                types.InlineKeyboardButton(f"✅ Отправить ({count})", callback_data=CB_CONFIRM)
            )
        keyboard.add(types.InlineKeyboardButton("❌ Отмена", callback_data=CB_CANCEL_DRAFT))
        return keyboard

    @staticmethod
    def _template_keyboard() -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("❌ Отмена", callback_data=CB_CANCEL_TEMPLATE))
        return keyboard

    # ======================== ШАГ 3: отправка ========================

    def _on_confirm(self, call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        draft = self._drafts.get(tg_id)

        if draft is None or draft.preview_message_id != call.message.message_id:
            self._bot.answer_callback_query(call.id, "⚠️ Черновик устарел. Начните заново.")
            return

        self._drafts.pop(tg_id, None)

        if not self._try_lock(tg_id):
            self._drafts[tg_id] = draft
            self._bot.answer_callback_query(call.id, "⏳ Рассылка уже выполняется.")
            return

        try:
            self._bot.answer_callback_query(call.id)
            self._bot.edit_message_reply_markup(
                chat_id, call.message.message_id, reply_markup=None
            )
            progress = self._bot.send_message(
                chat_id, "📨 Начинаю отправку…", reply_markup=self._stop_keyboard()
            )
        except Exception as error:
            self._drafts[tg_id] = draft
            self._unlock(tg_id)
            self._report_error(chat_id, "Не удалось запустить рассылку", error, tg_id)
            return

        threading.Thread(
            target=self._send, args=(chat_id, tg_id, draft, progress.message_id), daemon=True
        ).start()

    def _send(self, chat_id, tg_id, draft, progress_message_id):
        stop_event = threading.Event()
        self._stop_events[tg_id] = (stop_event, progress_message_id)

        def show_progress(done, total, contact, status):
            if status == STATUS_SENT:
                icon = "✅"
            elif status == STATUS_EXISTING_CONVERSATION:
                icon = "⏭️"
            else:
                icon = "⚠️"
            self._edit_quietly(
                f"📨 Обработано {done}/{total} {icon}: {html.escape(contact.full_name)}",
                chat_id, progress_message_id, self._stop_keyboard(),
            )

        try:
            with self._browser_lock:
                report = self._service.send_campaign(
                    tg_id, draft.candidates, draft.template, stop_event, show_progress
                )
        except Exception as error:
            self._report_error(chat_id, "Ошибка рассылки", error, tg_id)
            return
        finally:
            self._stop_events.pop(tg_id, None)
            self._unlock(tg_id)

        self._edit_quietly(
            self._build_summary(report, draft.skipped_existing_conversation),
            chat_id,
            progress_message_id,
            self._main_menu_keyboard(tg_id),
        )
        self._remember_menu(tg_id, chat_id, progress_message_id)

    @staticmethod
    def _build_summary(report, skipped_existing_conversation=0) -> str:
        lines = [
            "⏹ Рассылка остановлена." if report.stop_reason else "✅ Рассылка завершена.",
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

        skipped_existing = skipped_existing_conversation + report.skipped_existing_conversation
        if skipped_existing:
            lines.append(f"Пропущено из-за существующей переписки: {skipped_existing}")

        return "\n".join(lines)

    @staticmethod
    def _stop_keyboard() -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("⏹ Остановить", callback_data=CB_STOP))
        return keyboard

    # ======================== Отмена / остановка ========================

    def _on_cancel_template(self, call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        prompt = self._template_prompts.get(tg_id)
        if prompt != (chat_id, call.message.message_id):
            self._bot.answer_callback_query(call.id, "Эта кнопка уже устарела.")
            return

        self._template_prompts.pop(tg_id, None)
        self._bot.clear_step_handler_by_chat_id(chat_id)
        self._bot.answer_callback_query(call.id, "Ввод сообщения отменён.")
        self._edit_quietly(
            "❌ Создание HR-рассылки отменено.",
            chat_id,
            call.message.message_id,
            self._main_menu_keyboard(tg_id),
        )
        self._remember_menu(tg_id, chat_id, call.message.message_id)

    def _on_cancel_draft(self, call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        draft = self._drafts.get(tg_id)
        if draft is None or draft.preview_message_id != call.message.message_id:
            self._bot.answer_callback_query(call.id, "Этот предпросмотр уже устарел.")
            return

        self._drafts.pop(tg_id, None)
        self._bot.answer_callback_query(call.id, "Отменено.")
        self._edit_quietly(
            "❌ HR-рассылка отменена.",
            chat_id,
            call.message.message_id,
            self._main_menu_keyboard(tg_id),
        )
        self._remember_menu(tg_id, chat_id, call.message.message_id)

    def _on_stop(self, call):
        current = self._stop_events.get(call.from_user.id)

        if current is None or current[1] != call.message.message_id:
            self._bot.answer_callback_query(call.id, "Рассылка уже завершена.")
            return

        stop_event = current[0]
        stop_event.set()
        self._bot.answer_callback_query(call.id, "⏹ Остановлю после текущего сообщения.")

    # ======================== Служебное ========================

    def _try_lock(self, tg_id) -> bool:
        with self._state_lock:
            if tg_id in self._busy:
                return False
            self._busy.add(tg_id)
            return True

    def _is_busy(self, tg_id) -> bool:
        with self._state_lock:
            return tg_id in self._busy

    def _main_menu_keyboard(self, tg_id):
        return self._build_main_menu(tg_id)

    def _remember_menu(self, tg_id, chat_id, message_id):
        self._remember_main_menu(tg_id, chat_id, message_id)

    def _remove_inline_keyboard(self, chat_id, message_id):
        try:
            self._bot.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
        except Exception as error:
            print(f"[HR] Не удалось убрать кнопки шага: {error}")

    def _unlock(self, tg_id) -> None:
        with self._state_lock:
            self._busy.discard(tg_id)

    def _report_error(self, chat_id, title, error, tg_id=None) -> None:
        print(f"[OUTREACH] {title}: {error}")
        try:
            message = self._bot.send_message(
                chat_id,
                f"⚠️ {title}:\n<code>{html.escape(str(error))}</code>",
                parse_mode="HTML",
                reply_markup=self._main_menu_keyboard(tg_id) if tg_id is not None else None,
            )
        except Exception as send_error:
            print(f"[OUTREACH] Не удалось отправить сообщение об ошибке: {send_error}")
            return

        if tg_id is not None:
            self._remember_menu(tg_id, chat_id, message.message_id)

    def _edit_quietly(self, text, chat_id, message_id, markup) -> None:
        try:
            self._bot.edit_message_text(
                text, chat_id, message_id, parse_mode="HTML", reply_markup=markup
            )
        except Exception as error:
            print(f"[OUTREACH] Не удалось обновить сообщение: {error}")


def register_outreach_callbacks(bot, service, browser_lock, build_main_menu, remember_main_menu):
    OutreachFlow(bot, service, browser_lock, build_main_menu, remember_main_menu).register()

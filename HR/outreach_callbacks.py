"""Telegram-сценарий рассылки HR: текст -> скан сети -> превью -> подтверждение -> отправка."""

import html
import threading
from dataclasses import dataclass

from telebot import types

from core.button_tasks import run_button_task
from core.console import log
from core.db import get_site
from core.loading import Loading, loading_frame, search_status
from core.notifications import info_keyboard, send_info
from HR.outreach_config import (
    DAILY_MESSAGE_LIMIT, MAX_TEMPLATE_LENGTH, ROLLING_WINDOW_HOURS,
)
from HR.outreach_db import STATUS_EXISTING_CONVERSATION, STATUS_FAILED, STATUS_SENT
from HR.outreach_models import render_message, validate_template
from HR.outreach_service import (
    STOP_BLOCKED, STOP_BY_USER, CampaignReport, OutreachSummary, ScanResult, available_count,
)

CB_START = "hr_outreach_start"
CB_CONFIRM = "hr_outreach_confirm"
CB_CANCEL_TEMPLATE = "hr_outreach_cancel_template"
CB_CANCEL_DRAFT = "hr_outreach_cancel_draft"
CB_STOP = "hr_outreach_stop"

SCAN_TITLE = "🔎 Ищу HR в сети контактов"
CAMPAIGN_TITLE = "📨 Отправляю сообщения HR"
CAMPAIGN_DETAILS = "Проверяю переписку перед отправкой…"

TEMPLATE_PROMPT = (
    "✍️ Пришлите текст сообщения для HR.\n\n"
    "Можно использовать {first_name} — подставится имя получателя.\n"
    f"Длина — до {MAX_TEMPLATE_LENGTH} символов. Эмодзи использовать нельзя."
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
    confirmed_limit: int | None = None


class OutreachFlow:
    def __init__(self, bot, service, browser_lock=None):
        self._bot = bot
        self._service = service
        self._browser_lock = browser_lock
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
        if not self._try_lock(tg_id):
            self._bot.answer_callback_query(call.id, "⏳ Рассылка уже выполняется.")
            return
        try:
            self._bot.answer_callback_query(call.id)
            run_button_task(self._bot, tg_id, self._start_dialog, tg_id, call.message.chat.id)
        except Exception:
            self._unlock(tg_id)
            raise

    def _start_dialog(self, tg_id, chat_id):
        try:
            self._prepare_template(tg_id, chat_id)
        finally:
            self._unlock(tg_id)

    def _prepare_template(self, tg_id, chat_id):
        site = get_site(tg_id, "linkedin")
        if not site or not site.get("is_linked"):
            send_info(self._bot, chat_id, "⚠️ Сначала подключите LinkedIn.")
            return

        try:
            summary = self._service.recent_summary(tg_id)
            if summary is not None:
                send_info(self._bot, chat_id, self._format_history(summary))
        except Exception as error:
            self._report_error(chat_id, "Не удалось показать сводку по HR", error)
            return

        with self._state_lock:
            self._drafts.pop(tg_id, None)
        previous_prompt = self._template_prompts.pop(tg_id, None)
        if previous_prompt:
            self._set_step_markup(*previous_prompt)

        if summary is not None and summary.remaining == 0:
            if previous_prompt:
                self._bot.clear_step_handler_by_chat_id(previous_prompt[0])
            return
        self._ask_template(tg_id, chat_id, TEMPLATE_PROMPT)

    @staticmethod
    def _format_available(count: int) -> str:
        if count == 0:
            return "✅ Доступно для рассылки: 0"
        return f"📨 Максимум отправок после проверки: {count}"

    @staticmethod
    def _format_history(summary: OutreachSummary) -> str:
        return (
            "📋 Вы уже связывались с HR:\n"
            f"├ Отправили сообщений: {summary.sent}\n"
            f"├ Ранее обнаружена переписка: {summary.previous_conversations}\n"
            f"└ Ошибок проверки: {summary.check_errors}\n\n"
            + OutreachFlow._format_available(summary.available)
        )

    def _ask_template(self, tg_id, chat_id, text):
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
            retry = self._bot.send_message(chat_id, f"⚠️ {error} Пришлите текст ещё раз.")
            self._bot.register_next_step_handler(retry, self._on_template)
            return

        prompt = self._template_prompts.pop(tg_id, None)
        if prompt:
            self._set_step_markup(*prompt)

        if not self._try_lock(tg_id):
            send_info(self._bot, chat_id, "⏳ Рассылка уже выполняется.")
            return

        threading.Thread(
            target=self._scan, args=(chat_id, tg_id, message.text), daemon=True
        ).start()

    # ======================== ШАГ 2: скан сети и превью ========================

    def _scan(self, chat_id, tg_id, template):
        try:
            with search_status(self._bot, chat_id, tg_id, SCAN_TITLE) as (status, stop):
                with status.browser_slot(self._browser_lock) as ready:
                    if ready:
                        scan = self._service.find_candidates(tg_id, stop_event=stop)
        except Exception as error:
            self._unlock(tg_id)
            self._report_error(chat_id, "Ошибка сканирования", error)
            return

        try:
            if stop.is_set():
                send_info(self._bot, chat_id, "Поиск HR-контактов остановлен.")
                return
            if not scan.candidates:
                send_info(self._bot, chat_id, self._format_scan_report(scan, available=0))
                return

            remaining = self._service.remaining_today(tg_id)
            available = available_count(len(scan.candidates), remaining)
            preview = self._bot.send_message(
                chat_id,
                self._build_preview(scan, template, remaining),
                parse_mode="HTML",
                reply_markup=self._confirm_keyboard(available) if available else info_keyboard(),
            )
            if not available:
                return
            with self._state_lock:
                self._drafts[tg_id] = Draft(
                    template,
                    scan.candidates,
                    preview.message_id,
                    confirmed_limit=available,
                )
        except Exception as error:
            self._report_error(chat_id, "Не удалось показать результаты сканирования", error)
        finally:
            self._unlock(tg_id)

    @staticmethod
    def _format_scan_report(scan: ScanResult, available: int) -> str:
        return (
            "📋 Результаты последней проверки:\n"
            f"╔ Уже отправляли сообщение: {scan.previously_sent}\n"
            f"╠ Ранее общались: {scan.previous_conversations}\n"
            f"╚ К проверке: {len(scan.candidates)}\n\n"
            + OutreachFlow._format_available(available)
        )

    @staticmethod
    def _format_limit(stage: str, remaining: int) -> str:
        return (
            f"📊 {stage} доступно <b>{remaining}</b> из {DAILY_MESSAGE_LIMIT} сообщений.\n"
            f"Учитываются отправки за последние {ROLLING_WINDOW_HOURS} часа."
        )

    def _build_preview(self, scan, template, remaining: int) -> str:
        available = available_count(len(scan.candidates), remaining)
        if scan.total_connections is None:
            scan_details = (
                f"Готовых HR для рассылки: <b>{len(scan.candidates)}</b>\n"
                f"{self._format_available(available)}\n\n"
            )
        else:
            scan_details = self._format_scan_report(scan, available) + "\n\n"

        if not available:
            return (
                scan_details + self._format_limit("До рассылки", remaining)
                + "\n⏳ Суточный лимит исчерпан."
            )

        sample = html.escape(render_message(template, scan.candidates[0]))
        return (
            scan_details
            + f"📝 Пример для первого контакта:\n<i>{sample}</i>\n\n"
            "После подтверждения проверю каждого по очереди. "
            "Если переписки нет, сразу отправлю сообщение. "
            "Если переписка есть, пропущу контакт. При ошибке проверки или отправки "
            "оставлю его в очереди до следующей рассылки.\n\n"
            + self._format_limit("До рассылки", remaining)
        )

    @staticmethod
    def _confirm_keyboard(count) -> types.InlineKeyboardMarkup:
        keyboard = types.InlineKeyboardMarkup()
        if count > 0:
            keyboard.add(
                types.InlineKeyboardButton(f"✅ Отправить до {count}", callback_data=CB_CONFIRM)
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
        # Только одно из двух быстрых нажатий может забрать черновик.
        with self._state_lock:
            draft = self._drafts.get(tg_id)
            if draft is None or draft.preview_message_id != call.message.message_id:
                warning = "⚠️ Черновик устарел. Начните заново."
            elif tg_id in self._busy:
                warning = "⏳ Рассылка уже выполняется."
            else:
                self._drafts.pop(tg_id)
                self._busy.add(tg_id)
                warning = None
        if warning:
            return self._bot.answer_callback_query(call.id, warning)

        try:
            self._bot.answer_callback_query(call.id)
            run_button_task(self._bot, tg_id, self._start_campaign, chat_id, tg_id, draft)
        except Exception as error:
            self._restore_draft(chat_id, tg_id, draft, error)

    def _restore_draft(self, chat_id, tg_id, draft, error):
        with self._state_lock:
            self._drafts[tg_id] = draft
            self._busy.discard(tg_id)
        self._report_error(chat_id, "Не удалось запустить рассылку", error)

    def _start_campaign(self, chat_id, tg_id, draft):
        try:
            progress = self._bot.send_message(
                chat_id, loading_frame(CAMPAIGN_TITLE, CAMPAIGN_DETAILS),
                parse_mode="HTML", reply_markup=self._stop_keyboard(), timeout=3,
            )
            threading.Thread(
                target=self._send, args=(chat_id, tg_id, draft, progress.message_id), daemon=True
            ).start()
        except Exception as error:
            self._restore_draft(chat_id, tg_id, draft, error)
            return

        self._set_step_markup(chat_id, draft.preview_message_id, info_keyboard())

    def _send(self, chat_id, tg_id, draft, progress_message_id):
        stop_event = threading.Event()
        self._stop_events[tg_id] = (stop_event, progress_message_id)

        def show_progress(done, total, contact, status):
            if status == STATUS_SENT:
                result = "✅ Отправлено"
            elif status == STATUS_EXISTING_CONVERSATION:
                result = "⏭️ Уже есть переписка"
            elif status == STATUS_FAILED:
                result = "⚠️ Ошибка проверки"
            else:
                result = "⚠️ Ошибка отправки"
            indicator.update(f"Обработано контактов: {done}/{total}\n{result} — {contact.full_name}")

        try:
            with Loading(
                self._bot, chat_id, CAMPAIGN_TITLE, details=CAMPAIGN_DETAILS,
                message_id=progress_message_id, reply_markup=self._stop_keyboard(),
                stop_event=stop_event, already_shown=True,
            ) as indicator, indicator.browser_slot(self._browser_lock) as ready:
                if ready:
                    report = self._service.send_campaign(
                        tg_id, draft.candidates, draft.template, stop_event, show_progress,
                        confirmed_limit=draft.confirmed_limit,
                    )
                else:
                    report = CampaignReport(stop_reason=STOP_BY_USER, unprocessed=len(draft.candidates))
        except Exception as error:
            log(f"Ошибка рассылки: {type(error).__name__}")
            self._edit_quietly(
                f"⚠️ Ошибка рассылки:\n<code>{html.escape(str(error))}</code>",
                chat_id, progress_message_id, info_keyboard(),
            )
            return
        finally:
            self._stop_events.pop(tg_id, None)
            self._unlock(tg_id)

        self._edit_quietly(
            self._build_summary(tg_id, report),
            chat_id,
            progress_message_id,
            info_keyboard(),
        )

    def _build_summary(self, tg_id, report) -> str:
        lines = [
            "⏹ Рассылка остановлена." if report.stop_reason else "✅ Рассылка завершена.",
            f"╔ Отправлено: {report.sent}",
            f"╠ Уже есть переписка: {report.skipped_existing_conversation}",
            f"╠ Ошибок проверки: {report.check_errors}",
            f"╚ Ошибок отправки: {report.failed}",
        ]

        if report.stop_reason in STOP_NOTES:
            lines.append(STOP_NOTES[report.stop_reason])

        retries = report.check_errors + report.failed
        if retries:
            lines.append(
                f"В очереди на повтор после ошибок: {retries}. "
                "Перед следующей отправкой заново проверю переписку."
            )

        if report.deferred_by_daily_limit:
            lines.append(
                f"Отложено из-за суточного лимита: {report.deferred_by_daily_limit}. "
                "Запустите рассылку позже — уже написанным повторно писать не будем."
            )

        if report.deferred_by_confirmation:
            lines.append(f"Сверх подтверждённого количества: {report.deferred_by_confirmation}")
        if report.unprocessed:
            lines.append(f"Не обработано из-за остановки: {report.unprocessed}")

        try:
            remaining = self._service.remaining_today(tg_id)
        except Exception as error:
            log(f"Не удалось пересчитать остаток лимита: {error}")
            lines.append("\n⚠️ Остаток лимита временно недоступен.")
        else:
            lines.append("\n" + self._format_limit("После рассылки", remaining))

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
        run_button_task(
            self._bot, tg_id, self._edit_quietly,
            "❌ Создание HR-рассылки отменено.",
            chat_id,
            call.message.message_id,
            info_keyboard(),
        )

    def _on_cancel_draft(self, call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        with self._state_lock:
            draft = self._drafts.get(tg_id)
            current = draft is not None and draft.preview_message_id == call.message.message_id
            if current:
                self._drafts.pop(tg_id)
        if not current:
            self._bot.answer_callback_query(call.id, "Этот предпросмотр уже устарел.")
            return

        self._bot.answer_callback_query(call.id, "Отменено.")
        run_button_task(
            self._bot, tg_id, self._edit_quietly,
            "❌ HR-рассылка отменена.",
            chat_id,
            call.message.message_id,
            info_keyboard(),
        )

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

    def _set_step_markup(self, chat_id, message_id, markup=None):
        try:
            self._bot.edit_message_reply_markup(chat_id, message_id, reply_markup=markup)
        except Exception as error:
            log(f"Не удалось обновить кнопки шага: {error}")

    def _unlock(self, tg_id) -> None:
        with self._state_lock:
            self._busy.discard(tg_id)

    def _report_error(self, chat_id, title, error) -> None:
        log(f"{title}: {error}")
        try:
            self._bot.send_message(
                chat_id,
                f"⚠️ {title}:\n<code>{html.escape(str(error))}</code>",
                parse_mode="HTML",
            )
        except Exception as send_error:
            log(f"Не удалось отправить сообщение об ошибке: {send_error}")

    def _edit_quietly(self, text, chat_id, message_id, markup=None) -> None:
        try:
            self._bot.edit_message_text(
                text, chat_id, message_id, parse_mode="HTML", reply_markup=markup
            )
        except Exception as error:
            log(f"Не удалось обновить сообщение: {error}")


def register_outreach_callbacks(bot, service, browser_lock=None):
    OutreachFlow(bot, service, browser_lock).register()

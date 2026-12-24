"""Telegram-меню для поиска, выбора получателей и подтверждения приглашений."""

import html
import threading
from dataclasses import dataclass, field
from enum import Enum, auto

from telebot import types, util

from core.button_tasks import run_button_task
from core.console import log
from core.db import get_site
from core.loading import Loading
from core.notifications import info_keyboard, send_info
from HR.invitations.history import DAILY_INVITATION_LIMIT
from HR.invitations.service import InvitationService, Report, Scan, error_message


CB_START = "hr_invite_start"
CB_COUNT = "hr_invite_count_"
CB_LOAD_CONTACTS = "hr_invite_load_contacts"
CB_STOP = "hr_invite_stop"
CB_CANCEL = "hr_invite_cancel"
CB_PICK = "hr_invite_pick_"
CB_PAGE = "hr_invite_page_"
CB_SEND = "hr_invite_send_"
STALE = "Этот список уже недоступен. Запустите поиск заново."
LIMIT_REACHED = "Лимит приглашений за 24 часа исчерпан. Попробуйте позже."
PAGE_SIZE = 5


class Stage(Enum):
    COUNT = auto()
    WORKING = auto()
    OFFER = auto()
    PREVIEW = auto()


@dataclass
class Session:
    chat_id: int
    login: str = field(repr=False)
    available: int
    message_id: int | None = None
    stage: Stage = Stage.COUNT
    requested: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    load_contacts: bool = False
    scan: Scan | None = None
    selected: set[int] = field(default_factory=set)
    page: int = 1
    revision: int = 0

    @property
    def confirm_code(self):
        # Telegram ограничивает callback_data. Привязываем подтверждение к версии выбора.
        return f"{CB_SEND}{self.revision}"

    @property
    def page_count(self):
        return (len(self.scan.candidates) + PAGE_SIZE - 1) // PAGE_SIZE

    @property
    def numbers(self):
        start = (self.page - 1) * PAGE_SIZE
        return range(start + 1, min(start + PAGE_SIZE, len(self.scan.candidates)) + 1)

    def recipients(self):
        return [self.scan.candidates[n - 1] for n in sorted(self.selected)]


def _number(value: str, maximum: int) -> int | None:
    value = value.strip()
    if len(value) <= len(str(maximum)) and value.isdecimal():
        number = int(value)
        if 1 <= number <= maximum:
            return number
    return None


def _count_keyboard(available):
    keyboard = types.InlineKeyboardMarkup(row_width=3)
    amounts = [n for n in (1, 5, 10, 25, 50, 100) if n < available] + [available]
    keyboard.add(*[
        types.InlineKeyboardButton(str(n), callback_data=f"{CB_COUNT}{n}") for n in amounts
    ])
    keyboard.add(types.InlineKeyboardButton("Отмена", callback_data=CB_CANCEL))
    return keyboard


def _stop_keyboard():
    keyboard = types.InlineKeyboardMarkup()
    keyboard.add(types.InlineKeyboardButton("⏹ Остановить", callback_data=CB_STOP))
    return keyboard


def _preview_keyboard(session):
    keyboard = types.InlineKeyboardMarkup()
    keyboard.row(*[
        types.InlineKeyboardButton(
            f"{'✅' if n in session.selected else '▫️'} {n}", callback_data=f"{CB_PICK}{n}"
        )
        for n in session.numbers
    ])
    navigation = []
    if session.page > 1:
        navigation.append(types.InlineKeyboardButton("← Назад", callback_data=f"{CB_PAGE}{session.page - 1}"))
    if session.page < session.page_count:
        navigation.append(types.InlineKeyboardButton("Далее →", callback_data=f"{CB_PAGE}{session.page + 1}"))
    if navigation:
        keyboard.row(*navigation)
    if session.selected:
        keyboard.add(types.InlineKeyboardButton(
            f"🤝 Пригласить с заменой ({len(session.selected)})", callback_data=session.confirm_code,
        ))
    keyboard.add(types.InlineKeyboardButton("Отмена", callback_data=CB_CANCEL))
    return keyboard


def _name(contact):
    name = html.escape(contact.full_name[:100])
    if contact.profile_url:
        return f'<a href="{html.escape(contact.profile_url)}">{name}</a>'
    return name


def _preview_text(session: Session):
    scan = session.scan
    lines = ["<b>Расширить сеть контактов</b>"]
    if scan.cached:
        lines.append(f"Из сохранённого списка: {scan.cached}. Новых страниц LinkedIn: {scan.pages}.")
    else:
        lines.append(f"Проверено сетей HR: {len(scan.networks)}. Страниц LinkedIn: {scan.pages}.")
    lines.append(f"Найдено HR: {len(scan.candidates)} из {session.requested}.")
    if len(scan.candidates) < min(session.requested, scan.remaining):
        lines.append("Доступные профили для поиска закончились.")
    if scan.warning:
        lines.append(html.escape(scan.warning))
    lines.append(f"\n<b>HR из 2-го круга · Страница {session.page} из {session.page_count}</b>")
    previous_scope = None
    for n in session.numbers:
        candidate = scan.candidates[n - 1]
        if candidate.scope != previous_scope:
            lines.append(f"Общий контакт — {_name(scan.networks[candidate.scope])}")
            previous_scope = candidate.scope
        contact = candidate.member.contact
        lines.append(f'{n}. {_name(contact)} — {html.escape(contact.headline[:140])}')
    lines.extend([
        f"\nОсталось приглашений за 24 часа: {scan.remaining} из {DAILY_INVITATION_LIMIT}.",
        "Сначала приглашу отмеченных HR без сообщения. Снимите отметку, чтобы исключить человека "
        "и уменьшить цель на одно приглашение.",
        "При пропуске или ошибке автоматически подберу на замену другого HR второго круга. "
        "Считаю только подтверждённые приглашения. Если LinkedIn не покажет подтверждение, "
        "фактических отправок может быть больше.",
    ])
    return "\n".join(lines)


def _saved_notice(scan: Scan | None) -> str:
    if not scan or not scan.saved:
        return ""
    return f"\nСохранил HR для следующего запуска: {scan.saved}. Перед отправкой снова покажу список."


def _summary(report: Report, total: int, stopped: bool) -> str:
    lines = [
        "⏹ Отправка остановлена." if stopped or report.stop_reason else "Отправка завершена.",
        f"Приглашений отправлено: {report.sent} из {total}",
        f"Из них на замену: {report.replacements}",
        f"Пропущено: {report.skipped}",
    ]
    if report.stop_reason:
        lines.append(report.stop_reason)
    elif not stopped and report.sent < total:
        lines.append("Подходящие HR закончились.")
    if report.sent < total:
        lines.append(f"До цели осталось: {total - report.sent}.")
    if report.unconfirmed:
        lines.append(
            f"Без подтверждения: {len(report.unconfirmed)}. Эти приглашения могли уйти. "
            "Повторять их не буду."
        )
        names = ", ".join(person.full_name[:100] for person in report.unconfirmed[:10])
        if len(report.unconfirmed) > 10:
            names += f" и ещё {len(report.unconfirmed) - 10}"
        lines.append(f"Проверьте в LinkedIn вручную — {names}.")
    return "\n".join(lines)


class InvitationFlow:
    def __init__(self, bot, service: InvitationService, browser_lock=None):
        self._bot = bot
        self._service = service
        self._browser_lock = browser_lock
        self._sessions = {}
        self._lock = threading.Lock()

    def register(self):
        self._bot.callback_query_handler(func=lambda c: c.data == CB_START)(self._start)
        self._bot.message_handler(content_types=util.content_type_media, func=self._expects_count)(self._typed_count)
        self._bot.callback_query_handler(
            func=lambda c: c.data in (CB_CANCEL, CB_STOP, CB_LOAD_CONTACTS)
            or c.data.startswith((CB_COUNT, CB_PICK, CB_PAGE, CB_SEND))
        )(self._action)

    def _start(self, call):
        tg_id = call.from_user.id
        if not call.message or call.message.chat.type != "private":
            return self._bot.answer_callback_query(call.id, "Откройте личный чат с ботом.")
        session = Session(call.message.chat.id, login="", available=0)
        with self._lock:
            current = self._sessions.get(tg_id)
            busy = current and (current.stage == Stage.WORKING or current.message_id is None)
            if not busy:
                self._sessions[tg_id] = session
        if busy:
            return self._bot.answer_callback_query(call.id, "Операция уже выполняется.")
        try:
            self._bot.answer_callback_query(call.id)
            run_button_task(self._bot, tg_id, self._open_session, tg_id, session)
        except Exception:
            self._clear(tg_id, session)
            raise

    def _open_session(self, tg_id, session):
        try:
            site = get_site(tg_id, "linkedin")
            if not site or not site.get("is_linked"):
                self._clear(tg_id, session)
                return send_info(self._bot, session.chat_id, "Сначала подключите LinkedIn.")
            session.login = site["login"]
            session.available = self._service.remaining_today(tg_id)
            if not session.available:
                self._clear(tg_id, session)
                return send_info(self._bot, session.chat_id, LIMIT_REACHED)
            # Обработчик прошлого шага (например, ввода шаблона HR) получает текст
            # раньше message_handler и мог бы принять число за текст рассылки.
            self._bot.clear_step_handler_by_chat_id(session.chat_id)
            self._ask_count(tg_id, session)
        except Exception:
            self._clear(tg_id, session)
            raise

    def _ask_count(self, tg_id, session):
        previous = session.message_id
        question = "Скольким HR отправить приглашения?" if not previous else "Нужно указать целое число."
        hint = (
            f"Введите число от 1 до {session.available} или выберите его ниже."
            if session.available > 1 else "Осталось одно приглашение. Для поиска нажмите «1»."
        )
        prompt = self._bot.send_message(
            session.chat_id,
            f"{question}\n{hint}\n\n"
            f"Доступно за 24 часа: {session.available} из {DAILY_INVITATION_LIMIT}. "
            "Сначала покажу список для подтверждения.",
            reply_markup=_count_keyboard(session.available),
        )
        with self._lock:
            if (self._sessions.get(tg_id) is session and session.stage == Stage.COUNT
                    and session.message_id == previous):
                session.message_id = prompt.message_id
                obsolete = previous
            else:
                obsolete = prompt.message_id
        if obsolete and obsolete != session.message_id:
            try:
                self._bot.edit_message_reply_markup(session.chat_id, obsolete, reply_markup=None)
            except Exception as error:
                log(f"Не удалось убрать кнопки выбора количества: {type(error).__name__}")

    def _expects_count(self, message):
        if message.chat.type != "private" or (message.text or "").startswith("/"):
            return False
        with self._lock:
            session = self._sessions.get(message.from_user.id)
            return bool(
                session and session.stage == Stage.COUNT and session.chat_id == message.chat.id
                and session.message_id and message.message_id > session.message_id
                and (not message.reply_to_message or message.reply_to_message.message_id == session.message_id)
            )

    def _typed_count(self, message):
        tg_id = message.from_user.id
        with self._lock:
            session = self._sessions.get(tg_id)
            if (not session or session.stage != Stage.COUNT or not session.message_id
                    or message.message_id <= session.message_id):
                return
            requested = _number(message.text or "", session.available)
            if requested is not None:
                session.requested = requested
                session.stage = Stage.WORKING
        if requested is None:
            return self._ask_count(tg_id, session)
        self._launch(tg_id, session)

    def _launch(self, tg_id, session, recipients=None):
        try:
            threading.Thread(
                target=self._run, args=(tg_id, session, recipients), daemon=True,
            ).start()
        except Exception:
            self._clear(tg_id, session)
            raise

    def _clear(self, tg_id, session):
        with self._lock:
            if self._sessions.get(tg_id) is session:
                del self._sessions[tg_id]

    @staticmethod
    def _apply_action(session, call):
        """Меняем состояние под блокировкой. С Telegram и базой работаем после неё."""
        if (not session or not call.message or session.chat_id != call.message.chat.id
                or session.message_id != call.message.message_id):
            return STALE
        if call.data == CB_STOP and session.stage == Stage.WORKING:
            session.stop.set()
            return "Останавливаю…"
        if session.stage == Stage.WORKING:
            return STALE
        if call.data == CB_CANCEL:
            # До сохранения выбора этот пользователь не должен запустить новый поиск.
            session.stage = Stage.WORKING
        elif session.stage == Stage.COUNT and call.data.startswith(CB_COUNT):
            requested = _number(call.data.removeprefix(CB_COUNT), session.available)
            if requested is None:
                return STALE
            session.requested = requested
            session.stage = Stage.WORKING
        elif call.data == CB_LOAD_CONTACTS and session.stage == Stage.OFFER:
            session.load_contacts = True
            session.stage = Stage.WORKING
        elif session.stage != Stage.PREVIEW:
            return STALE
        elif call.data.startswith(CB_PAGE):
            page = _number(call.data.removeprefix(CB_PAGE), session.page_count)
            if page is None or abs(page - session.page) != 1:
                return STALE
            session.page = page
        elif call.data.startswith(CB_PICK):
            number = _number(call.data.removeprefix(CB_PICK), len(session.scan.candidates))
            if number not in session.numbers:
                return STALE
            session.selected.symmetric_difference_update({number})
            session.revision += 1
        elif call.data == session.confirm_code and session.selected:
            session.stage = Stage.WORKING
        else:
            return "Список изменился. Проверьте выбор."

    def _action(self, call):
        tg_id = call.from_user.id
        with self._lock:
            session = self._sessions.get(tg_id)
            notice = self._apply_action(session, call)
        if notice:
            return self._bot.answer_callback_query(call.id, notice)
        launch = call.data == CB_LOAD_CONTACTS or call.data.startswith((CB_COUNT, CB_SEND))
        try:
            self._bot.answer_callback_query(call.id)
            if call.data == CB_CANCEL:
                return run_button_task(self._bot, tg_id, self._cancel, tg_id, session)
            if launch:
                recipients = session.recipients() if call.data.startswith(CB_SEND) else None
                return run_button_task(self._bot, tg_id, self._launch, tg_id, session, recipients)
            run_button_task(self._bot, tg_id, self._refresh_preview, tg_id, session, call.data)
        except Exception:
            if call.data == CB_CANCEL or launch:
                self._clear(tg_id, session)
            raise

    def _cancel(self, tg_id, session):
        try:
            if session.scan and len(session.selected) != len(session.scan.candidates):
                session.scan.save_pending(session.recipients())
        finally:
            self._clear(tg_id, session)
        self._finish(session, "Отменено. Приглашения не отправлены." + _saved_notice(session.scan))

    def _refresh_preview(self, tg_id, session, data):
        with self._lock:
            if self._sessions.get(tg_id) is not session or session.stage != Stage.PREVIEW:
                return
            keyboard = _preview_keyboard(session)
            text = _preview_text(session) if data.startswith(CB_PAGE) else None
        if text:
            self._edit_preview(session, text, keyboard)
        else:
            self._bot.edit_message_reply_markup(session.chat_id, session.message_id, reply_markup=keyboard)

    def _run(self, tg_id, session, recipients=None):
        preview_shown = False
        try:
            if recipients is not None:
                title = "📨 Отправляю приглашения"
                details = f"Проверяю выбранные профили…\nПриглашений отправлено: 0 из {len(recipients)}"
            elif session.load_contacts:
                title = "🔎 Загружаю «Мои контакты»"
                details = f"Нужно найти HR: {session.requested}"
            else:
                title = "🔎 Ищу новые контакты"
                details = f"Нужно найти HR: {session.requested}"
            notice = None
            with Loading(
                self._bot, session.chat_id, title, details=details, message_id=session.message_id,
                reply_markup=_stop_keyboard(), stop_event=session.stop,
            ) as status, status.browser_slot(self._browser_lock) as ready:
                site = get_site(tg_id, "linkedin") if ready else None
                if session.stop.is_set():
                    notice = "Остановлено. Приглашения не отправлены."
                elif not site or not site.get("is_linked") or site["login"] != session.login:
                    notice = "Аккаунт LinkedIn изменился. Начните поиск заново."
                elif recipients is None:
                    scan = self._service.find_candidates(
                        tg_id, session.stop, requested=session.requested, load_contacts=session.load_contacts,
                        on_progress=lambda pages, found, target, profiles: status.update(
                            f"Найдено HR: {found} из {target}\n"
                            f"Проверено профилей: {profiles}\nПроверено страниц: {pages}",
                            title="🔎 Ищу новые контакты",
                        ),
                    )
                else:
                    report = self._service.send(
                        tg_id, recipients, session.stop,
                        lambda done, total, result: status.update(
                            f"Приглашений отправлено: {result.sent} из {total}\n"
                            f"Проверено получателей: {done}\nБез подтверждения: {len(result.unconfirmed)}"
                            + (f"\nИщу замену. Проверено страниц: {session.scan.pages}."
                               if done >= total and result.sent < total else ""),
                        ),
                        scan=session.scan,
                    )

            if notice:
                self._finish(session, notice)
            elif recipients is not None:
                summary = _summary(report, len(recipients), session.stop.is_set())
                self._finish(session, summary + _saved_notice(session.scan))
            elif session.stop.is_set():
                self._finish(session, "Поиск остановлен." + _saved_notice(scan))
            elif scan.remaining and not scan.networks:
                self._offer_contacts(session)
                preview_shown = True
            else:
                self._show_candidates(session, scan)
                preview_shown = bool(scan.candidates)
        except Exception as error:
            message = error_message(error)
            log(f"Ошибка приглашений: {type(error).__name__} — {message}")
            self._finish(session, message)
        finally:
            if not preview_shown:
                self._clear(tg_id, session)

    def _offer_contacts(self, session):
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton("Загрузить мои контакты", callback_data=CB_LOAD_CONTACTS))
        keyboard.add(types.InlineKeyboardButton("Отмена", callback_data=CB_CANCEL))
        with self._lock:
            session.stage = Stage.OFFER
        self._bot.edit_message_text(
            "В очереди и истории рассылки нет подходящих HR. "
            "Могу найти их в разделе LinkedIn «Мои контакты».",
            session.chat_id, session.message_id, reply_markup=keyboard,
        )

    def _show_candidates(self, session, scan: Scan):
        if not scan.remaining:
            return self._finish(session, LIMIT_REACHED)
        if not scan.candidates:
            return self._finish(
                session,
                f"Проверено сетей HR: {len(scan.networks)}. Страниц LinkedIn: {scan.pages}. "
                "Новых HR для приглашения не нашёл." + (f"\n{scan.warning}" if scan.warning else ""),
            )
        with self._lock:
            session.scan = scan
            session.stage = Stage.PREVIEW
            session.selected = set(range(1, len(scan.candidates) + 1))
            keyboard = _preview_keyboard(session)
            text = _preview_text(session)
        self._edit_preview(session, text, keyboard)

    def _edit_preview(self, session, text, keyboard):
        self._bot.edit_message_text(
            text, session.chat_id, session.message_id,
            parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard,
        )

    def _finish(self, session, text):
        if session.message_id:
            try:
                self._bot.edit_message_text(
                    text, session.chat_id, session.message_id, reply_markup=info_keyboard(),
                )
                return
            except Exception as error:
                log(f"Не удалось заменить сообщение: {type(error).__name__}")
        send_info(self._bot, session.chat_id, text)

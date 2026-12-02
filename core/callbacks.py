import time

from telebot import types

from core.bot_shared import remember_main_menu

from core.db import (
    clear_site_data,
    cleanup_archive,
    get_archive_vacancies,
    get_fresh_vacancies,
    get_site,
    get_user,
    move_fresh_to_archive,
    set_auto_search,
)

# ================================
#  DELETE SITE CALLBACKS
# ================================

def register_delete_callbacks(bot, build_sites_keyboard):
    @bot.callback_query_handler(func=lambda c: c.data.startswith("del_"))
    def delete_site_data_request(call):
        tg_id = call.from_user.id
        site = call.data.split("_", 1)[1]
        bot.answer_callback_query(call.id)

        kb = types.InlineKeyboardMarkup()
        kb.add(
            types.InlineKeyboardButton("❌ Отмена", callback_data="cancel_delete"),
            types.InlineKeyboardButton(
                f"✅ Да, удалить {site}",
                callback_data=f"confirm_del_{site}"
            )
        )

        bot.edit_message_text(
            f"Вы уверены, что хотите удалить данные сайта *{site}*?\n"
            f"Это действие необратимо.",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=kb,
            parse_mode="Markdown"
        )

    @bot.callback_query_handler(func=lambda c: c.data.startswith("confirm_del_"))
    def delete_site_data_confirm(call):
        tg_id = call.from_user.id
        site = call.data.split("_", 2)[2]
        bot.answer_callback_query(call.id)

        chat_id = call.message.chat.id
        msg_id = call.message.message_id

        frames = ["🗑 Удаление данных...", "🗑▫️▫️▫️", "🗑🔸▫️▫️", "🗑🔸🔸▫️",
                  "🗑🔸🔸🔸", "🗑 Готово!"]

        for frame in frames:
            try:
                bot.edit_message_text(frame, chat_id, msg_id)
                time.sleep(0.25)
            except:
                pass

        clear_site_data(tg_id, site)

        bot.edit_message_text(
            f"🗑 Данные сайта *{site}* успешно удалены.",
            chat_id,
            msg_id,
            reply_markup=build_sites_keyboard(tg_id),
            parse_mode="Markdown"
        )
        remember_main_menu(tg_id, chat_id, msg_id)

    @bot.callback_query_handler(func=lambda c: c.data == "cancel_delete")
    def delete_cancel(call):
        tg_id = call.from_user.id
        bot.answer_callback_query(call.id, "Отменено.")

        bot.edit_message_text(
            "Удаление отменено.",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=build_sites_keyboard(tg_id)
        )
        remember_main_menu(tg_id, call.message.chat.id, call.message.message_id)


# ================================
#  AUTO SEARCH CALLBACKS
# ================================
def register_auto_search_callbacks(bot, build_sites_keyboard):
    @bot.callback_query_handler(func=lambda c: c.data == "toggle_auto_linkedin")
    def toggle_auto(call):
        tg_id = call.from_user.id
        bot.answer_callback_query(call.id)

        user = get_user(tg_id)
        if not user:
            bot.send_message(call.message.chat.id, "⚠️ Ошибка: нет данных пользователя.")
            return

        ln = next((s for s in user["sites"] if s["site"] == "linkedin"), None)
        if not ln or not ln.get("is_linked"):
            bot.send_message(call.message.chat.id, "⚠️ Сначала авторизуйтесь на LinkedIn.")
            return

        new_state = not ln.get("auto_search", False)
        set_auto_search(tg_id, "linkedin", new_state)

        try:
            bot.edit_message_reply_markup(
                call.message.chat.id,
                call.message.message_id,
                reply_markup=build_sites_keyboard(tg_id)
            )
            remember_main_menu(tg_id, call.message.chat.id, call.message.message_id)
        except:
            pass


def register_new_jobs_callback(bot, enqueue_parse_task, get_site):
    @bot.callback_query_handler(func=lambda call: call.data == "search_new_jobs")
    def search_new_jobs(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id

        site = get_site(tg_id, "linkedin")

        if not site or not site.get("is_linked"):
            bot.answer_callback_query(
                call.id,
                "⚠️ Сначала привяжите LinkedIn"
            )
            return

        queued = enqueue_parse_task(
            chat_id,
            tg_id,
            from_auto=False
        )

        bot.answer_callback_query(
            call.id,
            "🔍 Запускаю поиск..." if queued else "⏳ Поиск уже выполняется, подождите."
        )


# ================================
#  JOBS-SOURCE CALLBACKS (Viewer Engine caller side)
# ================================
#
# Раньше "Свежие", "Архив" и "Последние" вакансии регистрировались тремя
# почти идентичными функциями (проверка → актуализация данных → fetch →
# viewer_open), отличавшимися только источником данных. Теперь вся
# общая часть живёт в одном месте — register_jobs_source_callback() — а
# каждый конкретный источник лишь описывает, ЧТО и КАК получить.
# Сам движок отображения (JobViewer.open) ничего не знает
# ни об одном из этих источников.

def register_jobs_source_callback(
    bot,
    viewer_open,
    callback_data,
    fetch_jobs,
    empty_message,
    precheck=None,
    live=False,
):
    """
    Универсальная регистрация кнопки-источника вакансий для Viewer Engine.

    callback_data — на какой callback_data реагировать ("fresh_jobs" и т.п.).
    fetch_jobs(tg_id) -> list — как достать вакансии из конкретного
        источника (архив, свежие, избранное, live-сессия и т.д.); вся
        специфика источника инкапсулирована здесь.
    precheck(tg_id) -> str | None — опциональная проверка перед показом
        (например, "сначала подключите LinkedIn"); если вернула текст —
        вьювер не открывается, текст показывается всплывающим уведомлением.
    empty_message — что показать, если fetch_jobs() вернул пустой список.
    live — передаётся как есть в JobViewer.open.
    """

    @bot.callback_query_handler(func=lambda c: c.data == callback_data)
    def _handler(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id

        if precheck:
            warning = precheck(tg_id)
            if warning:
                bot.answer_callback_query(call.id, warning)
                return

        jobs = fetch_jobs(tg_id)

        if not jobs:
            bot.answer_callback_query(call.id, empty_message)
            return

        bot.answer_callback_query(call.id)

        viewer_open(chat_id, tg_id, jobs, live=live)


def _require_linkedin_notifications(tg_id):
    """Общий precheck для 'Свежие' и 'Последние': LinkedIn привязан + включены уведомления."""
    site = get_site(tg_id, "linkedin")

    if not site or not site.get("is_linked"):
        return "⚠️ Сначала подключите LinkedIn."

    if not site.get("auto_search"):
        return "⚠️ Сначала включите уведомления."

    return None


def _fetch_fresh_jobs(tg_id):
    # Актуализируем Fresh перед показом: просроченные вакансии
    # переносятся в Archive и не должны попасть в список "свежих".
    # Это тот же источник данных, что используется для счётчика
    # в кнопке "🆕 Свежие вакансии (N)" (см. get_fresh_vacancies_count),
    # поэтому число на кнопке всегда совпадает с тем, что покажется по клику.
    move_fresh_to_archive()
    return get_fresh_vacancies()


def _fetch_archive_jobs(tg_id):
    # Актуализируем Archive перед показом: переносим просроченные
    # из Fresh и чистим саму Archive от записей старше её TTL.
    move_fresh_to_archive()
    cleanup_archive()
    return get_archive_vacancies()


def register_fresh_jobs_callback(bot, viewer_open):
    register_jobs_source_callback(
        bot,
        viewer_open,
        callback_data="fresh_jobs",
        fetch_jobs=_fetch_fresh_jobs,
        empty_message="⚠️ Нет свежих вакансий.",
        precheck=_require_linkedin_notifications,
        live=False,
    )


def register_archive_jobs_callback(bot, viewer_open):
    register_jobs_source_callback(
        bot,
        viewer_open,
        callback_data="archive_jobs",
        fetch_jobs=_fetch_archive_jobs,
        empty_message="📚 Архив вакансий пуст.",
        precheck=None,
        live=False,
    )


def register_latest_jobs_callback(bot, viewer_open):
    register_jobs_source_callback(
        bot,
        viewer_open,
        callback_data="open_latest_jobs",
        fetch_jobs=_fetch_fresh_jobs,
        empty_message="⚠️ Нет свежих вакансий.",
        precheck=_require_linkedin_notifications,
        live=False,
    )


# ================================
#  LOGIN / PASSWORD / SEARCH CALLBACKS
# ================================
def register_search_callbacks(bot, build_sites_keyboard, ask_password, add_site, get_user, init_user, enqueue_parse_task):
    # ----- CANCEL LOGIN -----
    @bot.callback_query_handler(func=lambda c: c.data == "cancel_login")
    def cancel_login(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        bot.answer_callback_query(call.id)
        bot.clear_step_handler_by_chat_id(chat_id)

        bot.edit_message_text(
            "❌ Авторизация отменена.",
            chat_id,
            call.message.message_id,
            reply_markup=build_sites_keyboard(tg_id)
        )

    # ----- SELECT SITE -----
    @bot.callback_query_handler(func=lambda c: c.data.startswith("site_"))
    def site_select(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        bot.answer_callback_query(call.id)

        site = call.data.split("_", 1)[1].strip().lower()

        user = get_user(tg_id)
        if not user:
            init_user(tg_id)
            user = get_user(tg_id)

        site_obj = next((s for s in user["sites"] if s["site"] == site), None)

        if site_obj and site_obj.get("is_linked"):
            return

        if not site_obj:
            add_site(tg_id, site, login="", password="")

        login_msg = bot.send_message(
            chat_id,
            f"📝 Введите логин для {site}:"
        )

        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("❌ Отменить авторизацию", callback_data="cancel_login"))

        bot.send_message(
            chat_id,
            "Если хотите отменить авторизацию → нажмите кнопку ниже:",
            reply_markup=kb
        )

        bot.clear_step_handler_by_chat_id(chat_id)
        bot.register_next_step_handler(
            login_msg,
            lambda msg: ask_password(msg, site, login_msg.message_id)
        )

    # ----- MANUAL SEARCH -----
    @bot.callback_query_handler(func=lambda c: c.data == "start_search")
    def start(call):

        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        bot.answer_callback_query(call.id)

        site = get_site(tg_id, "linkedin")
        if not site or not site.get("is_linked"):
            bot.send_message(chat_id, "❌ Не авторизованы на LinkedIn.")
            return

        queued = enqueue_parse_task(chat_id, tg_id, from_auto=False)
        bot.send_message(
            chat_id,
            "🔍 Начинаю поиск вакансий…" if queued else "⏳ Поиск уже выполняется, подождите."
        )

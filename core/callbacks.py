from telebot import types

from core.bot_shared import remember_main_menu
from core.button_tasks import acknowledge_first
from core.notifications import info_keyboard, send_info

from core.db import (
    clear_site_data,
    get_archive_vacancies,
    get_fresh_vacancies,
    get_site,
    get_user,
    set_auto_search,
)

# ================================
#  DELETE SITE CALLBACKS
# ================================

def register_delete_callbacks(bot, build_sites_keyboard, *, disconnect_linkedin=None):
    def restore_menu(tg_id, chat_id, message_id):
        bot.edit_message_text(
            "Главное меню", chat_id, message_id, reply_markup=build_sites_keyboard(tg_id)
        )
        remember_main_menu(tg_id, chat_id, message_id)

    @bot.callback_query_handler(func=lambda c: c.data.startswith("del_"))
    @acknowledge_first(bot)
    def delete_site_data_request(call):
        site = call.data.split("_", 1)[1]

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
    @acknowledge_first(bot)
    def delete_site_data_confirm(call):
        tg_id = call.from_user.id
        site = call.data.split("_", 2)[2]

        chat_id = call.message.chat.id
        msg_id = call.message.message_id

        clear_site_data(tg_id, site)
        if site == "linkedin" and disconnect_linkedin:
            disconnect_linkedin(tg_id)

        restore_menu(tg_id, chat_id, msg_id)
        send_info(bot, chat_id, f"🗑 Данные сайта {site} успешно удалены.")

    @bot.callback_query_handler(func=lambda c: c.data == "cancel_delete")
    @acknowledge_first(bot, "Отменено.")
    def delete_cancel(call):
        tg_id = call.from_user.id

        restore_menu(tg_id, call.message.chat.id, call.message.message_id)


# ================================
#  AUTO SEARCH CALLBACKS
# ================================
def register_auto_search_callbacks(bot, build_sites_keyboard):
    @bot.callback_query_handler(func=lambda c: c.data == "toggle_auto_linkedin")
    @acknowledge_first(bot)
    def toggle_auto(call):
        tg_id = call.from_user.id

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
    @acknowledge_first(bot)
    def search_new_jobs(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id

        site = get_site(tg_id, "linkedin")

        if not site or not site.get("is_linked"):
            send_info(bot, chat_id, "⚠️ Сначала привяжите LinkedIn.")
            return

        queued = enqueue_parse_task(
            chat_id,
            tg_id,
            from_auto=False
        )

        # При успешной постановке в очередь статус пришлёт сам обработчик поиска.
        if not queued:
            send_info(bot, chat_id, "⏳ Поиск уже выполняется, подождите.")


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
        вьювер не открывается, бот показывает уведомление с кнопкой «ОК».
    empty_message — что показать, если fetch_jobs() вернул пустой список.
    live — передаётся как есть в JobViewer.open.
    """

    @bot.callback_query_handler(func=lambda c: c.data == callback_data)
    @acknowledge_first(bot)
    def _handler(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id

        if precheck:
            warning = precheck(tg_id)
            if warning:
                send_info(bot, chat_id, warning)
                return

        jobs = fetch_jobs(tg_id)

        if not jobs:
            send_info(bot, chat_id, empty_message)
            return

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
    return get_fresh_vacancies()


def _fetch_archive_jobs(tg_id):
    # Актуализируем Archive перед показом: переносим просроченные
    # из Fresh и чистим саму Archive от записей старше её TTL.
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
def register_search_callbacks(bot, ask_password, add_site, get_user, init_user, enqueue_parse_task):
    # ----- CANCEL LOGIN -----
    @bot.callback_query_handler(func=lambda c: c.data == "cancel_login")
    @acknowledge_first(bot)
    def cancel_login(call):
        chat_id = call.message.chat.id
        bot.clear_step_handler_by_chat_id(chat_id)

        bot.edit_message_text(
            "❌ Авторизация отменена.",
            chat_id,
            call.message.message_id,
            reply_markup=info_keyboard(),
        )

    # ----- SELECT SITE -----
    @bot.callback_query_handler(func=lambda c: c.data.startswith("site_"))
    @acknowledge_first(bot)
    def site_select(call):
        tg_id = call.from_user.id
        chat_id = call.message.chat.id

        site = call.data.split("_", 1)[1].strip().lower()

        if site == "hh":
            send_info(bot, chat_id, "Эта функция в разработке.")
            return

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
    @acknowledge_first(bot)
    def start(call):

        tg_id = call.from_user.id
        chat_id = call.message.chat.id
        site = get_site(tg_id, "linkedin")
        if not site or not site.get("is_linked"):
            bot.send_message(chat_id, "❌ Не авторизованы на LinkedIn.")
            return

        queued = enqueue_parse_task(chat_id, tg_id, from_auto=False)
        if not queued:
            send_info(bot, chat_id, "⏳ Поиск уже выполняется, подождите.")

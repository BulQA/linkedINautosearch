import os
import re
import sys
import time
import threading
import traceback
from queue import Queue

from dotenv import load_dotenv

from telebot import TeleBot, types

from core.console import log
from core.notifications import register_info_callback, send_info
from core.bot_shared import (
    AUTO_SEARCH_INTERVAL,
    remember_main_menu,
    get_main_menu,
    all_main_menu_tg_ids,
)

from core.callbacks import (
    register_archive_jobs_callback,
    register_auto_search_callbacks,
    register_delete_callbacks,
    register_fresh_jobs_callback,
    register_latest_jobs_callback,
    register_new_jobs_callback,
    register_search_callbacks,
)

# Viewer Engine — единый механизм отображения/навигации по вакансиям,
# не зависящий от источника данных (архив, свежие, live-поиск и т.д.).
# См. job_viewer.py.
from vacancies.job_viewer import JobViewer

from core.db import (
    add_sent_links,
    add_site,
    get_sent_links,
    get_site,
    get_user,
    get_users_with_auto_search,
    init_user,
    matching_fresh_vacancies,
    reset_user_session,
    save_fresh_vacancies,
    move_fresh_to_archive,
    cleanup_archive,
    set_linked,
    update_cookies,
    update_last_search_ts,
    get_fresh_vacancies_count
)

from core.linkedin_auth import auth_site, linkedin_auth_animation
from HR.hr_filter import HrContactFilter, load_filter_config
from HR.outreach_callbacks import CB_START as HR_OUTREACH_CALLBACK, register_outreach_callbacks
from HR.outreach_service import OutreachService
from core.linkedin_parser import run_linkedin_job_search
from core.locator_watchdog import check_and_fix_locators
from vacancies.live_jobs import live_session_manager
from vacancies.locators import canonical_job_link

# ======================== НАСТРОЙКИ ========================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN не найден в .env")

bot = TeleBot(BOT_TOKEN)
job_viewer = JobViewer(bot, live_session_manager)

log("🤖 Бот запущен. Ждём /start ...")

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# ======================== ОЧЕРЕДЬ ПАРСИНГА ========================

parse_queue = Queue()
parsing_lock = threading.Lock()

# tg_id, для которых задача уже стоит в очереди либо выполняется прямо
# сейчас. Нужно, чтобы enqueue_parse_task() не плодил дубликаты: один
# полный прогон по всем запросам может идти дольше интервала, а auto_search_loop
# и ручной "🔍 Найти вакансии" могут захотеть поставить в очередь ЕЩЁ
# одну задачу для того же пользователя, пока предыдущая ещё не закончилась
# (parsing_lock лишь гарантирует, что физически не запустятся два браузера
# ОДНОВРЕМЕННО, но НЕ мешает очереди бесконтрольно расти — задачи просто
# выполнятся одна за другой, без пауз между ними, вместо раза в 90 минут).
tasks_in_progress_lock = threading.Lock()
tasks_in_progress = set()


def enqueue_parse_task(chat_id, tg_id, from_auto=False):
    with tasks_in_progress_lock:
        if tg_id in tasks_in_progress:
            return False

        tasks_in_progress.add(tg_id)

    parse_queue.put({
        "chat_id": chat_id,
        "tg_id": tg_id,
        "from_auto": from_auto,
        "timestamp": time.time()
    })

    return True


def release_parse_task(tg_id):
    with tasks_in_progress_lock:
        tasks_in_progress.discard(tg_id)


# ======================== ВСПОМОГАТЕЛЬНЫЕ ========================

def safe_delete(chat_id, msg_id):
    try:
        bot.delete_message(chat_id, msg_id)
    except:
        pass


# ======================== ФИЛЬТР УНИКАЛЬНЫХ ВАКАНСИЙ ========================

def filter_unique_jobs(tg_id, jobs):
    """Отбираем вакансии пользователя. Сохраняем ссылки только после ответа Telegram."""
    sent = get_sent_links(tg_id)
    sent_links = {canonical_job_link(e["link"]) for e in sent}

    unique = []
    for job in jobs:
        link = canonical_job_link(job.get("link"))
        if not link or link in sent_links:
            continue
        sent_links.add(link)
        unique.append(job)

    return unique


# ======================== КЛАВИАТУРА САЙТОВ ========================

def build_sites_keyboard(tg_id):
    user = get_user(tg_id)
    if not user:
        return types.InlineKeyboardMarkup()

    sites = {s["site"]: s for s in user["sites"]}
    kb = types.InlineKeyboardMarkup(row_width=2)

    ln = sites.get("linkedin")
    ln_linked = ln.get("is_linked", False) if ln else False
    ln_auto = ln.get("auto_search", False) if ln else False

    hh = sites.get("hh")
    hh_linked = hh.get("is_linked", False) if hh else False

    kb.add(
        types.InlineKeyboardButton(
            f"LinkedIn {'✅' if ln_linked else '❌'}",
            callback_data="site_linkedin"
        ),
        types.InlineKeyboardButton(
            f"hh {'✅' if hh_linked else '❌'}",
            callback_data="site_hh"
        )
    )

    del_buttons = []

    if ln_linked:
        del_buttons.append(
            types.InlineKeyboardButton(
                "🗑 Отвязать LinkedIn",
                callback_data="del_linkedin"
            )
        )

    if hh_linked:
        del_buttons.append(
            types.InlineKeyboardButton(
                "🗑 Отвязать hh",
                callback_data="del_hh"
            )
        )

    if del_buttons:
        kb.add(*del_buttons)

    # Управление уведомлениями доступно только после привязки LinkedIn
    if ln_linked:
        kb.add(
            types.InlineKeyboardButton(
                "⏹ Выключить уведомления"
                if ln_auto else
                "▶️ Получать уведомления о вакансиях",
                callback_data="toggle_auto_linkedin"
            )
        )

    if ln_linked:
        kb.add(
            types.InlineKeyboardButton(
                "📨 Найти HR-контакты",
                callback_data=HR_OUTREACH_CALLBACK
            )
        )

    # Архив доступен всем
    buttons = []

    # Свежие вакансии доступны только при включенных уведомлениях
    if ln_linked and ln_auto:
        fresh_count = get_fresh_vacancies_count()

        fresh_text = (
            f"🆕 Свежие вакансии ({fresh_count})"
            if fresh_count
            else "🆕 Свежие вакансии"
        )

        buttons.append(
            types.InlineKeyboardButton(
                fresh_text,
                callback_data="fresh_jobs"
            )
        )

    buttons.append(
        types.InlineKeyboardButton(
            "📚 Архив вакансий",
            callback_data="archive_jobs"
        )
    )

    kb.add(*buttons)

    return kb


def refresh_main_menu_markup(tg_id):
    """
    Точечно обновляет разметку (только кнопки, без текста) последнего
    показанного пользователю главного меню — в частности, счётчик на
    кнопке "🆕 Свежие вакансии (N)".

    Вызывается из фоновых задач (auto_search_loop -> run_search_async),
    когда количество свежих вакансий в БД могло измениться, а пользователь
    ничего не нажимал и поэтому build_sites_keyboard() иначе бы не
    пересчиталась.

    Безопасна: если меню не найдено, сообщение удалено пользователем,
    либо Telegram ругается на "message is not modified" (разметка не
    изменилась) — просто игнорируем, дальнейшую работу бота это не должно
    останавливать.
    """
    location = get_main_menu(tg_id)
    if not location:
        return

    chat_id, message_id = location

    try:
        bot.edit_message_reply_markup(
            chat_id,
            message_id,
            reply_markup=build_sites_keyboard(tg_id),
        )
    except Exception:
        pass


def refresh_all_main_menus():
    """
    Вызывает refresh_main_menu_markup() для всех пользователей с открытым
    главным меню.

    get_fresh_vacancies_count() — общий счётчик на всю БД, а не персональный
    для конкретного tg_id. Поэтому когда авто-поиск ОДНОГО пользователя
    находит новые вакансии, число на кнопке должно обновиться у ВСЕХ,
    кто сейчас смотрит на своё меню — иначе они увидят рассинхрон.
    """
    for tg_id in all_main_menu_tg_ids():
        refresh_main_menu_markup(tg_id)


# ======================== START ========================

@bot.message_handler(commands=["start"])
def start_cmd(message):
    tg_id = message.from_user.id
    chat_id = message.chat.id

    init_user(tg_id)
    reset_user_session(tg_id)

    menu_msg = bot.send_message(
        chat_id,
        "👋 Привет! \n\nЯ бот который поможет тебе найти работу.\n\nДля начала выбери сайт для авторизации:",
        reply_markup=build_sites_keyboard(tg_id)
    )
    remember_main_menu(tg_id, chat_id, menu_msg.message_id)

    site = get_site(tg_id, "linkedin")


# ======================== ВВОД ПАРОЛЯ ========================

def ask_password(message, site, login_prompt_msg_id):
    tg_id = message.from_user.id
    chat_id = message.chat.id

    bot.clear_step_handler_by_chat_id(chat_id)

    if message.content_type != "text":
        retry = bot.send_message(chat_id, "⚠️ Логин должен быть текстом.")
        return bot.register_next_step_handler(
            retry, lambda m: ask_password(m, site, login_prompt_msg_id)
        )

    login = message.text.strip()

    if login.startswith("/") or not EMAIL_REGEX.match(login):
        retry = bot.send_message(chat_id, "⚠️ Некорректный email.")
        return bot.register_next_step_handler(
            retry, lambda m: ask_password(m, site, login_prompt_msg_id)
        )

    threading.Timer(5, lambda: safe_delete(chat_id, message.message_id)).start()

    add_site(tg_id, site, login, "")

    try:
        bot.edit_message_reply_markup(chat_id, login_prompt_msg_id, reply_markup=None)
    except:
        pass

    pass_msg = bot.send_message(
        chat_id,
        f"🔑 Теперь введите пароль для {site}:\n"
        "Требования: минимум 6 символов, буква, цифра и спецсимвол."
    )

    bot.register_next_step_handler(
        pass_msg,
        lambda msg: finalize_auth(msg, site, login, pass_msg.message_id)
    )


# ======================== ФИНАЛЬНАЯ АВТОРИЗАЦИЯ ========================

def finalize_auth(message, site, login, pass_msg_id):
    tg_id = message.from_user.id
    chat_id = message.chat.id

    log(f"tg_id={tg_id}, site={site}, msg_id={message.message_id}")

    bot.clear_step_handler_by_chat_id(chat_id)

    try:
        if message.content_type != "text":
            retry = bot.send_message(chat_id, "⚠️ Пароль должен быть текстом.")
            return bot.register_next_step_handler(
                retry, lambda m: finalize_auth(m, site, login, pass_msg_id)
            )

        password = message.text.strip()

        if (
                len(password) < 6 or
                not any(ch.isdigit() for ch in password) or
                not any(ch.isalpha() for ch in password) or
                not any(ch in "!@#$%^&*()_+-=<>?/" for ch in password) or
                " " in password or password.startswith("/")
        ):
            retry = bot.send_message(chat_id, "⚠️ Пароль слишком простой!")
            return bot.register_next_step_handler(
                retry, lambda m: finalize_auth(m, site, login, pass_msg_id)
            )

        threading.Timer(5, lambda: safe_delete(chat_id, message.message_id)).start()

        add_site(tg_id, site, login, password)

        if site == "linkedin":
            flag = [True]

            anim = threading.Thread(
                target=linkedin_auth_animation,
                args=(bot, chat_id, flag),
                daemon=True
            )
            anim.start()

            try:
                ok, cookies = auth_site(login, password)
            except Exception as e:
                flag[0] = False
                log(traceback.format_exc().rstrip(), file=sys.stderr)
                bot.send_message(
                    chat_id,
                    f"⚠️ Внутренняя ошибка авторизации:\n<code>{e}</code>",
                    parse_mode="HTML"
                )
                return

            flag[0] = False

        else:
            ok = True
            cookies = []

        if not ok:
            set_linked(tg_id, site, False)
            bot.send_message(
                chat_id,
                "❌ <b>Ошибка входа.</b>\nПроверь логин/пароль или попробуй позже.",
                parse_mode="HTML",
            )
            return

        update_cookies(tg_id, site, cookies)
        set_linked(tg_id, site, True)

        refresh_main_menu_markup(tg_id)
        send_info(
            bot,
            chat_id,
            "✨ <b>Авторизация успешна!</b>",
            parse_mode="HTML",
        )

    except Exception as e:
        log(traceback.format_exc().rstrip(), file=sys.stderr)
        bot.send_message(
            chat_id,
            f"🔥 Критическая ошибка в finalize_auth:\n<code>{e}</code>",
            parse_mode="HTML"
        )


# ========================= JOBS VIEWER =============================
#
# Отображение/навигация/live-обновление — в job_viewer.py (Viewer Engine).
# Здесь остаётся только регистрация источников данных (см. ниже).


# ======================== РЕГИСТРАЦИЯ CALLBACKS ========================

register_info_callback(bot)

register_delete_callbacks(
    bot,
    build_sites_keyboard,
)

register_auto_search_callbacks(
    bot,
    build_sites_keyboard,
)

job_viewer.register_callbacks()

register_search_callbacks(
    bot,
    ask_password,
    add_site,
    get_user,
    init_user,
    enqueue_parse_task,
)

register_new_jobs_callback(
    bot,
    enqueue_parse_task,
    get_site,
)

register_fresh_jobs_callback(bot, job_viewer.open)

register_archive_jobs_callback(bot, job_viewer.open)

register_latest_jobs_callback(bot, job_viewer.open)

# Рассылка HR использует тот же parsing_lock, что и парсер вакансий:
# одновременно может работать только один браузер.
register_outreach_callbacks(
    bot,
    OutreachService(HrContactFilter(load_filter_config())),
    parsing_lock,
)


# ======================== АСИНХРОННЫЙ ПОИСК ВАКАНСИЙ ========================

def run_search_async(chat_id, tg_id, from_auto=False):
    """
    Поиск вакансий в отдельном потоке.

    from_auto = True  -> запуск авто-поиска
    from_auto = False -> ручной запуск
    """

    if not from_auto:
        send_info(bot, chat_id, "🔍 Запускаю поиск вакансий...")

    # Сохраняем каждую пачку сразу. В live-сессии видны добавления в общую БД.
    inserted = 0

    def on_jobs_batch(jobs):
        nonlocal inserted
        saved = save_fresh_vacancies(jobs)

        if saved:
            inserted += len(saved)
            live_session_manager.append(tg_id, saved)
            refresh_all_main_menus()

    try:
        res = run_linkedin_job_search(
            tg_id,
            live_session_manager=live_session_manager,
            on_jobs=on_jobs_batch,
        )

    except Exception as e:

        bot.send_message(
            chat_id,
            f"⚠️ Ошибка работы парсера:\n<code>{e}</code>",
            parse_mode="HTML",
        )
        return

    if not isinstance(res, dict) or "error" in res:
        bot.send_message(chat_id, "⚠️ Ошибка загрузки вакансий.")
        return

    raw_jobs = res.get("items", [])

    updated_cookies = res.get("cookies")

    if updated_cookies and any(
            c.get("name") == "li_at" for c in updated_cookies
    ):
        update_cookies(
            tg_id,
            "linkedin",
            updated_cookies,
        )

        log(
            f"✔ Куки LinkedIn для {tg_id} обновлены."
        )

    # В выдачу могли попасть вакансии, уже сохранённые при поиске другого пользователя.
    matched = matching_fresh_vacancies(raw_jobs)
    jobs_for_user = filter_unique_jobs(tg_id, matched)
    cleanup_archive()
    refresh_all_main_menus()
    update_last_search_ts(
        tg_id,
        "linkedin",
        time.time(),
    )

    log(f"Карточек QA с повторами: {len(raw_jobs)}")
    log(f"Уникальных свежих вакансий из этого поиска: {len(matched)}")
    log(f"Добавлено в общую базу за этот поиск: {inserted}")
    log(f"Вакансий для уведомления пользователя: {len(jobs_for_user)}")

    completed = res.get("requests_completed", 0)
    total = res.get("requests_total", 0)
    partial = f"⚠️ Выполнено запросов: {completed}/{total}.\n" if completed < total else ""
    if not jobs_for_user:
        if not from_auto:
            send_info(bot, chat_id, partial + "Новых вакансий в проверенных результатах нет.")
        return

    send_info(
        bot,
        chat_id,
        partial + f"✨ Новых вакансий LinkedIn для вас: {len(jobs_for_user)}.\n\n"
        "Они уже доступны в разделе «🆕 Свежие вакансии»."
    )
    add_sent_links(tg_id, [job["link"] for job in jobs_for_user])


# ======================== РАБОТНИК ОЧЕРЕДИ ========================

def parse_worker():
    """
    Обрабатывает очередь задач.
    """

    while True:

        task = parse_queue.get()

        try:

            chat_id = task["chat_id"]
            tg_id = task["tg_id"]
            from_auto = task["from_auto"]

            site = get_site(tg_id, "linkedin")

            if not site or not site.get("is_linked"):
                log(f"Skip {tg_id}: LinkedIn не привязан.")
                continue

            cookies = site.get("cookies", [])

            log(f"Проверяю локаторы для {tg_id}...")

            try:
                locators_ok = check_and_fix_locators(cookies)

            except Exception as e:

                log(traceback.format_exc().rstrip(), file=sys.stderr)

                log(f"Ошибка проверки локаторов: {e}")

                locators_ok = False

            if not locators_ok:

                log(
                    "Не удалось автоматически восстановить локаторы."
                )

                if not from_auto:

                    try:
                        bot.send_message(
                            chat_id,
                            "⚠️ LinkedIn изменил структуру страницы. Попробуйте позже.",
                        )

                    except Exception:
                        pass

                continue

            with parsing_lock:

                log(
                    f"Старт парсинга пользователя {tg_id}"
                )

                run_search_async(
                    chat_id,
                    tg_id,
                    from_auto,
                )

        except Exception as e:

            log(f"Ошибка: {e}")

            log(traceback.format_exc().rstrip(), file=sys.stderr)

        finally:

            release_parse_task(task.get("tg_id"))

            parse_queue.task_done()

            time.sleep(1)


# ======================== АВТОПОИСК 24/7 ========================

def enqueue_due_auto_searches():
    """При запуске и в фоне интервал отсчитывается от последнего успешного поиска."""
    now = time.time()
    for tg_id in get_users_with_auto_search("linkedin"):
        site = get_site(tg_id, "linkedin")
        if not site or not site.get("is_linked"):
            continue
        last_ts = site.get("last_search_ts", 0)
        if last_ts and now - last_ts < AUTO_SEARCH_INTERVAL:
            continue
        if enqueue_parse_task(tg_id, tg_id, from_auto=True):
            log(f"Автопоиск поставлен в очередь для {tg_id}")


def auto_search_loop():
    previous_count = None
    while True:
        try:
            # Первая проверка выполняется сразу после старта процесса.
            count = get_fresh_vacancies_count()
            if previous_count is not None and previous_count != count:
                refresh_all_main_menus()
            previous_count = count
            enqueue_due_auto_searches()
        except Exception as e:

            log(f"Ошибка: {e}")

        time.sleep(60)


# ======================== ЗАПУСК БОТА ========================

if __name__ == "__main__":

    # ------------------------------------------------------
    # 🧹 ОЧИСТКА ПРОТУХШИХ ВАКАНСИЙ ПРИ СТАРТЕ
    # ------------------------------------------------------
    try:
        log("🧹 Очистка протухших вакансий в БД...")
        move_fresh_to_archive()
        cleanup_archive()
        log("✔ Очистка завершена.")
    except Exception as e:
        log(f"⚠️ Ошибка при очистке вакансий: {e}")

    # ------------------------------------------------------
    # ▶️ ЗАПУСК WORKER ПО ОЧЕРЕДИ
    # ------------------------------------------------------
    threading.Thread(
        target=parse_worker,
        daemon=True
    ).start()

    # ------------------------------------------------------
    # 🔁 ЗАПУСК ФОНОВОГО АВТОПОИСКА
    # ------------------------------------------------------
    threading.Thread(
        target=auto_search_loop,
        daemon=True
    ).start()

    # ------------------------------------------------------
    # 🤖 ЗАПУСК TELEGRAM-БОТА
    # ------------------------------------------------------
    try:
        bot.infinity_polling(timeout=60, long_polling_timeout=60)
    except Exception as e:
        log(f"❌ Критическая ошибка в polling(): {e}")
        log(traceback.format_exc().rstrip(), file=sys.stderr)

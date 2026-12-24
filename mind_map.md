# Карта проекта и каталог модулей

Документ сформирован по текущему дереву проекта. Для каждого Python-файла перечислены импорты и определения функций/классов, включая методы и вложенные функции. Содержимое `.env`, `secret.key` и пользовательские данные из `database.json` сюда не копируются.

## Карта компонентов

```mermaid
mindmap
  root((LinkedIn vacancy bot))
    bot.py[точка запуска Telegram-бота]
    core[общее ядро]
      callbacks[обработчики Telegram]
      button_tasks[очередь действий пользователя]
      loading[анимация долгих задач в Telegram]
      db[TinyDB и шифрование учётных данных]
      driver_utils[Chrome и Selenium]
      linkedin_auth[авторизация LinkedIn]
      linkedin_parser[поиск вакансий]
      locator_watchdog[проверка локаторов]
      page_guard[проверка страницы на checkpoint]
    vacancies[работа с вакансиями]
      locators[CSS и XPath селекторы]
      live_jobs[состояние live-поиска]
      job_viewer[просмотр результатов]
      position_json[регионы и запросы]
      qa_keywords_json[фильтр QA]
    HR[поиск HR и рассылка]
      connections_parser[сбор контактов]
      hr_filter[фильтр по фамилии и должности]
      outreach_service[сценарий сканирования и отправки]
      message_sender[отправка сообщения]
      outreach_db[журнал отправок]
      invitations[Расширить сеть контактов]
        callbacks[количество приглашений, выбор HR по страницам и подтверждение]
        service[поиск уникальных получателей в сетях HR из очереди]
        linkedin[профиль, страницы контактов и приглашения]
        cards[карточки участников]
        cache[необработанные HR и страница для продолжения поиска]
        history[отдельный журнал приглашений]
    database_json[локальное хранилище]
    config[зависимости и локальные настройки]
```

## Структура файлов

```text
Проект/
├── bot.py
├── core/
├── HR/
├── vacancies/
├── requirements.txt
├── .env                  # локальный секрет, содержимое не документируется
├── secret.key            # локальный ключ шифрования, содержимое не документируется
├── database.json         # локальные данные, значения не документируются
├── hash_table.txt        # локальный/генерируемый файл; назначение не подтверждено исходниками
├── clean_code.md
├── mind_map.md
└── .idea/                # настройки IDE
```

## Python-модули: импорты и API

### `bot.py`

**Импорты:**
- `from core.bot_shared import AUTO_SEARCH_INTERVAL, remember_main_menu, get_main_menu, all_main_menu_tg_ids`
- `from core.callbacks import register_archive_jobs_callback, register_auto_search_callbacks, register_delete_callbacks, register_fresh_jobs_callback, register_latest_jobs_callback, register_new_jobs_callback, register_search_callbacks`
- `from core.db import add_sent_links, add_site, get_fresh_vacancies, get_sent_links, get_site, get_user, get_users_with_auto_search, init_user, reset_user_session, save_fresh_vacancies, move_fresh_to_archive, cleanup_archive, set_linked, update_cookies, update_last_search_ts, get_fresh_vacancies_count`
- `from core.linkedin_auth import auth_site`
- `from core.linkedin_parser import run_linkedin_job_search`
- `from core.loading import Loading`
- `from core.notifications import info_keyboard, register_info_callback, send_info`
- `from core.locator_watchdog import check_and_fix_locators`
- `from dotenv import load_dotenv`
- `from HR.hr_filter import HrContactFilter, load_filter_config`
- `from HR.invitations.callbacks import CB_START as HR_INVITE_CALLBACK, InvitationFlow`
- `from HR.invitations.service import InvitationService`
- `from HR.outreach_callbacks import CB_START as HR_OUTREACH_CALLBACK, register_outreach_callbacks`
- `from HR.outreach_service import OutreachService`
- `from queue import Queue`
- `from telebot import TeleBot, types`
- `from vacancies.job_viewer import JobViewer`
- `from vacancies.live_jobs import live_session_manager`
- `import os`
- `import re`
- `import threading`
- `import time`
- `import traceback`

**Функции и классы:**
- `enqueue_parse_task()`
- `release_parse_task()`
- `safe_delete()`
- `filter_unique_jobs()`
- `build_sites_keyboard()`
- `refresh_main_menu_markup()`
- `refresh_all_main_menus()`
- `start_cmd()`
- `ask_password()`
- `finalize_auth()`
- `_locators_ready()`
- `run_search_async()`
- `run_search_async.show_progress()`
- `run_search_async.on_jobs_batch()`
- `parse_worker()`
- `auto_search_loop()`

### `core/__init__.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- Определений функций и классов нет.

### `core/bot_shared.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- `remember_main_menu()`
- `get_main_menu()`
- `all_main_menu_tg_ids()`

### `core/button_tasks.py`

`acknowledge_first()` подтверждает нажатие в Telegram, затем `run_button_task()` ставит работу в очередь пользователя. Действия одного пользователя выполняются последовательно.

### `core/callbacks.py`

**Импорты:**
- `from core.bot_shared import remember_main_menu`
- `from core.db import clear_site_data, cleanup_archive, get_archive_vacancies, get_fresh_vacancies, get_site, get_user, move_fresh_to_archive, set_auto_search`
- `from telebot import types`
- `import time`

**Функции и классы:**
- `register_delete_callbacks()`
- `register_delete_callbacks.delete_site_data_request()`
- `register_delete_callbacks.delete_site_data_confirm()`
- `register_delete_callbacks.delete_cancel()`
- `register_auto_search_callbacks()`
- `register_auto_search_callbacks.toggle_auto()`
- `register_new_jobs_callback()`
- `register_new_jobs_callback.search_new_jobs()`
- `register_jobs_source_callback()`
- `register_jobs_source_callback._handler()`
- `_require_linkedin_notifications()`
- `_fetch_fresh_jobs()`
- `_fetch_archive_jobs()`
- `register_fresh_jobs_callback()`
- `register_archive_jobs_callback()`
- `register_latest_jobs_callback()`
- `register_search_callbacks()`
- `register_search_callbacks.cancel_login()`
- `register_search_callbacks.site_select()`
- `register_search_callbacks.start()`

### `core/config.py`

**Импорты:**
- `from cryptography.fernet import Fernet`
- `import os`

**Функции и классы:**
- `load_or_create_key()`
- `User: __init__(), set_linked(), is_linked(), set_cookies(), get_cookies()`
- `User.__init__()`
- `User.set_linked()`
- `User.is_linked()`
- `User.set_cookies()`
- `User.get_cookies()`

### `core/db.py`

**Импорты:**
- `from core.config import PASSWORD_KEY`
- `from cryptography.fernet import Fernet`
- `from tinydb import TinyDB, Query`
- `import json`
- `import os`
- `import threading`
- `import time`

**Функции и классы:**
- `ensure_db_integrity()`
- `encrypt()`
- `decrypt()`
- `get_user()`
- `create_user()`
- `init_user()`
- `get_sent_links()`
- `add_sent_links()`
- `add_site()`
- `update_settings()`
- `update_cookies()`
- `set_linked()`
- `get_site()`
- `clear_site_data()`
- `set_auto_search()`
- `update_last_search_ts()`
- `get_users_with_auto_search()`
- `reset_user_session()`
- `_vacancy_key()`
- `_build_dedup_index()`
- `_is_duplicate()`
- `vacancy_exists()`
- `fresh_vacancy_exists()`
- `archive_vacancy_exists()`
- `save_fresh_vacancies()`
- `get_fresh_vacancies()`
- `get_archive_vacancies()`
- `move_fresh_to_archive()`
- `cleanup_archive()`
- `get_fresh_vacancies_count()`

### `core/driver_utils.py`

**Импорты:**
- `from selenium.webdriver.common.action_chains import ActionChains`
- `from selenium.webdriver.common.by import By`
- `from selenium.webdriver.common.keys import Keys`
- `import random`
- `import re`
- `import subprocess`
- `import time`
- `import undetected_chromedriver as uc`

**Функции и классы:**
- `init_driver()`
- `random_sleep()`
- `get_random_user_agent()`
- `get_random_window_size()`
- `get_chrome_major_version()`
- `check_for_captcha()`
- `emulate_human_behavior()`

### `core/hh_auth.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- Определений функций и классов нет.

### `core/linkedin_auth.py`

**Импорты:**
- `from core.driver_utils import init_driver`
- `from selenium.webdriver.common.by import By`
- `from selenium.webdriver.support import expected_conditions as EC`
- `from selenium.webdriver.support.ui import WebDriverWait`
- `import time`

**Функции и классы:**
- `human_sleep()`
- `human_type()`
- `human_mouse_wiggle()`
- `human_scroll()`
- `try_close_stay_signed_popup()`
- `login_linkedin()`
- `auth_site()`

### `core/linkedin_parser.py`

**Импорты:**
- `from core.config import PROJECT_ROOT`
- `from core.db import get_site, set_linked, update_cookies`
- `from core.driver_utils import check_for_captcha, emulate_human_behavior, init_driver, random_sleep`
- `from core.linkedin_auth import auth_site, login_linkedin`
- `from selenium.webdriver.common.action_chains import ActionChains`
- `from selenium.webdriver.common.by import By`
- `from selenium.webdriver.common.keys import Keys`
- `from selenium.webdriver.support import expected_conditions as EC`
- `from selenium.webdriver.support.ui import WebDriverWait`
- `from urllib.parse import quote`
- `from vacancies.live_jobs import LiveSessionManager`
- `from vacancies.locators import JOB_VIEW_URL_TEMPLATE, candidate_list, extract_job_id_from_componentkey, load_locators`
- `import json`
- `import os`
- `import random`
- `import re`
- `import time`

**Функции и классы:**
- `load_qa_keywords()`
- `is_qa_job()`
- `generate_search_urls()`
- `find_first()`
- `has_no_results()`
- `parse_job_cards()`
- `apply_cookies()`
- `ensure_linkedin_session()`
- `ensure_authenticated()`
- `run_linkedin_job_search()`

### `core/loading.py`

`loading_frame()` формирует заголовок, строку с движущейся точкой и временем, а также текст текущего этапа. `Loading.update()` сохраняет последние счётчики. Отдельный поток обновляет одно сообщение с его кнопками каждые 1,5 секунды, после первой минуты — каждые 3 секунды. При ответе Telegram 429 индикатор учитывает `retry_after`.

`Loading.browser_slot()` показывает ожидание занятого браузера и проверяет сигнал остановки. Перед выводом результата `Loading` дожидается последнего обновления. Временный статус удаляется, а сообщение с кнопкой остановки остаётся для предпросмотра или итога.

Общий индикатор используется при входе в LinkedIn, поиске HR, расширении сети, отправке приглашений и сообщений, а также при ручном поиске вакансий. При автопоиске вакансий индикатор отключён.

### `core/locator_watchdog.py`

**Импорты:**
- `from core.db import users_table, get_site`
- `from core.driver_utils import init_driver`
- `from core.linkedin_parser import apply_cookies, generate_search_urls`
- `from datetime import datetime`
- `from selenium.common.exceptions import TimeoutException`
- `from selenium.webdriver.common.by import By`
- `from selenium.webdriver.support import expected_conditions as EC`
- `from selenium.webdriver.support.ui import WebDriverWait`
- `from vacancies.locators import load_locators, save_locators, candidate_list, set_active`
- `import os`
- `import sys`
- `import time`

**Функции и классы:**
- `get_test_search_url()`
- `find_linked_linkedin_user()`
- `try_selectors()`
- `verify_known_selectors()`
- `get_element_attrs()`
- `build_stable_selector()`
- `auto_discover_selectors()`
- `_auto_discover_href_mode()`
- `_auto_discover_componentkey_mode()`
- `_discover_positional_text_fields()`
- `_score_classes()`
- `guess_job_card_selector_by_scoring()`
- `_auto_discover_scoring_mode()`
- `diagnose_page_state()`
- `is_session_invalid()`
- `wait_for_job_signal()`
- `_check_and_fix_impl()`
- `check_and_fix_locators()`

### `core/page_guard.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- `SessionBlockedError (класс без методов)`
- `is_blocked_page()`
- `ensure_not_blocked()`

### `HR/__init__.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- Определений функций и классов нет.

### `HR/connections_parser.py`

**Импорты:**
- `from core.driver_utils import random_sleep`
- `from core.page_guard import ensure_not_blocked`
- `from HR.outreach_config import CONNECTIONS_URL, MAX_SCROLL_ROUNDS, STAGNANT_ROUNDS_TO_STOP`
- `from HR.outreach_models import Contact, normalize_profile_url`
- `from selenium.webdriver.common.by import By`
- `import re`

**Функции и классы:**
- `contact_from_card()`
- `collect_connections()`
- `_scroll_until_list_is_exhausted()`
- `_click_show_more_if_present()`

### `HR/hr_filter.py`

**Импорты:**
- `from dataclasses import dataclass`
- `from HR.outreach_models import Contact`
- `import json`
- `import os`
- `import re`

**Функции и классы:**
- `FilterConfig (класс без методов)`
- `_flatten()`
- `_compile_prefix_pattern()`
- `load_filter_config()`
- `extract_surname_parts()`
- `_ends_with_any()`
- `HrContactFilter: __init__(), is_target(), has_georgian_surname(), has_hr_title(), _mentions_georgia()`
- `HrContactFilter.__init__()`
- `HrContactFilter.is_target()`
- `HrContactFilter.has_georgian_surname()`
- `HrContactFilter.has_hr_title()`
- `HrContactFilter._mentions_georgia()`

### `HR/message_sender.py`

**Импорты:**
- `from core.driver_utils import random_sleep`
- `from core.page_guard import ensure_not_blocked`
- `from HR.outreach_models import Contact`
- `from selenium.common.exceptions import StaleElementReferenceException`
- `from selenium.webdriver.common.by import By`
- `from selenium.webdriver.common.keys import Keys`
- `from vacancies.locators import candidate_list`
- `import random`
- `import time`

**Функции и классы:**
- `MessageSendError (класс без методов)`
- `send_message()`
- `_wait_for()`
- `_click()`
- `_type_text()`
- `_box_still_has_text()`

### `HR/outreach_callbacks.py`

**Импорты:**
- `from core.db import get_site`
- `from core.loading import Loading, loading_frame`
- `from dataclasses import dataclass`
- `from HR.outreach_config import DAILY_MESSAGE_LIMIT, MAX_TEMPLATE_LENGTH, ROLLING_WINDOW_HOURS`
- `from core.notifications import info_keyboard, send_info`
- `from HR.outreach_db import STATUS_SENT`
- `from HR.outreach_models import render_message, validate_template`
- `from HR.outreach_service import STOP_BLOCKED, STOP_BY_USER`
- `from telebot import types`
- `import html`
- `import threading`

**Функции и классы:**
- `Draft (класс без методов)`
- `OutreachFlow.__init__()`
- `OutreachFlow.register()`
- `OutreachFlow._on_start()`
- `OutreachFlow._ask_template()`
- `OutreachFlow._on_template()`
- `OutreachFlow._scan()`
- `OutreachFlow._build_preview()`
- `OutreachFlow._confirm_keyboard()`
- `OutreachFlow._template_keyboard()`
- `OutreachFlow._on_confirm()`
- `OutreachFlow._send()`
- `OutreachFlow._send.show_progress()`
- `OutreachFlow._build_summary()`
- `OutreachFlow._stop_keyboard()`
- `OutreachFlow._on_cancel_template()`
- `OutreachFlow._on_cancel_draft()`
- `OutreachFlow._on_stop()`
- `OutreachFlow._try_lock()`
- `OutreachFlow._is_busy()`
- `OutreachFlow._set_step_markup()`
- `OutreachFlow._unlock()`
- `OutreachFlow._report_error()`
- `OutreachFlow._edit_quietly()`
- `register_outreach_callbacks()`

### `HR/outreach_config.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- Определений функций и классов нет.

### `HR/outreach_db.py`

**Импорты:**
- `from core.db import db, db_lock`
- `from HR.outreach_models import Contact, normalize_profile_url`
- `from tinydb import Query`
- `import time`

**Функции и классы:**
- `was_contacted()`
- `record_outreach()`
- `count_sent_since()`

### `HR/outreach_models.py`

**Импорты:**
- `from dataclasses import dataclass`
- `from HR.outreach_config import MAX_TEMPLATE_LENGTH`

**Функции и классы:**
- `Contact: first_name()`
- `Contact.first_name()`
- `normalize_profile_url()`
- `validate_template()`
- `render_message()`

### `HR/outreach_service.py`

**Импорты:**
- `from contextlib import contextmanager`
- `from core.driver_utils import init_driver`
- `from core.linkedin_parser import ensure_authenticated`
- `from core.page_guard import SessionBlockedError`
- `from dataclasses import dataclass`
- `from HR.connections_parser import collect_connections`
- `from HR.hr_filter import HrContactFilter`
- `from HR.message_sender import MessageSendError, send_message`
- `from HR.outreach_config import DAILY_MESSAGE_LIMIT, MAX_DELAY_BETWEEN_MESSAGES, MIN_DELAY_BETWEEN_MESSAGES, ROLLING_WINDOW_SECONDS`
- `from HR.outreach_db import STATUS_FAILED, STATUS_SENT, count_sent_since, record_outreach, was_contacted`
- `from HR.outreach_models import Contact, render_message`
- `from typing import Callable, Optional`
- `from vacancies.locators import load_locators`
- `import random`
- `import threading`
- `import time`

**Функции и классы:**
- `ScanResult (класс без методов)`
- `CampaignReport (класс без методов)`
- `OutreachService: __init__(), remaining_today(), find_candidates(), send_campaign(), _count(), _interrupted_during_pause(), _deliver(), _browser()`
- `OutreachService.__init__()`
- `OutreachService.remaining_today()`
- `OutreachService.find_candidates()`
- `OutreachService.send_campaign()`
- `OutreachService._count()`
- `OutreachService._interrupted_during_pause()`
- `OutreachService._deliver()`
- `OutreachService._browser()`

### `HR/test_hr_filter.py`

**Импорты:**
- `from HR.hr_filter import HrContactFilter, extract_surname_parts, load_filter_config`
- `from HR.outreach_models import Contact, render_message, validate_template, normalize_profile_url`
- `import pytest`

**Функции и классы:**
- `hr_filter()`
- `contact()`
- `test_surname_ignores_degree_after_comma()`
- `test_surname_splits_double_surname()`
- `test_single_word_name_has_no_surname()`
- `test_strong_suffix_is_georgian()`
- `test_foreign_surname_is_not_georgian()`
- `test_weak_suffix_without_georgia_context_is_rejected()`
- `test_weak_suffix_with_georgia_location_is_accepted()`
- `test_georgian_script_weak_suffix_is_accepted_without_location()`
- `test_bare_suffix_is_not_a_surname()`
- `test_hr_headline_is_detected()`
- `test_non_hr_headline_is_rejected()`
- `test_target_requires_both_surname_and_title()`
- `test_georgian_non_hr_is_not_target()`
- `test_foreign_hr_is_not_target()`
- `test_render_substitutes_first_name()`
- `test_render_keeps_unknown_braces()`
- `test_validate_rejects_empty()`
- `test_validate_rejects_emoji()`
- `test_validate_accepts_normal_text()`
- `test_normalize_url_drops_query_and_slash()`

### `vacancies/__init__.py`

**Импорты:**
- Нет импортов.

**Функции и классы:**
- Определений функций и классов нет.

### `vacancies/job_viewer.py`

**Импорты:**
- `from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup`
- `import threading`
- `import time`

**Функции и классы:**
- `JobViewer: __init__(), open(), close(), refresh(), register_callbacks(), register_callbacks.viewer_nav(), _format_job(), _build_jobs_keyboard(), _send_job_page(), _live_viewer_loop()`
- `JobViewer.__init__()`
- `JobViewer.open()`
- `JobViewer.close()`
- `JobViewer.refresh()`
- `JobViewer.register_callbacks()`
- `JobViewer.register_callbacks.viewer_nav()`
- `JobViewer._format_job()`
- `JobViewer._build_jobs_keyboard()`
- `JobViewer._send_job_page()`
- `JobViewer._live_viewer_loop()`

### `vacancies/live_jobs.py`

**Импорты:**
- `import threading`
- `import time`

**Функции и классы:**
- `LiveSessionManager: __init__(), start(), append(), get_jobs(), get_jobs_count(), get_session(), finish(), is_finished(), has_session(), clear()`
- `LiveSessionManager.__init__()`
- `LiveSessionManager.start()`
- `LiveSessionManager.append()`
- `LiveSessionManager.get_jobs()`
- `LiveSessionManager.get_jobs_count()`
- `LiveSessionManager.get_session()`
- `LiveSessionManager.finish()`
- `LiveSessionManager.is_finished()`
- `LiveSessionManager.has_session()`
- `LiveSessionManager.clear()`

### `vacancies/locators.py`

**Импорты:**
- `import json`
- `import os`
- `import re`

**Функции и классы:**
- `extract_job_id_from_componentkey()`
- `load_locators()`
- `save_locators()`
- `candidate_list()`
- `set_active()`

## Остальные файлы

- `.env` — Переменные окружения; значения не включены в документ.
- `.gitignore` — Правила исключения локальных данных, виртуального окружения и файлов IDE из Git.
- `.idea/.gitignore` — Настройка IDE.
- `.idea/encodings.xml` — Настройка IDE.
- `.idea/inspectionProfiles/profiles_settings.xml` — Настройка IDE.
- `.idea/linkedINautosearch.iml` — Настройка IDE.
- `.idea/misc.xml` — Настройка IDE.
- `.idea/modules.xml` — Настройка IDE.
- `.idea/vcs.xml` — Настройка IDE.
- `.idea/workspace.xml` — Настройка IDE.
- `clean_code.md` — Принципы стиля и поддержки кода.
- `database.json` — Локальная база TinyDB с пользовательскими и вакансионными данными; записи не включены.
- `hash_table.txt` — Локальный текстовый файл; назначение в коде не найдено.
- `HR/hr_keywords.json` — Файл конфигурации/ресурсов. Корневые ключи: surname_suffixes, georgia_location_hints, hr_title_keywords.
- `mind_map.md` — Эта карта проекта и каталог API.
- `requirements.txt` — Зафиксированные Python-зависимости проекта.
- `secret.key` — Ключ Fernet для шифрования; значение не включено.
- `vacancies/locators_config.json` — Файл конфигурации/ресурсов. Корневые ключи: job_card, card_container, title_link, title_text, company, location, posted_date, no_results_banner, message_button, message_box, message_send.
- `vacancies/position.json` — Файл конфигурации/ресурсов. Корневые ключи: regions, positions, time_ranges.
- `vacancies/qa_keywords.json` — Файл конфигурации/ресурсов. Корневые ключи: keywords.

## Как запускать

- Бот: `python bot.py` из корня проекта.
- HR-фильтр/шаблоны: тесты находятся в `HR/test_hr_filter.py`; для запуска нужен `pytest` (он не указан в `requirements.txt`).
- Отдельный `run_hr.py` в текущем дереве отсутствует.

## Границы документа

Каталог описывает Python-импорты и определения, которые присутствуют в исходниках. HTML-локаторы, значения конфигурации, секреты и содержимое пользовательской базы не раскрываются. Каталоги `.git/`, `.venv/` и `__pycache__/` являются служебными и в список файлов приложения не включены.

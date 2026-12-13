# ======================== locators.py ========================
"""
Общее хранилище CSS/XPath-локаторов для парсинга вакансий LinkedIn.

Идея:
- У каждого элемента карточки вакансии (заголовок, компания, локация, дата,
  сам контейнер карточки) есть "active" селектор — тот, который сейчас
  используется в бою — и список "candidates" — известные варианты,
  которые LinkedIn использовал раньше или может использовать в будущем.
- linkedin_parser.py читает эти локаторы при парсинге вакансий.
- locator_watchdog.py регулярно (или вручную) проверяет, что "active"
  ещё работает, и если нет — ищет рабочий вариант среди "candidates"
  и обновляет файл locators_config.json.

Формат locators_config.json:
{
    "job_card": {"active": "...", "candidates": ["...", "..."]},
    "card_container": {"active": "...", "by": "css", "candidates": [...]},
    ...
}

by = "css" или "xpath" (по умолчанию "css").
"""

import json
import os
import re

# ------------------------------------------------------------------
# Стратегия componentkey: у новой (2026) разметки авторизованной ленты
# вакансий у карточки нет <a href="...jobs/view/...">, вместо этого
# div-обёртка карточки несёт атрибут componentkey="job-card-component-ref-<id>".
# Ссылку на вакансию в этом случае не извлекаем, а строим сами по id.
# ------------------------------------------------------------------
JOB_CARD_COMPONENTKEY_PREFIX = "job-card-component-ref-"
JOB_VIEW_URL_TEMPLATE = "https://www.linkedin.com/jobs/view/{job_id}/"


def extract_job_id_from_componentkey(componentkey_value):
    """
    Извлекает числовой id вакансии из значения атрибута componentkey,
    например 'job-card-component-ref-4434466986' -> '4434466986'.
    Возвращает None, если значение не соответствует ожидаемому паттерну.
    """
    if not componentkey_value:
        return None
    if not componentkey_value.startswith(JOB_CARD_COMPONENTKEY_PREFIX):
        return None
    job_id = componentkey_value[len(JOB_CARD_COMPONENTKEY_PREFIX):].strip()
    return job_id if re.fullmatch(r"\d+", job_id) else None

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locators_config.json")

# ------------------------------------------------------------------
# Дефолтные локаторы — то, что сейчас реально работает в parse_job_cards.
# Если файла конфига ещё нет, он будет создан с этими значениями.
# ------------------------------------------------------------------
DEFAULT_LOCATORS = {
    "job_card": {
        "by": "css",

        # Реальная карточка LinkedIn 2026
        "active": "div.job-card-container",

        "candidates": [
            "div.job-card-container",
            "[class*='job-card-container']",

            # старые варианты
            "li.jobs-search-results__list-item",
            "li[data-occludable-job-id]",

            # гостевая версия LinkedIn
            "div.job-search-card",
        ],
    },

    "card_container": {
        "by": "css",
        "active": "div.job-card-container",

        "candidates": [
            "div.job-card-container",
            "[class*='job-card-container']",
            "div.base-card",
            "[class*='base-card']",
        ],
    },

    "title_link": {
        "by": "css",
        "active": "a.job-card-container__link",

        "candidates": [
            "a.job-card-container__link",
            "a.job-card-list__title--link",
            "a[href*='/jobs/view/']",

            # старый LinkedIn
            "a.job-card-list__title",
            "a.base-card__full-link",
        ],
    },

    "title_text": {
        "by": "css",
        "active": "a.job-card-container__link span",

        "candidates": [
            "a.job-card-container__link span",
            "a.job-card-list__title--link span",
            "a[href*='/jobs/view/'] span",
        ],
    },

    "company": {
        "by": "css",
        "active": "div.artdeco-entity-lockup__subtitle",

        "candidates": [
            "div.artdeco-entity-lockup__subtitle",
            "h4.base-search-card__subtitle",
            "span.job-card-container__primary-description",
        ],
    },

    "location": {
        "by": "css",
        "active": "ul.job-card-container__metadata-wrapper li span",

        "candidates": [
            "ul.job-card-container__metadata-wrapper li span",
            "span.job-search-card__location",
            "li.job-card-container__metadata-item",
        ],
    },

    "posted_date": {
        "by": "css",
        "active": "ul.job-card-list__footer-wrapper time",

        "candidates": [
            "ul.job-card-list__footer-wrapper time",
            "time.job-search-card__listdate",
            "time",
        ],
    },

    # ---- Рассылка HR (message_sender.py). Watchdog эти ключи не проверяет. ----
    "message_button": {
        "by": "xpath",
        "active": "//main//a[.//span[normalize-space()='Отправить сообщение']]",

        "candidates": [
            "//main//a[.//span[normalize-space()='Отправить сообщение']]",
            "//main//button[.//span[normalize-space()='Отправить сообщение']]",
            "//main//button[contains(@aria-label,'Message') or contains(@aria-label,'Сообщение')]",
            "//main//button[contains(@aria-label,'შეტყობინება')]",
            "//main//button[.//span[normalize-space()='Message']]",
            "//main//button[.//span[normalize-space()='Сообщение']]",
            "/html/body/div/div[1]/div[2]/div[2]/div/main/div/div/section/div/div/div[2]/div/div/section/div/div/div[2]/div[3]/div/div[1]/div/div[1]/a/span/span",
        ],
    },

    "message_dialog": {
        "by": "css",
        "active": ".msg-overlay-conversation-bubble__content-wrapper",
        "candidates": [
            ".msg-overlay-conversation-bubble__content-wrapper",
            ".msg-overlay-conversation-bubble",
        ],
    },

    "message_box": {
        "by": "css",
        "active": "div.msg-form__contenteditable[contenteditable='true']",

        "candidates": [
            "div.msg-form__contenteditable[contenteditable='true']",
            "div[role='textbox'][contenteditable='true']",
            "div[role='textbox'][contenteditable='true'][aria-label='Напишите сообщение…']",
            "[aria-label='Напишите сообщение…']",
            "[aria-label*='Напишите сообщение']",
            "[id^='msg-form-'] [role='textbox']",
            "[id^='msg-form-'] textarea",
            "[role='textbox']",
            "textarea[placeholder*='сообщение']",
            "div[contenteditable='true']",
        ],
    },

    "message_send": {
        "by": "css",
        "active": "button.msg-form__send-button",

        "candidates": [
            "button.msg-form__send-button",
            "button.msg-form__send-btn",
            "form.msg-form button[type='submit']",
        ],
    },
}


def load_locators() -> dict:
    """
    Загружает locators_config.json. Если файла нет или он повреждён —
    создаёт его из DEFAULT_LOCATORS.
    """
    if not os.path.exists(CONFIG_FILE):
        print(f"[LOCATORS] Файл {CONFIG_FILE} не найден — создаю с дефолтными значениями.")
        save_locators(DEFAULT_LOCATORS)
        return json.loads(json.dumps(DEFAULT_LOCATORS))

    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data:
            raise ValueError("empty or invalid locators config")
        # добиваем недостающие ключи дефолтами, если появился новый тип локатора
        changed = False
        for key, val in DEFAULT_LOCATORS.items():
            if key not in data:
                data[key] = val
                changed = True
        if changed:
            save_locators(data)
        return data
    except Exception as e:
        print(f"[LOCATORS] Ошибка чтения {CONFIG_FILE}: {e}. Пересоздаю из дефолтов.")
        save_locators(DEFAULT_LOCATORS)
        return json.loads(json.dumps(DEFAULT_LOCATORS))


def save_locators(data: dict) -> None:
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[LOCATORS] Не удалось сохранить {CONFIG_FILE}: {e}")


def candidate_list(locators: dict, key: str) -> list:
    """Возвращает список селекторов для проверки: сначала active, потом остальные кандидаты."""
    entry = locators.get(key, {})
    active = entry.get("active")
    candidates = entry.get("candidates", [])
    ordered = []
    if active:
        ordered.append(active)
    for c in candidates:
        if c not in ordered:
            ordered.append(c)
    return ordered


def set_active(locators: dict, key: str, selector: str) -> None:
    """Помечает selector как активный для ключа key (и добавляет в candidates, если его там нет)."""
    entry = locators.setdefault(key, {"by": "css", "active": selector, "candidates": []})
    entry["active"] = selector
    if selector not in entry.get("candidates", []):
        entry.setdefault("candidates", []).append(selector)

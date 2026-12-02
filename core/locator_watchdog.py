# ======================== locator_watchdog.py ========================
import os
import sys
import time
from datetime import datetime

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException

from vacancies.locators import load_locators, save_locators, candidate_list, set_active
from core.driver_utils import init_driver
from core.linkedin_parser import apply_cookies, generate_search_urls
from core.db import users_table, get_site


def get_test_search_url():
    urls = generate_search_urls()
    if urls:
        return urls[0]["url"]
    return "https://www.linkedin.com/jobs/search/?keywords=QA"

# ------------------------------------------------------------------
# Поиск подходящего аккаунта для проверки
# ------------------------------------------------------------------

def find_linked_linkedin_user():
    try:
        for user in users_table.all():
            for site in user.get("sites", []):
                if site.get("site") == "linkedin" and site.get("is_linked"):
                    return user["tg_id"]
    except Exception as e:
        print(f"[WATCHDOG] Ошибка чтения базы пользователей: {e}")
    return None


# ------------------------------------------------------------------
# Layer 1: проверка уже известных селекторов (active + fallback-кандидаты)
# ------------------------------------------------------------------

def try_selectors(scope, locators, key):
    """
    Пробует по очереди все известные селекторы.

    Для job_card недостаточно просто найти элементы — убеждаемся,
    что это действительно карточки вакансий.
    """
    for sel in candidate_list(locators, key):
        try:
            found = scope.find_elements(By.CSS_SELECTOR, sel)

            if not found:
                continue

            if key != "job_card":
                return sel, found

            valid = []

            for el in found:
                try:
                    # Новая разметка LinkedIn
                    componentkey = el.get_attribute("componentkey") or ""
                    if componentkey.startswith("job-card-component-ref-"):
                        valid.append(el)
                        continue

                    # Старая разметка LinkedIn
                    if el.find_elements(By.CSS_SELECTOR, "a[href*='/jobs/view/']"):
                        valid.append(el)
                        continue

                    # Старый вариант через data-атрибут
                    if el.get_attribute("data-occludable-job-id"):
                        valid.append(el)
                        continue

                except Exception:
                    pass

            if valid:
                print(
                    f"[WATCHDOG] '{sel}' -> найдено {len(valid)} "
                    f"валидных карточек из {len(found)} элементов"
                )
                return sel, valid

        except Exception as e:
            print(f"[WATCHDOG] Ошибка проверки селектора '{sel}' для '{key}': {e}")

    return None, []


def verify_known_selectors(driver, locators):
    results = {}

    print("\n================ WATCHDOG DEBUG ================")

    print("URL:", driver.current_url)
    print("TITLE:", driver.title)

    html = driver.page_source

    print("HTML size:", len(html))

    markers = [
        "/jobs/view/",
        "job-card-container",
        "job-card-list",
        "jobs-search-results",
        "componentkey",
        "artdeco-entity-lockup",
    ]

    for m in markers:
        print(f"{m}: {html.count(m)}")

    print("===============================================\n")

    sel, cards = try_selectors(driver, locators, "job_card")
    results["job_card"] = bool(cards)

    if not cards:
        print("[WATCHDOG] job_card не найден")
        for key in (
            "card_container",
            "title_link",
            "title_text",
            "company",
            "location",
            "posted_date",
        ):
            results[key] = False
        return results

    if sel != locators["job_card"]["active"]:
        set_active(locators, "job_card", sel)

    first_card = cards[0]

    for key in (
        "card_container",
        "title_link",
        "title_text",
        "company",
        "location",
        "posted_date",
    ):
        sel, found = try_selectors(first_card, locators, key)
        results[key] = bool(found)

        if found and sel != locators[key]["active"]:
            set_active(locators, key, sel)

    return results

# ------------------------------------------------------------------
# Layer 2: автообнаружение по HTML-разметке (без участия человека)
# ------------------------------------------------------------------

# Порядок приоритета признаков при построении нового селектора.
# CSS-классы у LinkedIn генерируются динамически и рестайлятся чаще всего
# (t-14 t-normal, artdeco-..., хэш-классы вида xYz12A) — поэтому они в самом
# конце, как последний fallback, а не основной способ.
STABLE_ATTR_FALLBACK_ORDER = ["aria-label", "role", "id"]


def get_element_attrs(driver, element):
    """Возвращает словарь {имя_атрибута: значение} для элемента через JS (надёжнее, чем перебор по именам)."""
    try:
        return driver.execute_script(
            "var o = {}; var el = arguments[0];"
            "for (var i = 0; i < el.attributes.length; i++) {"
            "  o[el.attributes[i].name] = el.attributes[i].value;"
            "}"
            "return o;",
            element,
        ) or {}
    except Exception as e:
        print(f"[WATCHDOG][AUTO] Не удалось прочитать атрибуты элемента через JS: {e}")
        return {}


def build_stable_selector(driver, tag_name, samples):
    """
    Строит наиболее стабильный CSS-селектор для набора образцов одного
    логического типа элемента (например, title_link с нескольких карточек).

    Приоритет:
      1. Любой data-* атрибут, присутствующий у ВСЕХ образцов.
      2. aria-label / role / id, присутствующие у ВСЕХ образцов.
      3. CSS-класс — только если ничего стабильнее не нашлось (fallback).

    Если у образцов значение атрибута одинаковое — используем точное совпадение
    (attr='value'), это надёжнее всего. Если значение у каждого своё (например,
    в data-атрибуте зашит уникальный id вакансии или сам текст) — используем
    просто факт наличия атрибута (attr), без привязки к значению.
    """
    if not samples:
        return None

    attr_sets = [get_element_attrs(driver, el) for el in samples]
    attr_sets = [a for a in attr_sets if a]
    if not attr_sets:
        print(f"[WATCHDOG][AUTO] '{tag_name}': не удалось прочитать атрибуты ни у одного образца.")
        return None

    common_names = set(attr_sets[0].keys())
    for a in attr_sets[1:]:
        common_names &= set(a.keys())

    data_attrs = sorted(n for n in common_names if n.startswith("data-"))
    priority_order = data_attrs + [a for a in STABLE_ATTR_FALLBACK_ORDER if a in common_names]

    for attr in priority_order:
        values = {a[attr] for a in attr_sets}
        if len(values) == 1:
            value = next(iter(values))
            if "'" in value:
                # апостроф в значении сломает CSS-селектор attr='value' —
                # откатываемся на селектор по факту наличия атрибута
                selector = f"{tag_name}[{attr}]"
                print(f"[WATCHDOG][AUTO] '{tag_name}': значение атрибута '{attr}' содержит апостроф, "
                      f"использую селектор без привязки к значению: '{selector}'")
            else:
                selector = f"{tag_name}[{attr}='{value}']"
        else:
            # значение отличается у каждого образца (например, текст вакансии
            # или уникальный id) — используем сам факт наличия атрибута
            selector = f"{tag_name}[{attr}]"
        print(f"[WATCHDOG][AUTO] '{tag_name}': найден стабильный признак '{attr}' -> селектор '{selector}'")
        return selector

    # ничего стабильнее классов не нашлось — берём класс как последний fallback,
    # и только если он одинаковый у всех образцов
    cls_values = [a.get("class", "").strip() for a in attr_sets]
    if all(cls_values) and len(set(cls_values)) == 1:
        selector = f"{tag_name}." + ".".join(cls_values[0].split())
        print(f"[WATCHDOG][AUTO] '{tag_name}': стабильных атрибутов не найдено, "
              f"использую CSS-класс как fallback (менее надёжно): '{selector}'")
        return selector

    print(f"[WATCHDOG][AUTO] '{tag_name}': не удалось построить селектор — "
          f"ни атрибуты, ни классы не совпадают у образцов ({len(attr_sets)} шт).")
    return None


def auto_discover_selectors(driver, broken_keys, sample_size=3):
    """
    Пытается самостоятельно найти новые селекторы для тех ключей,
    которые не удалось подтвердить через известные кандидаты.
    Возвращает dict {key: new_selector} только для того, что удалось найти.

    Берёт несколько карточек (sample_size) — так можно отличить признак,
    который стабилен у всех вакансий (годится для селектора), от того,
    что просто случайно совпал на одной карточке.
    """
    discovered = {}

    try:
        anchors = driver.find_elements(By.XPATH, "//a[contains(@href, '/jobs/view/')]")
    except Exception as e:
        print(f"[WATCHDOG][AUTO] Ошибка поиска ссылок на вакансии: {e}")
        anchors = []

    if anchors:
        discovered.update(_auto_discover_href_mode(driver, broken_keys, anchors, sample_size))
    else:
        print("[WATCHDOG][AUTO] На странице нет ссылок вида '/jobs/view/' — похоже, это новая "
              "разметка (2026), где карточка кликается через JS, а не через <a href>. "
              "Переключаюсь на componentkey-режим (job-card-component-ref-<id>).")
        discovered.update(_auto_discover_componentkey_mode(driver, broken_keys, sample_size))

        # Резерв уровня 3: ни href, ни componentkey не нашли карточек — пробуем
        # regex/scoring-эвристику по ключевым словам в классах. Работает только
        # если в классах остались смысловые слова (для полностью хэшированных
        # классов — как в текущей разметке LinkedIn 2026 — бесполезна, это ожидаемо).
        if "job_card" in broken_keys and "job_card" not in discovered:
            print("[WATCHDOG][AUTO] componentkey тоже не сработал — пробую резервную эвристику "
                  "по ключевым словам в CSS-классах (scoring)...")
            discovered.update(_auto_discover_scoring_mode(driver, broken_keys, sample_size))

            if "job_card" not in discovered:
                print("[WATCHDOG][AUTO] Ни href, ни componentkey, ни scoring не нашли карточек "
                      "вакансий. Либо LinkedIn показал капчу/пустую выдачу, либо сессия невалидна, "
                      "либо структура изменилась радикальнее, чем покрывают все три стратегии. "
                      "Нужна ручная проверка страницы.")

    # posted_date одинаков в обоих режимах — семантический тег <time>, атрибуты не нужны
    if "posted_date" in broken_keys and "posted_date" not in discovered:
        discovered["posted_date"] = "time"
        print("[WATCHDOG][AUTO] 'posted_date' обнаружен: 'time' (семантический тег, не зависит от разметки)")

    return discovered


def _auto_discover_href_mode(driver, broken_keys, anchors, sample_size):
    """Автообнаружение для разметки, где карточка — это <a href='...jobs/view/...'>
    (старая авторизованная SPA-версия и гостевая/SEO-версия страницы)."""
    discovered = {}
    sample_anchors = anchors[:sample_size]

    # ---- title_link: приоритет стабильным атрибутам, href-паттерн — крайний fallback
    if "title_link" in broken_keys:
        selector = build_stable_selector(driver, "a", sample_anchors)
        if not selector:
            selector = "a[href*='/jobs/view/']"
            print(f"[WATCHDOG][AUTO] 'title_link': использую структуру href как fallback: '{selector}'")
        discovered["title_link"] = selector

    # ---- job_card / card_container: ближайшие предки каждой ссылки-образца
    li_samples = []
    container_samples = []
    for anchor in sample_anchors:
        try:
            li_samples.append(anchor.find_element(By.XPATH, "./ancestor::li[1]"))
        except Exception:
            pass
        try:
            container_samples.append(anchor.find_element(By.XPATH, "./ancestor::div[1]"))
        except Exception:
            pass

    if "job_card" in broken_keys and li_samples:
        selector = build_stable_selector(driver, "li", li_samples)
        if selector:
            discovered["job_card"] = selector

    if "card_container" in broken_keys and container_samples:
        selector = build_stable_selector(driver, "div", container_samples)
        if selector:
            discovered["card_container"] = selector

    # ---- company / location: позиционная эвристика (первый/второй текстовый блок
    # после заголовка) + стабильные атрибуты вместо класса
    if li_samples and ("company" in broken_keys or "location" in broken_keys):
        company_samples = []
        location_samples = []

        for anchor, li in zip(sample_anchors, li_samples):
            try:
                title_text = anchor.text.strip()
            except Exception:
                title_text = ""

            try:
                text_nodes = li.find_elements(By.XPATH, ".//span | .//div")
            except Exception as e:
                print(f"[WATCHDOG][AUTO] Ошибка поиска текстовых блоков внутри карточки: {e}")
                continue

            remaining = []
            for el in text_nodes:
                try:
                    txt = el.text.strip()
                except Exception:
                    continue
                if not txt or txt == title_text or el.tag_name == "time":
                    continue
                remaining.append(el)

            if len(remaining) >= 1:
                company_samples.append(remaining[0])
            if len(remaining) >= 2:
                location_samples.append(remaining[1])

        if "company" in broken_keys and company_samples:
            tags = {el.tag_name for el in company_samples}
            if len(tags) == 1:
                selector = build_stable_selector(driver, tags.pop(), company_samples)
                if selector:
                    discovered["company"] = selector
            else:
                print(f"[WATCHDOG][AUTO] 'company': у образцов разные теги ({tags}) — пропускаю.")

        if "location" in broken_keys and location_samples:
            tags = {el.tag_name for el in location_samples}
            if len(tags) == 1:
                selector = build_stable_selector(driver, tags.pop(), location_samples)
                if selector:
                    discovered["location"] = selector
            else:
                print(f"[WATCHDOG][AUTO] 'location': у образцов разные теги ({tags}) — пропускаю.")

    return discovered


def _auto_discover_componentkey_mode(driver, broken_keys, sample_size):
    """
    Автообнаружение для новой разметки (2026), где у карточки нет <a href>,
    а есть componentkey="job-card-component-ref-<id>" на div[role='button'].
    Заголовок/компания/локация — обычные <p> без опознаваемых атрибутов,
    различить их можно только по порядку внутри карточки.
    """
    discovered = {}

    try:
        cards = driver.find_elements(
            By.CSS_SELECTOR, "[componentkey^='job-card-component-ref-']"
        )
    except Exception as e:
        print(f"[WATCHDOG][AUTO] Ошибка поиска карточек по componentkey: {e}")
        return discovered

    if not cards:
        print("[WATCHDOG][AUTO] Не нашёл карточек по componentkey.")
        return discovered

    # job_card в этом режиме — константный CSS-селектор по атрибуту, он уже
    # является первым кандидатом в locators_config.json, поэтому если он попал
    # в broken_keys — значит LinkedIn переименовал сам атрибут componentkey.
    # Отследить переименование самого атрибута автоматически нельзя (не по чему
    # опознать "это была карточка вакансии"), поэтому только подтверждаем текущий вариант.
    if "job_card" in broken_keys:
        discovered["job_card"] = "[componentkey^='job-card-component-ref-']"

    discovered.update(
        _discover_positional_text_fields(driver, cards, broken_keys, sample_size, tag_filter="p")
    )

    return discovered


# ------------------------------------------------------------------
# Общая позиционная эвристика для title_text/company/location:
# берёт первые непустые текстовые узлы внутри карточки по порядку
# (заголовок -> компания -> локация). Используется и в componentkey-режиме,
# и в scoring-режиме — вынесено в один хелпер, чтобы не дублировать логику.
# ------------------------------------------------------------------

def _discover_positional_text_fields(driver, cards, broken_keys, sample_size, tag_filter=None):
    discovered = {}
    sample_cards = cards[:sample_size]

    title_samples, company_samples, location_samples = [], [], []

    xpath = f".//{tag_filter}" if tag_filter else ".//p | .//span | .//div"

    for card in sample_cards:
        try:
            text_nodes = card.find_elements(By.XPATH, xpath)
        except Exception as e:
            print(f"[WATCHDOG][AUTO] Ошибка поиска текстовых узлов внутри карточки: {e}")
            continue

        remaining = []
        seen_texts = set()
        for el in text_nodes:
            try:
                txt = el.text.strip()
            except Exception:
                continue
            if not txt or el.tag_name == "time" or txt in seen_texts:
                continue
            seen_texts.add(txt)
            remaining.append(el)

        if len(remaining) >= 1:
            title_samples.append(remaining[0])
        if len(remaining) >= 2:
            company_samples.append(remaining[1])
        if len(remaining) >= 3:
            location_samples.append(remaining[2])

    if "title_text" in broken_keys and title_samples:
        tags = {el.tag_name for el in title_samples}
        if len(tags) == 1:
            selector = build_stable_selector(driver, tags.pop(), title_samples)
            if selector:
                discovered["title_text"] = selector
        if "title_text" not in discovered:
            print("[WATCHDOG][AUTO] 'title_text': стабильный селектор не найден, "
                  "но парсер всё равно возьмёт первый подходящий текстовый узел "
                  "внутри карточки напрямую (fallback в коде).")

    if "company" in broken_keys and company_samples:
        tags = {el.tag_name for el in company_samples}
        if len(tags) == 1:
            selector = build_stable_selector(driver, tags.pop(), company_samples)
            if selector:
                discovered["company"] = selector
        else:
            print(f"[WATCHDOG][AUTO] 'company': у образцов разные теги ({tags}) — пропускаю.")

    if "location" in broken_keys and location_samples:
        tags = {el.tag_name for el in location_samples}
        if len(tags) == 1:
            selector = build_stable_selector(driver, tags.pop(), location_samples)
            if selector:
                discovered["location"] = selector
        else:
            print(f"[WATCHDOG][AUTO] 'location': у образцов разные теги ({tags}) — пропускаю.")

    return discovered


# ------------------------------------------------------------------
# Layer 3 (резерв): regex/scoring-эвристика по ключевым словам в CSS-классах.
#
# Идея: если ни href, ни componentkey не нашли карточек — возможно, у LinkedIn
# осталась семантическая (не хэшированная) вёрстка, но с переименованными
# классами (например, "job-card-container" -> "job-card-container-v2").
# Точное совпадение класса не сработает, но подстрока "job"/"card"/"search"
# в классе, скорее всего, останется.
#
# Важно: это работает ТОЛЬКО если в классах есть смысловые слова. Для полностью
# хэшированных классов (как в текущей авторизованной разметке LinkedIn 2026,
# где componentkey уже покрывает этот случай) — бесполезно, и это ожидаемо,
# а не баг: тут просто нет данных для скоринга.
#
# Чтобы не хватать случайный элемент с "удачным" классом (например, заголовок
# страницы или меню, где тоже может встретиться слово "search"), берём не
# лучший ОДИНОЧНЫЙ элемент, а группируем по (тег, точный класс) и требуем,
# чтобы группа повторялась на странице разумное число раз (типичная лента
# вакансий — 5-30 карточек). Единичные wrapper-элементы с высоким скорингом,
# но без повторов, отсекаются.
# ------------------------------------------------------------------

JOB_CARD_KEYWORDS = ("job", "card", "vacan", "posting", "search", "result", "listing")


def _score_classes(classes_str):
    if not classes_str:
        return 0
    low = classes_str.lower()
    return sum(1 for kw in JOB_CARD_KEYWORDS if kw in low)


def guess_job_card_selector_by_scoring(driver, min_score=2, min_count=3, max_count=100, scan_limit=3000):
    """
    Сканирует элементы страницы, считает очки по вхождению ключевых слов
    в class, группирует по (тег, точный класс) и ищет группу, которая одновременно:
      - набрала >= min_score очков,
      - повторяется на странице от min_count до max_count раз (похоже на список карточек).
    Возвращает CSS-селектор лучшего кандидата или None.
    """
    try:
        elements = driver.find_elements(By.CSS_SELECTOR, "[class]")
    except Exception as e:
        print(f"[WATCHDOG][AUTO][SCORING] Ошибка сбора элементов страницы: {e}")
        return None

    groups = {}  # (tag, classes) -> [elements]
    for el in elements[:scan_limit]:
        try:
            classes = (el.get_attribute("class") or "").strip()
            tag = el.tag_name
        except Exception:
            continue
        if not classes:
            continue
        score = _score_classes(classes)
        if score < min_score:
            continue
        key = (tag, classes)
        groups.setdefault(key, []).append(el)

    candidates = []
    for (tag, classes), els in groups.items():
        count = len(els)
        if min_count <= count <= max_count:
            score = _score_classes(classes)
            candidates.append((score, count, tag, classes))

    if not candidates:
        print(f"[WATCHDOG][AUTO][SCORING] Не нашлось группы элементов с очками >= {min_score} "
              f"и количеством повторов в диапазоне [{min_count}, {max_count}]. Либо классы "
              f"полностью хэшированные (без смысловых слов), либо структура страницы "
              f"изменилась сильнее, чем предполагает эта эвристика.")
        return None

    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    score, count, tag, classes = candidates[0]
    selector = f"{tag}." + ".".join(classes.split())
    print(f"[WATCHDOG][AUTO][SCORING] Лучший кандидат на роль 'job_card': '{selector}' "
          f"(очков={score} из {len(JOB_CARD_KEYWORDS)}, повторов на странице={count})")

    if len(candidates) > 1:
        runner_up = candidates[1]
        print(f"[WATCHDOG][AUTO][SCORING] Второй по рейтингу вариант (на случай, если первый "
              f"окажется неверным): '{runner_up[2]}.{'.'.join(runner_up[3].split())}' "
              f"(очков={runner_up[0]}, повторов={runner_up[1]})")

    return selector


def _auto_discover_scoring_mode(driver, broken_keys, sample_size):
    """
    Резервный Layer 3: если и href-режим, и componentkey-режим не нашли карточек,
    пробуем найти job_card через scoring по ключевым словам в классах, а затем
    company/location/title_text — той же позиционной эвристикой, что и в
    componentkey-режиме (тег не фиксируем, т.к. в семантической вёрстке это
    может быть и span, и div).
    """
    discovered = {}

    selector = guess_job_card_selector_by_scoring(driver)
    if not selector:
        return discovered

    try:
        cards = driver.find_elements(By.CSS_SELECTOR, selector)

        print("job-card-container:", len(driver.find_elements(
            By.CSS_SELECTOR,
            "div.job-card-container"
        )))

        print("list items:", len(driver.find_elements(
            By.CSS_SELECTOR,
            "li.jobs-search-results__list-item"
        )))

        print("active cards:", len(driver.find_elements(
            By.CSS_SELECTOR,
            ".jobs-search-results-list__list-item--active"
        )))
    except Exception as e:
        print(f"[WATCHDOG][AUTO][SCORING] Найденный селектор '{selector}' не удалось "
              f"применить повторно: {e}")
        return discovered

    if not cards:
        return discovered

    discovered["job_card"] = selector
    discovered.update(
        _discover_positional_text_fields(driver, cards, broken_keys, sample_size, tag_filter=None)
    )

    return discovered


# ------------------------------------------------------------------
# Главная функция
# ------------------------------------------------------------------

# Ключ, без которого парсинг гарантированно вернёт 0 вакансий.
# title_link больше не входит сюда: если ссылку не удалось получить через
# <a href>, парсер сам переключается на componentkey-стратегию (см.
# linkedin_parser.py). Единственное, без чего парсинг точно бессмысленен —
# это отсутствие самих карточек вакансий на странице.
CRITICAL_KEYS = {"job_card"}

# Не запускаем проверку чаще, чем раз в TTL секунд — локаторы физически
# не могут поменяться за пару минут, а лишний Selenium-браузер перед
# каждым запуском парсинга (в том числе авто-поиском) — потраченное
# время и ресурсы впустую.
LOCATOR_CHECK_TTL = 30 * 60

_last_check_ts = 0.0
_last_check_ok = True


BLOCK_PAGE_MARKERS = (
    "unusual activity", "let's do a quick security check", "verify you're a human",
    "подозрительная активность", "убедиться, что вы не робот", "captcha",
    "just a moment", "checking your browser", "access denied", "temporarily restricted",
    "мы зафиксировали необычную активность",
)

DIAGNOSTICS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchdog_diagnostics")


def diagnose_page_state(driver):
    """
    Собирает факты о текущей странице (url, title, фрагмент текста, скриншот),
    чтобы не гадать вслепую, реально ли LinkedIn заблокировал/показал капчу,
    или страница просто пустая/не успела загрузиться. Скриншот сохраняется
    на диск, путь печатается в лог — можно открыть и посмотреть глазами.
    Возвращает True, если по тексту страницы похоже на блокировку/капчу.
    """
    try:
        url = driver.current_url
    except Exception:
        url = "<не удалось получить>"

    try:
        title = driver.title
    except Exception:
        title = "<не удалось получить>"

    try:
        body_text = driver.execute_script(
            "return document.body ? document.body.innerText.substring(0, 400) : '';"
        ) or ""
    except Exception:
        body_text = ""

    try:
        dom_stats = driver.execute_script(
            "return {"
            "  htmlLen: document.body ? document.body.innerHTML.length : 0,"
            "  elementCount: document.querySelectorAll('*').length,"
            "  hasRoot: !!document.querySelector('#main, .application-outlet, #app__container')"
            "};"
        ) or {}
    except Exception:
        dom_stats = {}

    print(f"[WATCHDOG][DIAG] URL: {url}")
    print(f"[WATCHDOG][DIAG] Title: {title}")
    print(f"[WATCHDOG][DIAG] Фрагмент текста страницы (первые 400 символов): "
          f"{body_text[:400]!r}")
    print(f"[WATCHDOG][DIAG] DOM: innerHTML.length={dom_stats.get('htmlLen', '?')}, "
          f"элементов={dom_stats.get('elementCount', '?')}, "
          f"найден корневой контейнер приложения={dom_stats.get('hasRoot', '?')}")

    if dom_stats.get("elementCount", 0) and dom_stats["elementCount"] < 20:
        print("[WATCHDOG][DIAG] ⚠ В DOM почти нет элементов — JS-приложение LinkedIn, похоже, "
              "вообще не смонтировалось (осталась голая HTML-заготовка). Это не капча и не "
              "пустая выдача, а полный отказ рендеринга — часто признак детекта автоматизации "
              "на уровне JS-бандла.")

    try:
        browser_logs = driver.get_log("browser")
    except Exception as e:
        browser_logs = None
        print(f"[WATCHDOG][DIAG] Не удалось получить логи консоли браузера: {e}")

    if browser_logs:
        errors = [entry for entry in browser_logs if entry.get("level") == "SEVERE"]
        print(f"[WATCHDOG][DIAG] Логи консоли браузера: всего {len(browser_logs)} записей, "
              f"из них SEVERE (ошибки) — {len(errors)}.")
        for entry in errors[:10]:
            print(f"[WATCHDOG][DIAG][JS-ERROR] {entry.get('message', '')[:300]}")
        if not errors:
            print("[WATCHDOG][DIAG] Ошибок уровня SEVERE в консоли не найдено — значит, "
                  "приложение либо просто не успело смонтироваться за отведённое время, "
                  "либо ошибка происходит до инициализации логирования.")
    elif browser_logs is not None:
        print("[WATCHDOG][DIAG] Логи консоли браузера пусты.")

    is_blocked = any(marker in body_text.lower() for marker in BLOCK_PAGE_MARKERS)
    if is_blocked:
        print("[WATCHDOG][DIAG] ❌ В тексте страницы найдены признаки капчи/блокировки — "
              "это не проблема локаторов, LinkedIn реально ограничил доступ этой сессии.")
    elif len(body_text.strip()) < 40:
        print("[WATCHDOG][DIAG] ⚠ Текст страницы почти пустой — либо страница не успела "
              "прогрузиться (JS не выполнился), либо контент заблокирован до рендеринга.")

    try:
        os.makedirs(DIAGNOSTICS_DIR, exist_ok=True)
        filename = f"blocked_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        filepath = os.path.join(DIAGNOSTICS_DIR, filename)
        driver.save_screenshot(filepath)
        print(f"[WATCHDOG][DIAG] Скриншот сохранён: {filepath} — откройте и посмотрите, "
              f"что реально показывает LinkedIn в этот момент.")
    except Exception as e:
        print(f"[WATCHDOG][DIAG] Не удалось сохранить скриншот: {e}")

    return is_blocked


def is_session_invalid(driver):
    """
    Проверяет, не перекинул ли LinkedIn на логин/чекпоинт вместо результатов поиска —
    в этом случае искать карточки вакансий бессмысленно в принципе, нужна реавторизация,
    а не починка локаторов.
    """
    try:
        url = (driver.current_url or "").lower()
    except Exception:
        url = ""

    if any(marker in url for marker in ("/login", "/checkpoint/", "authwall", "/uas/")):
        return True

    try:
        login_fields = driver.find_elements(By.CSS_SELECTOR, "input[name='session_key'], input#username")
        if login_fields:
            return True
    except Exception:
        pass

    return False


def wait_for_job_signal(driver, locators, timeout=12):
    """
    Явно ждёт появления ЛЮБОГО признака карточек вакансий (по всем известным
    кандидатам job_card + обеим стратегиям — componentkey и href), вместо
    слепого time.sleep(). Возвращает True, если что-то появилось за timeout секунд.
    """
    selectors = list(candidate_list(locators, "job_card"))
    for extra in ("[componentkey^='job-card-component-ref-']", "a[href*='/jobs/view/']"):
        if extra not in selectors:
            selectors.append(extra)

    combined = ", ".join(selectors)

    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, combined))
        )
        return True
    except TimeoutException:
        return False
    except Exception as e:
        # Программная ошибка (например, невалидный селектор) — это НЕ то же самое,
        # что "страница не успела загрузиться", и должна быть видна в логах,
        # а не молча маскироваться под таймаут.
        print(f"[WATCHDOG] Неожиданная ошибка при ожидании карточек (это баг, не таймаут): {e}")
        return False


def _check_and_fix_impl(cookies):
    """
    Собственно логика проверки/самовосстановления локаторов.
    Возвращает True, если критичные для парсинга локаторы (job_card, title_link)
    подтверждены рабочими (сразу или после автообнаружения), False — если нет
    (в этом случае запуск парсера бессмысленен, он вернёт пустой список вакансий).
    """
    locators = load_locators()
    driver = None

    try:
        driver = init_driver()
        apply_cookies(driver, cookies)

        test_url = get_test_search_url()
        print(f"[WATCHDOG] Открываю тестовую страницу поиска: {test_url}")
        driver.get(test_url)

        print("[WATCHDOG] Жду полной отрисовки страницы...")

        WebDriverWait(driver, 60).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )

        WebDriverWait(driver, 60).until(
            lambda d: d.execute_script("""
                return document.querySelectorAll(
                    "li.jobs-search-results__list-item,\
                     [componentkey],\
                     div.job-card-container,\
                     a[href*='/jobs/view/']"
                ).length > 0
                ||
                document.body.innerText.includes("No matching jobs")
                ||
                document.body.innerText.includes("Нет подходящих вакансий")
                ||
                document.body.innerText.includes("Recommended")
                ||
                document.body.innerText.includes("Рекомендуемые");
            """)
        )

        html = driver.execute_script("""
        return document.documentElement.outerHTML;
        """)

        print(driver.execute_script("""
        return {
            url: location.href,
            ready: document.readyState,
            cards1: document.querySelectorAll("li.jobs-search-results__list-item").length,
            cards2: document.querySelectorAll("[componentkey]").length,
            cards3: document.querySelectorAll("div.job-card-container").length,
            jobs: document.querySelectorAll("a[href*='/jobs/view/']").length
        }
        """))

        if is_session_invalid(driver):
            print("[WATCHDOG] ❌ Сессия невалидна — LinkedIn перенаправил на логин/чекпоинт "
                  "вместо результатов поиска. Это не проблема локаторов, а истёкшие/невалидные "
                  "cookies. Нужна повторная авторизация пользователя, а не автообновление селекторов.")
            return False

        got_signal = wait_for_job_signal(driver, locators, timeout=12)
        if not got_signal:
            # Даём странице последний шанс дорендериться и ещё раз проверяем на logout,
            # раз явного сигнала карточек так и не появилось.
            if is_session_invalid(driver):
                print("[WATCHDOG] ❌ Сессия невалидна (обнаружено после ожидания) — "
                      "нужна повторная авторизация, а не починка локаторов.")
                return False

            print("[WATCHDOG] ⚠ Ни один признак карточек вакансий не появился за 12 секунд "
                  "ожидания. Собираю диагностику страницы...")
            is_blocked = diagnose_page_state(driver)
            if is_blocked:
                print("[WATCHDOG] ❌ Останавливаюсь: это блокировка/капча, а не проблема "
                      "локаторов — автообнаружение не поможет, только даст ложные результаты.")
                return False
            print("[WATCHDOG] Явных признаков блокировки в тексте страницы не нашлось — "
                  "продолжаю проверку локаторов как есть (возможно, просто пустая выдача "
                  "по региону/ключевым словам).")

        results = verify_known_selectors(driver, locators)
        broken_keys = [k for k, ok in results.items() if not ok]

        if not broken_keys:
            print("[WATCHDOG] Все локаторы рабочие, обновление не потребовалось.")
            save_locators(locators)
            return True

        print(f"[WATCHDOG] Не подтвердились локаторы: {broken_keys}. Запускаю автообнаружение по HTML...")
        discovered = auto_discover_selectors(driver, broken_keys)

        if discovered:
            for key, selector in discovered.items():
                set_active(locators, key, selector)
            save_locators(locators)
            print("[WATCHDOG] Обновление locators_config.json завершено.")
        else:
            print("[WATCHDOG] Автообнаружение не дало результатов — LinkedIn мог изменить "
                  "разметку сильнее, чем ожидалось, либо сессия невалидна (капча/логаут).")
            save_locators(locators)

        still_broken = [k for k in broken_keys if k not in discovered]
        if still_broken:
            print(f"[WATCHDOG] Не удалось найти автоматически: {still_broken}.")

        critical_still_broken = CRITICAL_KEYS.intersection(still_broken)
        if critical_still_broken:
            print(f"[WATCHDOG] КРИТИЧНО: не восстановлены {sorted(critical_still_broken)} — "
                  f"парсинг вернёт пустой результат, запуск нецелесообразен.")
            return False

        return True

    except Exception as e:
        print(f"[WATCHDOG] Непредвиденная ошибка проверки локаторов: {e}")
        return False

    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception as e:
                print(f"[WATCHDOG] Ошибка закрытия драйвера: {e}")


def check_and_fix_locators(cookies, force=False):
    """
    Точка входа для вызова из bot.py.
    cookies — валидные куки LinkedIn (список dict), уже провалидированные вызывающим кодом.
    force=True — игнорирует TTL-кэш (используется при ручном запуске из CLI).

    Возвращает bool: можно ли безопасно запускать парсинг дальше.
    """
    global _last_check_ts, _last_check_ok

    now = time.time()
    if not force and (now - _last_check_ts) < LOCATOR_CHECK_TTL:
        print(f"[WATCHDOG] Пропускаю проверку — последняя была {int(now - _last_check_ts)} сек назад "
              f"(TTL={LOCATOR_CHECK_TTL}с). Результат из кэша: {'OK' if _last_check_ok else 'FAIL'}.")
        return _last_check_ok

    ok = _check_and_fix_impl(cookies)

    _last_check_ts = time.time()
    _last_check_ok = ok
    return ok


if __name__ == "__main__":
    # Ручной запуск из консоли: python locator_watchdog.py [tg_id]
    arg_tg_id = None
    if len(sys.argv) > 1:
        try:
            arg_tg_id = int(sys.argv[1])
        except ValueError:
            print(f"[WATCHDOG] Некорректный tg_id в аргументах: {sys.argv[1]}")
            sys.exit(1)

    if arg_tg_id is None:
        arg_tg_id = find_linked_linkedin_user()

    if arg_tg_id is None:
        print("[WATCHDOG] Нет ни одного пользователя с активной авторизацией LinkedIn — проверять нечем.")
        sys.exit(1)

    site = get_site(arg_tg_id, "linkedin")
    if not site or not site.get("is_linked") or not site.get("cookies"):
        print(f"[WATCHDOG] У пользователя {arg_tg_id} нет валидной сессии LinkedIn (нет cookies/не авторизован).")
        sys.exit(1)

    result_ok = check_and_fix_locators(site["cookies"], force=True)
    print(f"[WATCHDOG] Результат проверки: {'OK' if result_ok else 'FAIL'}")

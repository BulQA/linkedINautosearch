# ======================== СТАБИЛЬНАЯ ВЕРСИЯ С ИМИТАЦИЕЙ ЧЕЛОВЕКА ========================

import json
import os
import random
import re
import time

from urllib.parse import quote

from core.config import PROJECT_ROOT

from core.db import (
    get_site,
    set_linked,
    update_cookies,
)

from core.driver_utils import (
    check_for_captcha,
    emulate_human_behavior,
    init_driver,
    random_sleep,
)

from core.linkedin_auth import (
    auth_site,
    login_linkedin,
)

from vacancies.locators import (
    JOB_VIEW_URL_TEMPLATE,
    candidate_list,
    extract_job_id_from_componentkey,
    load_locators,
)

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


# ======================== QA FILTER ========================

def load_qa_keywords():
    with open(
            os.path.join(PROJECT_ROOT, "vacancies", "qa_keywords.json"),
            "r",
            encoding="utf-8"
    ) as f:
        return set(
            json.load(f)["keywords"]
        )


QA_KEYWORDS = load_qa_keywords()

# ------------------------------------------------------------------
# Часть слов в qa_keywords.json сама по себе НИЧЕГО не говорит о
# принадлежности вакансии к QA — это общие технические/грейдовые слова,
# которые встречаются в любых профессиях: "Senior Backend Engineer",
# "Data Engineer (Python)", "Junior Frontend Developer" и т.п. Раньше
# is_qa_job() матчила их наравне с "qa"/"tester"/"тестировщик" через
# один общий any(...) — из-за этого в выдачу попадала масса совершенно
# нерелевантных вакансий (см. пример в PR/чате). Эти слова полностью
# исключаем из решающего сигнала:
NOT_A_QA_SIGNAL = {
    "engineer", "python",
    "junior", "middle", "mid", "jun",
    "джуниор", "джун", "мид",
    "ინჟინერი", "ინჟინერ",
}

# Ещё часть слов — реальные QA-процессные термины, но тоже слишком общие
# поодиночке ("Automation Engineer" в промышленной автоматизации,
# "A/B Testing Program Manager", "Data Quality Analyst" и т.п.). Их
# засчитываем как сигнал, только если встретилось МИНИМУМ ДВА разных
# слова из этого набора одновременно (типичный реальный QA-тайтл вроде
# "Manual Test Engineer" или "Test Automation Engineer" всегда содержит
# больше одного такого слова).
WEAK_QA_SIGNAL = {
    "test", "testing", "automation", "quality",
    "assurance", "manual", "validation",
    "тест", "тестир", "качест", "верификац", "валидац",
    "ручн", "автоматизац",
    "ტესტ", "ტესტირება", "ხარისხ", "ვერიფიკ", "ვალიდ",
    "მანუალ", "ავტომატიზ",
}

# Всё остальное в qa_keywords.json (qa, qc, tester, тестировщик,
# многословные фразы вроде "quality assurance", "qa engineer" и т.д.)
# однозначно указывает на QA само по себе.
STRONG_QA_SIGNAL = QA_KEYWORDS - NOT_A_QA_SIGNAL - WEAK_QA_SIGNAL


def is_qa_job(title: str) -> bool:
    if not title:
        return False

    title = re.sub(
        r"\s+",
        " ",
        title.lower(),
    ).strip()

    if any(keyword in title for keyword in STRONG_QA_SIGNAL):
        return True

    matched_weak = {keyword for keyword in WEAK_QA_SIGNAL if keyword in title}

    # Некоторые слабые ключи — подстроки друг друга ("test" внутри
    # "testing", "тест" внутри "тестир") и иначе задвоили бы счётчик
    # на одном и том же слове в заголовке. Оставляем только "максимальные"
    # совпадения.
    maximal_weak = {
        keyword
        for keyword in matched_weak
        if not any(
            other != keyword and keyword in other
            for other in matched_weak
        )
    }

    return len(maximal_weak) >= 2


# ======================== ЗАГРУЗКА КОНФИГА ========================

CONFIG_FILE = os.path.join(PROJECT_ROOT, "vacancies", "position.json")

with open(CONFIG_FILE, "r", encoding="utf-8") as f:
    SEARCH_CONFIG = json.load(f)

REGIONS = SEARCH_CONFIG["regions"]
POSITIONS = SEARCH_CONFIG["positions"]
TIME_RANGES = SEARCH_CONFIG["time_ranges"]


# ======================== ГЕНЕРАЦИЯ URL ========================

def generate_search_urls():
    """Генерация URL для поиска вакансий"""
    urls = []

    for region_key, region_data in REGIONS.items():
        if region_key not in POSITIONS:
            print(f"⚠ Пропуск региона '{region_key}' — нет позиций.")
            continue

        geo = region_data["geoId"]

        for position in POSITIONS[region_key]:
            encoded = quote(position)

            for tpr in TIME_RANGES:
                url = (
                    "https://www.linkedin.com/jobs/search/"
                    f"?keywords={encoded}"
                    f"&geoId={geo}"
                    f"&f_TPR={tpr}"
                    f"&sortBy=R"
                )

                urls.append({
                    "region": region_data["label"],
                    "position": position,
                    "tpr": tpr,
                    "url": url
                })

    return urls


# ======================== ПОИСК ЭЛЕМЕНТА ========================

def find_first(scope, locators, key):
    """
    Возвращает первый найденный элемент.
    Сначала проверяет сам scope, затем ищет внутри него.
    """

    driver = scope.parent

    for sel in candidate_list(locators, key):

        try:
            ok = driver.execute_script(
                """
                return arguments[0].matches(arguments[1]);
                """,
                scope,
                sel,
            )

            if ok:
                return scope

        except Exception:
            pass

        try:
            return scope.find_element(
                By.CSS_SELECTOR,
                sel,
            )
        except Exception:
            pass

    return None


def has_no_results(driver, locators):
    """
    Проверяет наличие блока "Нет подходящих вакансий".

    Использует все кандидаты из locators.py.
    Возвращает True, если баннер найден.
    """

    for selector in candidate_list(locators, "no_results_banner"):
        try:
            banner = driver.find_element(
                By.CSS_SELECTOR,
                selector,
            )

            if banner.is_displayed():
                return True

        except Exception:
            continue

    return False


# ======================== ПАРСИНГ КАРТОЧЕК ========================

def parse_job_cards(driver, locators):
    """Парсинг карточек вакансий"""
    results = []

    try:
        card_selectors = candidate_list(locators, "job_card")
        cards = []
        used_selector = None

        for sel in card_selectors:
            try:
                cards = driver.find_elements(By.CSS_SELECTOR, sel)
                if cards:
                    used_selector = sel
                    break

            except Exception as e:
                print(
                    f"[PARSER] Ошибка проверки селектора job_card='{sel}': {e}"
                )

        if not cards:
            print("[PARSER] Не найдено ни одной карточки вакансии")
            return results

        # Если нашли контейнер вместо карточек
        if used_selector == "[class*='jobs-search-result']":
            try:
                real_cards = driver.find_elements(
                    By.CSS_SELECTOR,
                    ".job-card-container"
                )

            except Exception as e:
                print(
                    f"[PARSER] Не удалось получить реальные карточки: {e}"
                )


        # Если нашли один общий контейнер
        elif len(cards) == 1:
            try:
                inner_cards = cards[0].find_elements(
                    By.CSS_SELECTOR,
                    ".job-card-container"
                )
            except Exception:
                pass


    except Exception as e:
        print(
            f"[PARSER] Критическая ошибка при поиске карточек: {e}"
        )
        return results

    for li in cards:

        try:
            card = find_first(
                li,
                locators,
                "card_container"
            ) or li


        except Exception:
            card = li

        title = None
        href = None

        # ==========================
        # Получаем ссылку и название
        # ==========================

        try:
            link_el = find_first(
                card,
                locators,
                "title_link"
            )

        except Exception:
            link_el = None

        if not link_el:
            try:
                link_el = card.find_element(
                    By.CSS_SELECTOR,
                    "a[data-control-id]"
                )
            except Exception:
                link_el = None

        if link_el:

            try:

                title = (
                        link_el.get_attribute("aria-label")
                        or link_el.text
                        or ""
                )

                title = " ".join(
                    title.split()
                )

                raw_href = (
                        link_el.get_attribute("href")
                        or ""
                )

                if raw_href.startswith("/"):
                    href = (
                            "https://www.linkedin.com"
                            + raw_href
                    )

                elif raw_href:
                    href = raw_href


            except Exception as e:
                print(
                    "[TITLE PARSE ERROR]",
                    e
                )

        # ==========================
        # componentkey fallback
        # ==========================

        if not href:

            try:

                componentkey = (
                        li.get_attribute("componentkey")
                        or card.get_attribute("componentkey")
                        or ""
                )

                job_id = extract_job_id_from_componentkey(
                    componentkey
                )

            except Exception:
                job_id = None

            if job_id:
                href = JOB_VIEW_URL_TEMPLATE.format(
                    job_id=job_id
                )

        # ==========================
        # Защита от рекомендаций
        # ==========================

        if href:

            bad_patterns = [
                "/jobs/collections/recommended/",
                "/jobs/search/?currentJobId=",
                "/jobs/collections/hiring-in-network/",
            ]

            if any(
                    x in href
                    for x in bad_patterns
            ):
                continue

        if not href or not title:
            continue

        # ==========================
        # QA FILTER
        # ==========================

        if not is_qa_job(title):
            continue

        # ==========================
        # Компания
        # ==========================

        try:

            company_el = find_first(
                card,
                locators,
                "company"
            )

            company = (
                company_el.text.strip()
                if company_el
                else "—"
            )

        except Exception:
            company = "—"

        # ==========================
        # Локация
        # ==========================

        try:

            location_el = find_first(
                card,
                locators,
                "location"
            )

            location = (
                location_el.text.strip()
                if location_el
                else "—"
            )

        except Exception:
            location = "—"

        # ==========================
        # Дата
        # ==========================

        try:

            posted_el = find_first(
                card,
                locators,
                "posted_date"
            )

            # Fallback: иногда watchdog не находит локатор,
            # но внутри карточки всё ещё присутствует <time>.
            if not posted_el:
                try:
                    posted_el = card.find_element(
                        By.TAG_NAME,
                        "time",
                    )
                except Exception:
                    posted_el = None

            if posted_el:

                # Берём только первый текстовый узел <time>,
                # игнорируя вложенные visually-hidden элементы,
                # которые содержат текст фильтра ("В течение последних 24 часов").
                posted = driver.execute_script(
                    """
                    const node = arguments[0];

                    for (const child of node.childNodes) {
                        if (child.nodeType === Node.TEXT_NODE) {
                            const text = child.textContent.trim();

                            if (text)
                                return text;
                        }
                    }

                    return "";
                    """,
                    posted_el,
                )

                posted = posted or "—"

            else:
                posted = "—"

        except Exception:
            posted = "—"

        results.append(
            {
                "title": title,
                "company": company,
                "location": location,
                "posted": posted,
                "link": href,
            }
        )

    return results


# ======================== ПРИМЕНЕНИЕ КУКОВ ========================

def apply_cookies(driver, cookies):
    """
    Восстанавливает авторизацию по cookies.

    Возвращает:
        True - если сессия успешно восстановлена.
        False - если требуется повторная авторизация.
    """
    if not cookies:
        print("[PARSER] Cookies отсутствуют.")
        return False

    try:
        driver.get("https://www.linkedin.com/")
        random_sleep(2.0, 3.0)

        try:
            driver.delete_all_cookies()
        except Exception:
            pass

        applied = 0

        for cookie in cookies:
            c = dict(cookie)

            for field in ("sameSite", "hostOnly", "storeId", "id", "session"):
                c.pop(field, None)

            if "expiry" in c:
                try:
                    c["expiry"] = int(c["expiry"])
                except Exception:
                    c.pop("expiry", None)

            domain = c.get("domain", "")
            if domain and "linkedin.com" not in domain:
                continue

            try:
                driver.add_cookie(c)
                applied += 1
            except Exception as e:
                print(f"[PARSER] Cookie '{c.get('name')}' пропущена: {e}")

        if applied == 0:
            print("[PARSER] Не удалось применить ни одной cookie.")
            return False

        driver.get("https://www.linkedin.com/feed/")
        random_sleep(3.0, 4.0)

        current = driver.current_url.lower()

        if any(x in current for x in ("/login", "/checkpoint", "/challenge", "/authwall")):
            print("[PARSER] LinkedIn отклонил cookies.")
            return False

        current_cookies = driver.get_cookies()
        li_at = next((c for c in current_cookies if c.get("name") == "li_at"), None)

        if li_at is None:
            print("[PARSER] li_at отсутствует.")
            return False

        print("[PARSER] ✔ Авторизация по cookies успешна.")
        return True

    except Exception as e:
        print(f"[PARSER] Ошибка применения cookies: {e}")
        return False


def ensure_linkedin_session(tg_id):
    """
    Возвращает актуальные cookies LinkedIn.

    Логика:
    1. Берёт данные пользователя из БД.
    2. Если есть валидный li_at — использует существующие cookies.
    3. Если li_at отсутствует — автоматически выполняет повторную авторизацию.
    4. Новые cookies сохраняются в БД.
    """
    site = get_site(tg_id, "linkedin")

    if not site:
        raise RuntimeError("LinkedIn не привязан.")

    if not site.get("is_linked"):
        raise RuntimeError("LinkedIn не авторизован.")

    cookies = site.get("cookies") or []

    if any(c.get("name") == "li_at" for c in cookies):
        return cookies

    print("[PARSER] li_at отсутствует. Выполняю автоматическую авторизацию...")

    login = site.get("login")
    password = site.get("password")

    if not login or not password:
        raise RuntimeError("Не сохранены логин/пароль LinkedIn.")

    ok, cookies = auth_site(login, password)

    if not ok:
        set_linked(tg_id, "linkedin", False)
        raise RuntimeError("Не удалось повторно авторизоваться в LinkedIn.")

    update_cookies(tg_id, "linkedin", cookies)
    set_linked(tg_id, "linkedin", True)

    print("[PARSER] ✔ Cookies успешно обновлены.")

    return cookies


def ensure_authenticated(driver, tg_id):
    """
    Полностью автоматическое восстановление авторизации.

    Алгоритм:
    1. Получить login/password/cookies из БД.
    2. Попытаться авторизоваться по cookies.
    3. Если cookies устарели — выполнить обычный вход.
    4. Получить свежие cookies.
    5. Сохранить их в БД.
    6. Вернуть актуальные cookies.
    """
    site = get_site(tg_id, "linkedin")

    if not site:
        raise RuntimeError(f"[PARSER] Для пользователя {tg_id} не найден аккаунт LinkedIn.")

    login = site["login"]
    password = site["password"]
    cookies = site.get("cookies") or []

    if cookies:
        print("[PARSER] Попытка авторизации по cookies...")

        try:
            if apply_cookies(driver, cookies):
                print("[PARSER] ✔ Авторизация по cookies успешна.")

                try:
                    fresh = driver.get_cookies()
                    update_cookies(tg_id=tg_id, site_name="linkedin", cookies=fresh)
                except Exception as e:
                    print("[PARSER] Не удалось обновить cookies в БД:", e)

                return fresh

        except Exception as e:
            print(f"[PARSER] Авторизация по cookies завершилась ошибкой: {e}")

    print("[PARSER] Выполняю вход по логину и паролю...")

    ok = login_linkedin(driver, login, password)

    if not ok:
        raise RuntimeError("[PARSER] Не удалось выполнить вход в LinkedIn. \n Перезапустите бот /start")

    try:
        new_cookies = driver.get_cookies()
    except Exception as e:
        raise RuntimeError(f"[PARSER] Не удалось получить cookies после авторизации: {e}")

    try:
        update_cookies(tg_id=tg_id, site_name="linkedin", cookies=new_cookies)
        print("[PARSER] ✔ Новые cookies сохранены в БД.")
    except Exception as e:
        print(f"[PARSER] Не удалось сохранить cookies в БД: {e}")

    return new_cookies


# ======================== ОСНОВНАЯ ФУНКЦИЯ ========================

def run_linkedin_job_search(
        tg_id,
        live_session_manager,
        headless=False,
        max_retries=3,
        on_jobs=None,
):
    """
    Основная функция запуска парсинга.

    Args:
        tg_id: Telegram ID пользователя.
        live_session_manager: сервис live-сессий.
        headless: использовать headless режим.
        max_retries: количество попыток открытия страницы.
        on_jobs: callback, вызываемый после получения новой пачки вакансий.
    """

    locators = load_locators()
    driver = init_driver(headless=headless)

    live_session_manager.start(tg_id)

    try:
        cookies = ensure_authenticated(driver, tg_id)

        urls = generate_search_urls()
        all_jobs = []

        print("\n🔎 Начинаю обход LinkedIn...\n")

        for idx, search in enumerate(urls, 1):

            url = search["url"]

            print(
                f"➡ [{idx}/{len(urls)}] {search['position']} ({search['region']})"
            )

            retry_count = 0
            success = False

            while retry_count < max_retries and not success:

                try:
                    driver.get(url)

                    random_sleep(2.0, 5.0)

                    emulate_human_behavior(driver, "medium")

                    if check_for_captcha(driver):
                        random_sleep(2.0, 4.0)

                    #
                    # Если LinkedIn сразу показал баннер
                    # "Нет подходящих вакансий",
                    # то карточек здесь уже не будет.
                    #
                    if has_no_results(driver, locators):
                        print("   ⚠ LinkedIn сообщает: Нет совпадений по запросу.")
                        success = True
                        break

                    job_card_selector = candidate_list(
                        locators,
                        "job_card"
                    )[0]

                    try:
                        WebDriverWait(driver, 10).until(
                            EC.presence_of_element_located(
                                (
                                    By.CSS_SELECTOR,
                                    job_card_selector,
                                )
                            )
                        )
                    except Exception:
                        pass

                    jobs = parse_job_cards(driver, locators)

                    if jobs:
                        # Live-сессия больше не пополняется здесь "сырыми"
                        # карточками — среди
                        # них полно дублей (одна и та же вакансия всплывает
                        # в нескольких из 72 комбинаций позиция+регион,
                        # плюс сюда же попадают вакансии, уже сохранённые
                        # в fresh_vacancies на прошлых прогонах). Открытому
                        # live-вьюверу должны попадать только вакансии,
                        # реально признанные новыми — этим занимается
                        # колбэк on_jobs (см. bot.py: on_jobs_batch), который
                        # знает результат дедупликации против БД.
                        if on_jobs:
                            on_jobs(jobs)

                        all_jobs.extend(jobs)

                    print(f"   ✔ Найдено {len(jobs)} вакансий")

                    success = True

                    random_sleep(3.0, 8.0)

                except Exception as e:

                    retry_count += 1

                    print(
                        f"   ❌ Ошибка ({retry_count}/{max_retries}): {str(e)[:150]}"
                    )

                    if retry_count < max_retries:

                        time.sleep(random.randint(5, 10))

                        if retry_count == 2:
                            driver.quit()
                            driver = init_driver(headless=headless)
                            cookies = ensure_authenticated(driver, tg_id)

            if idx < len(urls):
                time.sleep(random.randint(5, 15))

        print(f"\n✔ Собрано вакансий: {len(all_jobs)}")

        live_session_manager.finish(tg_id)

        try:
            updated_cookies = driver.get_cookies()
        except Exception:
            updated_cookies = cookies

        return {
            "items": all_jobs,
            "cookies": updated_cookies,
        }

    except Exception:
        live_session_manager.clear(tg_id)
        raise

    finally:
        driver.quit()


# ======================== ТОЧКА ВХОДА ДЛЯ ТЕСТИРОВАНИЯ ========================

if __name__ == "__main__":
    from vacancies.live_jobs import LiveSessionManager

    print("Запуск парсера в тестовом режиме...")

    TEST_TG_ID = 7851460842  # замени при необходимости на свой Telegram ID

    result = run_linkedin_job_search(
        tg_id=TEST_TG_ID,
        live_session_manager=LiveSessionManager(),
        headless=False,
        max_retries=2,
    )

    print("\nРезультаты парсинга:")
    print(json.dumps(result, indent=2, ensure_ascii=False)[:1000])

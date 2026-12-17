# ======================== СТАБИЛЬНАЯ ВЕРСИЯ С ИМИТАЦИЕЙ ЧЕЛОВЕКА ========================

import json
import os
import random
import re
import time

from urllib.parse import quote

from core.console import log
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
    BROWSER_FAILURES,
    open_authenticated_browser,
    open_working_tab,
    random_sleep,
)

from core.linkedin_auth import (
    auth_site,
    login_linkedin,
)

from vacancies.locators import (
    JOB_COMPONENT_SELECTOR,
    JOB_VIEW_URL_TEMPLATE,
    candidate_list,
    extract_job_id_from_componentkey,
    job_id_from_link,
    load_locators,
)

from selenium.common.exceptions import NoSuchWindowException, TimeoutException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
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
    seen = set()
    for region_key in POSITIONS.keys() - REGIONS.keys():
        log(f"Пропуск региона '{region_key}' без geoId, позиций {len(POSITIONS[region_key])}.")

    for region_key, region_data in REGIONS.items():
        if region_key not in POSITIONS:
            log(f"⚠ Пропуск региона '{region_key}' — нет позиций.")
            continue

        geo = region_data.get("geoId")
        if not geo:
            log(f"Пропуск региона '{region_key}' без geoId.")
            continue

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

                if url in seen:
                    continue
                seen.add(url)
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
    """Распознаём явное сообщение LinkedIn, в том числе над рекомендациями."""
    return driver.execute_script(r"""
        const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
        const headers = document.querySelectorAll('main h1,main h2,main h3,main [role="heading"]');
        const empty = /^(поиск не дал результатов|нет подходящих вакансий|no matching jobs(?: found)?|no results found|no jobs found)[.!]?$/i;
        for (const el of headers) {
            if (visible(el) && empty.test(el.innerText.trim().replace(/\s+/g, ' '))) return true;
        }
        for (const selector of arguments[0]) {
            try {
                if ([...document.querySelectorAll(selector)].some(visible)) return true;
            } catch (err) { /* Пробуем следующий селектор. */ }
        }
        return false;
    """, candidate_list(locators, "no_results_banner")) is True


def wait_for_job_signal(driver, locators, timeout=12):
    """Для проверки и самого поиска ждём одни и те же признаки выдачи."""
    selectors = [JOB_COMPONENT_SELECTOR, *candidate_list(locators, "job_card")]

    def ready(d):
        return has_no_results(d, locators) or d.execute_script("""
            return arguments[0].some(s => {
                try {
                    return [...document.querySelectorAll(s)].some(el =>
                        el.innerText?.trim() || el.querySelector('a[aria-label][href]'));
                } catch (err) { return false; }
            });
        """, selectors)

    try:
        return bool(WebDriverWait(driver, timeout).until(ready))
    except TimeoutException:
        return False


def _component_jobs(driver):
    """В новой выдаче ID и текст находятся в списке, а ссылка — в отдельной панели."""
    rows = driver.execute_script(r"""
        const result = [];
        const clean = text => (text || '').replace(/\s+/g, ' ').trim();
        for (const card of document.querySelectorAll(arguments[0])) {
            const key = card.getAttribute('componentkey');
            const parent = card.parentElement?.closest(arguments[0]);
            if (parent?.getAttribute('componentkey') === key) continue;
            const first = card.querySelector('p');
            if (!first) continue;
            // У заголовка есть дублирующая озвучка с пометкой «Выбрано».
            const visual = first.querySelector('span[aria-hidden="true"]');
            const title = clean(visual?.innerText) || clean(first.innerText.split('\n').filter(s=>s.trim()).pop());
            let group = first.parentElement;
            while (group !== card && group.querySelectorAll('p').length < 2) group = group.parentElement;
            const fields = [...group.querySelectorAll('p')].map(p => clean(p.innerText));
            const date = card.querySelector('time')?.innerText ||
                card.innerText.split('\n').find(t => /^\s*\d+.+(?:назад|ago)\s*$/i.test(t));
            result.push([key, title, fields[1], fields[2], clean(date)]);
        }
        return result;
    """, JOB_COMPONENT_SELECTOR)
    jobs = {}
    for key, title, company, location, posted in rows or []:
        job_id = extract_job_id_from_componentkey(key)
        if not job_id or not title or job_id in jobs:
            continue
        jobs[job_id] = {
            "job_id": job_id, "title": title, "company": company or "—",
            "location": location or "—", "posted": posted or "—",
            "link": JOB_VIEW_URL_TEMPLATE.format(job_id=job_id),
        }
    return list(jobs.values())


def parse_job_cards(driver, locators):
    """Применяем фильтр QA только после успешного чтения карточек."""
    jobs = read_job_cards(driver, locators)
    return [job for job in jobs if is_qa_job(job["title"])]


def read_job_cards(driver, locators):
    """Проверка локаторов использует то же чтение, что и рабочий поиск."""
    if has_no_results(driver, locators):
        return []
    components = _component_jobs(driver)
    if components:
        return components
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
                log(
                    f"Ошибка проверки селектора job_card='{sel}': {e}"
                )

        if not cards:
            if has_no_results(driver, locators):
                return results
            raise LookupError("Страница без карточек и без подтверждения пустой выдачи")

        # Если нашли контейнер вместо карточек
        if used_selector == "[class*='jobs-search-result']":
            try:
                real_cards = driver.find_elements(
                    By.CSS_SELECTOR,
                    ".job-card-container"
                )
                cards = real_cards or cards

            except Exception as e:
                log(
                    f"Не удалось получить реальные карточки: {e}"
                )


        # Если нашли один общий контейнер
        elif len(cards) == 1:
            try:
                inner_cards = cards[0].find_elements(
                    By.CSS_SELECTOR,
                    ".job-card-container"
                )
                cards = inner_cards or cards
            except Exception:
                pass


    except Exception as e:
        log(
            f"Критическая ошибка при поиске карточек: {e}"
        )
        raise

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
                log(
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

        if not title:
            title_el = find_first(card, locators, "title_text")
            title = " ".join(title_el.text.split()) if title_el else None
        if not title or not job_id_from_link(href):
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
                "job_id": job_id_from_link(href),
                "title": title,
                "company": company,
                "location": location,
                "posted": posted,
                "link": href,
            }
        )

    if not results:
        raise LookupError("Карточки найдены, но нет ни одной с названием и ссылкой")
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
        log("Cookies отсутствуют.")
        return False

    try:
        return _apply_cookies_once(driver, cookies)
    except NoSuchWindowException:
        # Повторяем с первой навигации: часть cookies уже могла быть записана.
        log("Рабочая вкладка закрыта. Открываю новую в той же сессии.", flush=True)
        open_working_tab(driver)
        return _apply_cookies_once(driver, cookies)


def _apply_cookies_once(driver, cookies):
    stage = "открытие LinkedIn"
    try:
        driver.get("https://www.linkedin.com/")
        random_sleep(2.0, 3.0)

        stage = "очистка cookies"
        try:
            driver.delete_all_cookies()
        except BROWSER_FAILURES:
            raise
        except Exception:
            pass

        stage = "установка cookies"
        applied = 0

        for cookie in cookies:
            c = dict(cookie)

            for field in ("sameSite", "hostOnly", "storeId", "id", "session"):
                c.pop(field, None)

            if "expiry" in c:
                try:
                    c["expiry"] = int(c["expiry"])
                except (TypeError, ValueError, OverflowError):
                    c.pop("expiry", None)

            domain = c.get("domain", "")
            if domain and "linkedin.com" not in domain:
                continue

            try:
                driver.add_cookie(c)
                applied += 1
            except BROWSER_FAILURES:
                raise
            except Exception as e:
                log(f"Cookie '{c.get('name')}' пропущена: {e}")

        if applied == 0:
            log("Не удалось применить ни одной cookie.")
            return False

        stage = "открытие ленты"
        driver.get("https://www.linkedin.com/feed/")
        random_sleep(3.0, 4.0)

        stage = "проверка авторизации"
        current = driver.current_url.lower()

        if any(x in current for x in ("/login", "/checkpoint", "/challenge", "/authwall")):
            log("LinkedIn отклонил cookies.")
            return False

        current_cookies = driver.get_cookies()
        li_at = next((c for c in current_cookies if c.get("name") == "li_at"), None)

        if li_at is None:
            log("li_at отсутствует.")
            return False

        log(f"✔ Применено cookies: {applied}. Найдена cookie li_at.")
        return True

    except BROWSER_FAILURES as error:
        log(f"Сбой браузера на этапе «{stage}»: {type(error).__name__}", flush=True)
        raise
    except Exception as e:
        log(f"Ошибка применения cookies: {e}")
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

    log("li_at отсутствует. Выполняю автоматическую авторизацию...")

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

    log("✔ Cookies успешно обновлены.")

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
        log("Пробую войти по сохранённым cookies...")

        try:
            if apply_cookies(driver, cookies):
                log("✔ Авторизация по cookies успешна.")

                fresh = cookies
                try:
                    fresh = driver.get_cookies()
                    update_cookies(tg_id=tg_id, site_name="linkedin", cookies=fresh)
                except BROWSER_FAILURES:
                    raise
                except Exception as e:
                    log("Не удалось обновить cookies в БД:", e)

                return fresh

        except BROWSER_FAILURES:
            raise
        except Exception as e:
            log(f"Авторизация по cookies завершилась ошибкой: {e}")

    log("Выполняю вход по логину и паролю...")

    ok = login_linkedin(driver, login, password)

    if not ok:
        raise RuntimeError("[PARSER] Не удалось выполнить вход в LinkedIn. \n Перезапустите бот /start")

    try:
        new_cookies = driver.get_cookies()
    except BROWSER_FAILURES:
        raise
    except Exception as e:
        raise RuntimeError(f"[PARSER] Не удалось получить cookies после авторизации: {e}")

    try:
        update_cookies(tg_id=tg_id, site_name="linkedin", cookies=new_cookies)
        log("✔ Новые cookies сохранены в БД.")
    except Exception as e:
        log(f"Не удалось сохранить cookies в БД: {e}")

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
    driver = None

    live_session_manager.start(tg_id)

    try:
        driver, cookies = open_authenticated_browser(
            init_driver, ensure_authenticated, tg_id, headless=headless
        )

        urls = generate_search_urls()
        all_jobs = []
        completed = 0

        log(f"🔎 Уникальных поисковых запросов LinkedIn: {len(urls)}")

        for idx, search in enumerate(urls, 1):

            url = search["url"]

            log(
                f"➡ [{idx}/{len(urls)}] {search['position']} ({search['region']}, {search['tpr']})"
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
                        log("   ⚠ LinkedIn сообщает: Нет совпадений по запросу.")
                        success = True
                        break

                    wait_for_job_signal(driver, locators, timeout=10)
                    jobs = parse_job_cards(driver, locators)

                    if jobs:
                        # В live-сессию записи добавляет on_jobs после проверки дублей.
                        if on_jobs:
                            on_jobs(jobs)

                        all_jobs.extend(jobs)

                    log(f"   ✔ Карточек после фильтра QA: {len(jobs)}")

                    success = True

                    random_sleep(3.0, 8.0)

                except Exception as e:

                    retry_count += 1

                    log(
                        f"   ❌ Ошибка ({retry_count}/{max_retries}): {str(e)[:150]}"
                    )

                    if retry_count < max_retries:

                        time.sleep(random.randint(5, 10))

                        if retry_count == 2:
                            driver.quit()
                            driver = None
                            driver, cookies = open_authenticated_browser(
                                init_driver, ensure_authenticated, tg_id, headless=headless
                            )

            if success:
                completed += 1
            if idx < len(urls):
                time.sleep(random.randint(5, 15))

        log(f"Завершено запросов: {completed}/{len(urls)}. Карточек QA с повторами: {len(all_jobs)}")

        live_session_manager.finish(tg_id)
        if not completed:
            return {"error": "Нет успешно выполненных запросов LinkedIn."}

        try:
            updated_cookies = driver.get_cookies()
        except Exception:
            updated_cookies = cookies

        return {
            "items": all_jobs,
            "requests_completed": completed,
            "requests_total": len(urls),
            "cookies": updated_cookies,
        }

    except Exception:
        live_session_manager.clear(tg_id)
        raise

    finally:
        if driver is not None:
            driver.quit()


# ======================== ТОЧКА ВХОДА ДЛЯ ТЕСТИРОВАНИЯ ========================

if __name__ == "__main__":
    from vacancies.live_jobs import LiveSessionManager

    log("Запуск парсера в тестовом режиме...")

    TEST_TG_ID = 7851460842  # замени при необходимости на свой Telegram ID

    result = run_linkedin_job_search(
        tg_id=TEST_TG_ID,
        live_session_manager=LiveSessionManager(),
        headless=False,
        max_retries=2,
    )

    log("\nРезультаты парсинга:")
    log(json.dumps(result, indent=2, ensure_ascii=False)[:1000])

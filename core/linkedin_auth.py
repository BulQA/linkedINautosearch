import time
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from core.console import log
from core.driver_utils import BROWSER_FAILURES, init_driver


# -------------------------------------------------------------
#  АНИМАЦИЯ ЗАГРУЗКИ (для бота)
# -------------------------------------------------------------

def linkedin_auth_animation(bot, chat_id, flag_running):
    """Крутит анимацию пока flag_running[0] == True"""
    frames = [
        "🔵 LinkedIn\n▫️▫️▫️▫️▫️ Авторизация…",
        "🔵 LinkedIn\n🔹▫️▫️▫️▫️ Авторизация…",
        "🔵 LinkedIn\n🔹🔹▫️▫️▫️ Авторизация…",
        "🔵 LinkedIn\n🔹🔹🔹▫️▫️ Авторизация…",
        "🔵 LinkedIn\n🔹🔹🔹🔹▫️ Авторизация…",
        "🔵 LinkedIn\n🔹🔹🔹🔹🔹 Авторизация…"
    ]

    msg = bot.send_message(chat_id, frames[0])
    i = 0

    while flag_running[0]:
        try:
            bot.edit_message_text(frames[i % len(frames)], chat_id, msg.message_id)
        except Exception:
            pass
        i += 1
        time.sleep(0.35)

    # когда авторизация закончилась — удаляем сообщение
    try:
        bot.delete_message(chat_id, msg.message_id)
    except Exception:
        pass


# -------------------------------------------------------------
#  ANTI-DETECT ВСПОМОГАТЕЛЬНЫЕ
# -------------------------------------------------------------

def human_sleep(base: float, spread: float = 0.3):
    """Рандомная задержка вокруг base секунд."""
    delay = max(0.05, __import__("random").uniform(base - spread, base + spread))
    time.sleep(delay)


def human_type(element, text: str):
    """Посимвольный ввод с рандомными паузами."""
    for ch in text:
        element.send_keys(ch)
        human_sleep(0.12, 0.08)


def human_mouse_wiggle(driver):
    """Небольшое движение мыши (эмуляция через JS)."""
    try:
        script = """
            const ev = new MouseEvent('mousemove', {
                view: window,
                bubbles: true,
                cancelable: true,
                clientX: Math.floor(window.innerWidth * 0.3 + Math.random()*100),
                clientY: Math.floor(window.innerHeight * 0.3 + Math.random()*100)
            });
            document.dispatchEvent(ev);
        """
        driver.execute_script(script)
    except Exception:
        pass


def human_scroll(driver):
    """Лёгкий скролл страницы вверх-вниз."""
    try:
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight * 0.3);")
        human_sleep(0.4, 0.2)
        driver.execute_script("window.scrollTo(0, 0);")
        human_sleep(0.3, 0.15)
    except Exception:
        pass

# -------------------------------------------------------------
#  ОБРАБОТКА POPUP "STAY SIGNED IN" (все языки)
# -------------------------------------------------------------

STAY_SIGNED_LOCATORS = [
    "Yes", "Stay", "Save", "Continue", "OK",
    "Сохранить", "Остаться", "Да", "Продолжить",
    "Запомнить", "Залишитися", "Продовжити"
]


def try_close_stay_signed_popup(driver):
    xpath = "//button[" + " or ".join(
        [f"contains(., '{txt}')" for txt in STAY_SIGNED_LOCATORS]
    ) + "]"

    try:
        btn = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.XPATH, xpath))
        )
        driver.execute_script("arguments[0].click();", btn)
        human_sleep(1.2, 0.4)
        log("✔ Popup 'stay signed in' закрыт")
        return True
    except Exception:
        log("ℹ Popup не найден — возможно, он не показывался.")
        return False


# -------------------------------------------------------------
#  ПОЛНАЯ АВТОРИЗАЦИЯ LINKEDIN (MOBILE + ANTI-DETECT)
# -------------------------------------------------------------

def login_linkedin(driver, login, password):
    """
    Выполняет полноценную авторизацию LinkedIn.

    Перед каждой попыткой очищает состояние браузера, чтобы
    остатки старой сессии не мешали новой авторизации.
    """

    try:
        log("Подготовка браузера к авторизации...")

        #
        # Полностью очищаем старую сессию
        #
        try:
            driver.delete_all_cookies()
        except BROWSER_FAILURES:
            raise
        except Exception:
            pass

        try:
            driver.execute_script("""
                window.localStorage.clear();
                window.sessionStorage.clear();
            """)
        except BROWSER_FAILURES:
            raise
        except Exception:
            pass

        #
        # Иногда LinkedIn держит сессию даже после удаления cookies.
        # Явный logout помогает сбросить её.
        #
        try:
            driver.get("https://www.linkedin.com/logout/")
            human_sleep(1.5, 0.5)
        except BROWSER_FAILURES:
            raise
        except Exception:
            pass

        login_url = "https://www.linkedin.com/checkpoint/lg/login"

        driver.get(login_url)
        human_sleep(2.5, 0.5)

        human_mouse_wiggle(driver)
        human_scroll(driver)

        #
        # Поля логина
        #
        email_field = None

        for by, selector in [
            (By.ID, "username"),
            (By.NAME, "session_key"),
            (By.CSS_SELECTOR, "input[name='session_key']"),
            (By.CSS_SELECTOR, "input[type='email']"),
        ]:
            try:
                email_field = driver.find_element(by, selector)
                if email_field:
                    break
            except BROWSER_FAILURES:
                raise
            except Exception:
                continue

        #
        # Поле пароля
        #
        pass_field = None

        for by, selector in [
            (By.ID, "password"),
            (By.NAME, "session_password"),
            (By.CSS_SELECTOR, "input[name='session_password']"),
            (By.CSS_SELECTOR, "input[type='password']"),
        ]:
            try:
                pass_field = driver.find_element(by, selector)
                if pass_field:
                    break
            except BROWSER_FAILURES:
                raise
            except Exception:
                continue

        if email_field is None or pass_field is None:
            log("Не найдены поля авторизации.")
            return False

        email_field.clear()
        pass_field.clear()

        human_sleep(0.4, 0.2)

        human_type(email_field, login)

        human_sleep(0.4, 0.2)

        human_type(pass_field, password)

        human_sleep(0.5, 0.2)

        #
        # Кнопка входа
        #
        login_button = None

        for by, selector in [
            (By.CSS_SELECTOR, "button[type='submit']"),
            (By.CSS_SELECTOR, "button.sign-in-form__submit-btn"),
            (By.XPATH, "//button[contains(., 'Sign in')]"),
            (By.XPATH, "//button[contains(., 'Войти')]"),
        ]:
            try:
                login_button = driver.find_element(by, selector)
                if login_button:
                    break
            except BROWSER_FAILURES:
                raise
            except Exception:
                continue

        if login_button:
            driver.execute_script(
                "arguments[0].click();",
                login_button
            )
        else:
            pass_field.submit()

        human_sleep(4.0, 1.0)

        try_close_stay_signed_popup(driver)

        #
        # Ждём окончания авторизации
        #
        timeout = time.time() + 25

        while time.time() < timeout:

            current = driver.current_url.lower()

            if any(x in current for x in (
                "/checkpoint/challenge",
                "/challenge",
            )):
                log("Требуется подтверждение входа.")
                return False

            if "/feed" in current:
                break

            cookies = driver.get_cookies()

            if any(c.get("name") == "li_at" for c in cookies):
                break

            human_sleep(1.0, 0.2)

        cookies = driver.get_cookies()

        if not any(c.get("name") == "li_at" for c in cookies):
            log("LinkedIn не выдал li_at.")
            return False

        log("Авторизация успешно завершена.")

        return True

    except BROWSER_FAILURES:
        raise
    except Exception as e:
        log(f"Ошибка авторизации: {e}")
        return False


# -------------------------------------------------------------
#  ГЛАВНАЯ ФУНКЦИЯ АВТОРИЗАЦИИ
# -------------------------------------------------------------

def auth_site(login: str, password: str):
    """
    Безопасная обёртка над init_driver + login_linkedin.
    В ЛЮБОМ случае возвращает (ok: bool, cookies: list),
    не кидает исключения наверх.
    """
    driver = None

    try:
        try:
            driver = init_driver()
        except Exception as e:
            log(f"Ошибка запуска драйвера: {e}")
            return False, []

        ok = login_linkedin(driver, login, password)

        if not ok:
            log("login_linkedin вернул False")
            return False, []

        try:
            cookies = driver.get_cookies()
        except Exception as e:
            log(f"Не удалось получить cookies: {e}")
            return False, []

        IMPORTANT = {"li_at", "JSESSIONID", "bcookie", "lidc", "lang"}
        filtered = []
        for c in cookies:
            if c.get("name") not in IMPORTANT:
                continue
            c = dict(c)
            c.pop("sameSite", None)
            c.pop("secure", None)
            c.pop("httpOnly", None)
            filtered.append(c)

        if not any(c.get("name") == "li_at" for c in filtered):
            log("❌ li_at отсутствует — авторизация считается неуспешной.")
            return False, []

        return True, filtered

    except Exception as e:
        log(f"Общая ошибка авторизации: {e}")
        return False, []

    finally:
        try:
            if driver is not None:
                driver.quit()
        except Exception as e:
            log(f"Ошибка при закрытии драйвера: {e}")

"""
driver_utils.py — ЕДИНСТВЕННОЕ место, где создаётся undetected-chromedriver.

Здесь и только здесь лежит init_driver(). Любой другой модуль, которому
нужен драйвер, обязан импортировать его отсюда:

    from driver_utils import init_driver

НЕ создавать uc.Chrome(...) напрямую в других файлах — иначе снова
получится рассинхрон (как было раньше, когда linkedin_auth.py и
linkedin_parser.py держали два независимых init_driver с разными
настройками, и правки в одном файле не влияли на другой).

Модуль намеренно не импортирует ничего из db.py / linkedin_auth.py /
linkedin_parser.py — только selenium/uc/stdlib. Это чисто технический
слой (браузер + анти-детект + эмуляция поведения), без LinkedIn-специфичной
бизнес-логики (авторизация, cookies, парсинг — живут в linkedin_auth.py
и linkedin_parser.py).
"""

import random
import re
import subprocess
import time
from contextlib import contextmanager

import undetected_chromedriver as uc
from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, TimeoutException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from urllib3.exceptions import MaxRetryError, ProtocolError, ReadTimeoutError

from core.console import log
from core.driver_cache import resolve_driver_path


PAGE_TIMEOUT = 30
COMMAND_TIMEOUT = 40
BROWSER_FAILURES = (
    NoSuchWindowException, InvalidSessionIdException, TimeoutException,
    ReadTimeoutError, MaxRetryError, ProtocolError,
)


def _quit_safely(driver):
    try:
        driver.quit()
    except Exception as error:
        log(f"Ошибка закрытия Chrome: {error}")


def open_authenticated_browser(factory, authenticate, tg_id, **options):
    """Retry only startup authentication, before any browser work is dispatched."""
    for attempt in range(2):
        driver = None
        try:
            driver = factory(**options)
            return driver, authenticate(driver, tg_id)
        except BaseException as error:
            if driver is not None:
                _quit_safely(driver)
            if not isinstance(error, BROWSER_FAILURES):
                raise
            stage = "запуск Chrome" if driver is None else "авторизация"
            log(f"Сбой ({stage}, попытка {attempt + 1}/2): {type(error).__name__}")
            if attempt:
                if isinstance(error, (NoSuchWindowException, InvalidSessionIdException)):
                    reason = "Chrome потерял рабочую вкладку или соединение с браузером."
                else:
                    reason = "ChromeDriver не ответил вовремя или прервал соединение."
                raise RuntimeError(
                    f"{reason} Этап проверки — {stage}. Обе попытки завершились ошибкой. "
                    "Повторите операцию через меню бота."
                ) from error
            log("Перезапускаю Chrome с чистым профилем (1/1).", flush=True)


@contextmanager
def authenticated_browser(factory, authenticate, tg_id, **options):
    """Закрывает браузер и при ошибке, не повторяя действия после входа."""
    driver, _ = open_authenticated_browser(factory, authenticate, tg_id, **options)
    try:
        yield driver
    finally:
        _quit_safely(driver)


def open_working_tab(driver, timeout=5):
    """Оставляем пустую вкладку на случай закрытия рабочей во время входа."""
    def select_window(browser):
        for handle in browser.window_handles:
            try:
                browser.switch_to.window(handle)
                if browser.execute_script("return document.readyState") in ("interactive", "complete"):
                    return True
            except NoSuchWindowException:
                continue
        return False

    # Текущая вкладка может уже исчезнуть. Запрашиваем список у всей сессии.
    WebDriverWait(driver, timeout, poll_frequency=0.2, ignored_exceptions=(NoSuchWindowException,)).until(
        select_window, "Chrome не предоставил доступное окно."
    )
    driver.switch_to.new_window("tab")
    if driver.execute_script("return location.href") != "about:blank":
        raise NoSuchWindowException("Chrome не открыл пустую рабочую вкладку.")


class _ChromeDriver(uc.Chrome):
    _quit_complete = False

    def __init__(self, **kwargs):
        try:
            super().__init__(**kwargs)
        except BaseException:
            _quit_safely(self)
            raise

    def start_session(self, capabilities=None, browser_profile=None):
        # Ограничиваем и саму команду создания сессии до первого driver.get().
        self.command_executor.client_config.timeout = COMMAND_TIMEOUT
        return super().start_session(capabilities, browser_profile)

    def quit(self):
        if self._quit_complete:
            return
        super().quit()
        self._quit_complete = True

    def __del__(self):
        # The upstream destructor kills the driver again before calling quit().
        if not self._quit_complete:
            self.quit()

    @classmethod
    def _ensure_close(cls, driver):
        # undetected-chromedriver registers this callback for interpreter shutdown.
        driver.quit()


# ======================== ИНИЦИАЛИЗАЦИЯ ДРАЙВЕРА ========================

def init_driver(headless=False):
    """Запускает Chrome с временным профилем и проверяет рабочую вкладку."""
    chrome_version = get_chrome_major_version()
    log(f"Запуск Chrome (headless={headless})...", flush=True)

    options = uc.ChromeOptions()

    if headless:
        options.add_argument("--headless")
        options.add_argument("--disable-gpu")

    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")

    width, height = get_random_window_size()
    options.add_argument(f"--window-size={width},{height}")

    # UC передаёт позиционные аргументы напрямую в Chrome как URL.
    options.add_argument("about:blank")

    # Уведомления/геолокацию/медиа блокируем — это обычное дело даже у живых
    # пользователей. Плюс отключаем встроенный менеджер паролей Chrome, чтобы
    # он не мешал автозаполнением/попапами.
    prefs = {
        "profile.default_content_setting_values.notifications": 2,
        "profile.default_content_setting_values.geolocation": 2,
        "profile.default_content_setting_values.media_stream_mic": 2,
        "profile.default_content_setting_values.media_stream_camera": 2,
        "profile.default_content_setting_values.popups": 2,
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "autofill.profile_enabled": False,
        "autofill.credit_card_enabled": False,
    }
    options.add_experimental_option("prefs", prefs)

    options.add_argument("--disable-save-password-bubble")
    options.add_argument("--disable-features=PasswordManagerOnboarding")

    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})

    driver = _ChromeDriver(
        options=options, version_main=chrome_version or 0,
        driver_executable_path=resolve_driver_path(chrome_version),
    )
    try:
        driver.set_page_load_timeout(PAGE_TIMEOUT)
        driver.set_script_timeout(5)
        driver.implicitly_wait(2)
        open_working_tab(driver)
        version = driver.capabilities.get("browserVersion", "unknown")
        log(f"Chrome {version}: рабочая вкладка готова.", flush=True)
        return driver
    except BaseException:
        _quit_safely(driver)
        raise


# ======================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ========================

def random_sleep(min_seconds=0.5, max_seconds=3.0, stop_event=None):
    """Случайная пауза для имитации человеческого поведения."""
    delay = random.uniform(min_seconds, max_seconds)
    if stop_event is not None:
        stop_event.wait(delay)
    else:
        time.sleep(delay)


def get_random_window_size():
    """Стабильный размер окна между запусками."""
    return 1387, 882


def get_chrome_major_version():
    """
    Возвращает major-версию установленного Google Chrome (например 150),
    либо None, если определить не удалось.
    """
    registry_keys = (
        r"HKEY_CURRENT_USER\Software\Google\Chrome\BLBeacon",
        r"HKEY_LOCAL_MACHINE\Software\Google\Chrome\BLBeacon",
    )

    for key in registry_keys:
        try:
            output = subprocess.check_output(
                ["reg", "query", key, "/v", "version"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            match = re.search(r"(\d+)\.", output)
            if match:
                version = int(match.group(1))
                log(f"✔ Обнаружен Google Chrome {version}")
                return version
        except Exception:
            continue

    log("⚠ Не удалось определить версию Google Chrome.")
    return None


def check_for_captcha(driver):
    """Проверка наличия капчи."""
    try:
        captcha = driver.find_element(By.CSS_SELECTOR, "iframe[title*='captcha'], iframe[src*='captcha']")
        if captcha and captcha.is_displayed():
            log("\n⚠ Обнаружена капча!")
            log("Пожалуйста, решите капчу вручную в открытом окне браузера...")
            log("После решения нажмите Enter для продолжения...")
            input()
            return True
    except Exception:
        pass
    return False


# ======================== ЭМУЛЯЦИЯ ПОВЕДЕНИЯ ЧЕЛОВЕКА ========================

def emulate_human_behavior(driver, intensity="medium"):
    """
    Эмуляция поведения реального пользователя.

    Args:
        driver: WebDriver
        intensity: "light", "medium", "heavy" - интенсивность эмуляции
    """
    try:
        settings = {
            "light": {"scrolls": (1, 3), "mouse_moves": (2, 5), "key_presses": (0, 1), "delay": (0.3, 1.0)},
            "medium": {"scrolls": (3, 6), "mouse_moves": (5, 10), "key_presses": (1, 3), "delay": (0.5, 2.0)},
            "heavy": {"scrolls": (5, 10), "mouse_moves": (8, 15), "key_presses": (2, 4), "delay": (0.8, 3.0)},
        }

        s = settings.get(intensity, settings["medium"])

        scroll_actions = [
            lambda: driver.execute_script("window.scrollTo(0, document.body.scrollHeight * 0.2)"),
            lambda: driver.execute_script("window.scrollTo(0, document.body.scrollHeight * 0.4)"),
            lambda: driver.execute_script("window.scrollTo(0, document.body.scrollHeight * 0.6)"),
            lambda: driver.execute_script("window.scrollTo(0, document.body.scrollHeight * 0.8)"),
            lambda: driver.execute_script("window.scrollTo(0, document.body.scrollHeight)"),
            lambda: driver.execute_script("window.scrollTo(0, 0)"),
        ]
        num_scrolls = random.randint(s["scrolls"][0], s["scrolls"][1])
        for _ in range(num_scrolls):
            random.choice(scroll_actions)()
            random_sleep(s["delay"][0], s["delay"][1])

        # 2. Движения мыши по реальным элементам
        try:
            elements = driver.find_elements(
                By.CSS_SELECTOR,
                "a, button, div[class*='job-card'], div[class*='job-card-container']"
            )

            visible = [
                el
                for el in elements
                if el.is_displayed()
            ]

            if visible:
                moves_count = min(
                    random.randint(
                        s["mouse_moves"][0],
                        s["mouse_moves"][1],
                    ),
                    len(visible),
                )

                for el in random.sample(visible, moves_count):
                    try:
                        ActionChains(driver).move_to_element(el).perform()
                        random_sleep(0.1, 0.4)
                    except Exception:
                        pass

        except Exception:
            pass

        # 3. Нажатия клавиш
        num_keys = random.randint(s["key_presses"][0], s["key_presses"][1])

        if num_keys > 0:
            body = driver.find_element(By.TAG_NAME, "body")
            keys_sequence = [
                Keys.PAGE_DOWN,
                Keys.PAGE_DOWN,
                Keys.PAGE_UP,
                Keys.END,
                Keys.HOME,
            ]

            for _ in range(num_keys):
                try:
                    body.send_keys(random.choice(keys_sequence))
                    random_sleep(0.3, 1.0)
                except Exception:
                    pass

        random_sleep(0.5, 2.0)

    except Exception as e:
        log(f"Ошибка при эмуляции поведения: {e}")

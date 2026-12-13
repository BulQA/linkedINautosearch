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

import undetected_chromedriver as uc
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys


class _ChromeDriver(uc.Chrome):
    _quit_complete = False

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
    """
    Инициализация драйвера с undetected-chromedriver.

    ВАЖНО: переведено с обычного selenium.webdriver.Chrome() + ручного
    mask_script (Object.defineProperty на navigator.webdriver/plugins/platform,
    подмена window.chrome, удаление $cdc_ переменных). Диагностика показала:
    тот же аккаунт в обычном браузере открывался нормально, а Selenium-сессия
    стабильно получала чекпоинт при переходе на страницу вакансий — значит,
    LinkedIn детектит автоматизацию глубже, чем через свойства navigator,
    которые правил mask_script. undetected-chromedriver патчит сам бинарник
    chromedriver и убирает эти следы на уровне, недоступном для JS-инъекций.

    Args:
        headless: bool - использовать headless режим (по умолчанию False)
    """
    print(">>> init_driver() CALLED <<<")

    chrome_version = get_chrome_major_version()
    print(f">>> chrome_version = {chrome_version}")

    print("\n================= ИНИЦИАЛИЗАЦИЯ ДРАЙВЕРА (UNDETECTED-CHROMEDRIVER) =================")
    print(f"🔧 Запуск undetected-chromedriver (headless={headless})...")

    options = uc.ChromeOptions()

    if headless:
        options.add_argument("--headless")
        options.add_argument("--disable-gpu")

    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")

    width, height = get_random_window_size()
    options.add_argument(f"--window-size={width},{height}")

    user_agent = get_random_user_agent()
    options.add_argument(f"user-agent={user_agent}")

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

    # ---------------------------------------------------------
    # Автоматически определяем установленную версию Google Chrome
    # и передаём её в undetected-chromedriver.
    # Это предотвращает ситуацию, когда UC пытается использовать
    # ChromeDriver другого major-релиза.
    # ---------------------------------------------------------
    if chrome_version is not None:
        print(f"✔ Использую Chrome major version: {chrome_version}")
        driver = _ChromeDriver(
            options=options,
            version_main=chrome_version,
        )
    else:
        print("⚠ Не удалось определить версию Chrome. Использую автоопределение UC.")
        driver = _ChromeDriver(options=options)

    driver.set_script_timeout(5)
    driver.implicitly_wait(2)

    actual_version = driver.capabilities.get("browserVersion", "unknown")

    print("✔ Драйвер инициализирован (undetected-chromedriver)")
    print(f"   • Browser version: {actual_version}")
    print(f"   • User-Agent: {user_agent}")
    print(f"   • Размер окна: {width}x{height}")
    print(f"   • Headless режим: {headless}\n")

    return driver


# ======================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ========================

def random_sleep(min_seconds=0.5, max_seconds=3.0):
    """Случайная пауза для имитации человеческого поведения."""
    time.sleep(random.uniform(min_seconds, max_seconds))


def get_random_user_agent():
    """
    Стабильный User-Agent (НЕ случайный между запусками).

    Раньше здесь был random.choice() из списка, включавшего Firefox UA — при
    этом реально запускается Chrome через chromedriver, и JS-движок/WebGL/
    Canvas-отпечаток всё равно выдавали Chrome. Плюс один и тот же li_at
    "приходил" каждый раз с другого устройства (разный UA + разный размер
    окна) — типичный признак угона/шеринга сессии для систем безопасности,
    что и провоцировало чекпоинт сразу после логина. Теперь отпечаток
    фиксирован.
    """
    return "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def get_random_window_size():
    """Стабильный размер окна (НЕ случайный между запусками) — см. get_random_user_agent()."""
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
            )
            match = re.search(r"(\d+)\.", output)
            if match:
                version = int(match.group(1))
                print(f"✔ Обнаружен Google Chrome {version}")
                return version
        except Exception:
            continue

    print("⚠ Не удалось определить версию Google Chrome.")
    return None


def check_for_captcha(driver):
    """Проверка наличия капчи."""
    try:
        captcha = driver.find_element(By.CSS_SELECTOR, "iframe[title*='captcha'], iframe[src*='captcha']")
        if captcha and captcha.is_displayed():
            print("\n[PARSER] ⚠ Обнаружена капча!")
            print("[PARSER] Пожалуйста, решите капчу вручную в открытом окне браузера...")
            print("[PARSER] После решения нажмите Enter для продолжения...")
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
        print(f"[PARSER] Ошибка при эмуляции поведения: {e}")

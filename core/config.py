import os
from cryptography.fernet import Fernet

from core.console import log

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_FILE = os.path.join(PROJECT_ROOT, "secret.key")


def load_or_create_key():
    """Создаёт secret.key при первом запуске, потом просто загружает его."""
    if not os.path.exists(KEY_FILE):
        key = Fernet.generate_key()
        with open(KEY_FILE, "wb") as f:
            f.write(key)
        log("Создан новый secret.key")
        return key

    with open(KEY_FILE, "rb") as f:
        return f.read().strip()


# загружаем мастер-ключ (или создаём при первом запуске)
PASSWORD_KEY = load_or_create_key()


class User:
    """
    Глобальный объект пользователя.
    Хранит данные сессии и привязанные сайты.
    Хранение логинов/паролей — только в БД!
    """

    def __init__(self, tg_id: int):
        self.tg_id = tg_id
        self.linked_sites = {}

        self.current_site = None
        self.awaiting_login_input = None
        self.awaiting_pass_input = None
        self.awaiting_settings_input = None

        self.cookies = {}

    def set_linked(self, site_name: str, status: bool):
        self.linked_sites[site_name] = status

    def is_linked(self, site_name: str) -> bool:
        return self.linked_sites.get(site_name, False)

    def set_cookies(self, site_name: str, cookies: dict):
        self.cookies[site_name] = cookies

    def get_cookies(self, site_name: str):
        return self.cookies.get(site_name)


POSITIONS = {
    "ru": [
        "тестировщик",
        "тестировщик ПО",
        "QA инженер",
        "инженер по тестированию",
        "инженер по качеству ПО",
        "middle QA инженер",
        "manual QA",
        "QA analyst",
        "QA engineer remote",
        "software tester",
        "middle QA",
        "QA middle automation",
        "QA специалист",
        "middle manual QA"
    ],
    "eu": [
        "QA engineer",
        "manual QA",
        "QA specialist",
        "QA analyst",
        "test engineer",
        "software tester",
        "QA intern",
        "junior QA engineer",
        "middle QA engineer",
        "QA software engineer",
        "QA manual tester",
        "QA engineer remote"
    ],
    "ge": [
        "QA engineer",
        "software tester",
        "ტესტერი",
        "QA ინჟინერი",
        "manual QA",
        "junior QA",
        "middle QA",
        "QA tester",
        "software quality engineer",
        "QA manual tester",
        "QA engineer remote",
        "QA software engineer",
        "QA engineer georgia"
    ]
}

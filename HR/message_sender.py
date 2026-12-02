"""Отправка одного сообщения контакту 1-го круга через окно чата на странице профиля."""

import random
import time

from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from core.driver_utils import random_sleep
from vacancies.locators import candidate_list
from HR.outreach_models import Contact
from core.page_guard import ensure_not_blocked

ELEMENT_WAIT_SECONDS = 10
KEYSTROKE_DELAY = (0.02, 0.09)

BY_STRATEGIES = {"css": By.CSS_SELECTOR, "xpath": By.XPATH}


class MessageSendError(RuntimeError):
    """Сообщение не удалось отправить (кнопка/поле не найдены или текст не ушёл)."""


def send_message(driver, locators: dict, contact: Contact, text: str) -> None:
    driver.get(contact.profile_url)
    random_sleep(3.0, 6.0)
    ensure_not_blocked(driver)

    _click(driver, _wait_for(driver, locators, "message_button"))
    random_sleep(1.0, 2.0)

    message_box = _wait_for(driver, locators, "message_box")
    message_box.click()
    _type_text(message_box, text)
    random_sleep(0.8, 1.8)

    _click(driver, _wait_for(driver, locators, "message_send"))
    random_sleep(1.5, 3.0)

    if _box_still_has_text(message_box):
        raise MessageSendError(f"Текст остался в поле ввода: {contact.profile_url}")


def _wait_for(driver, locators: dict, key: str):
    """Первый видимый элемент среди кандидатов локатора; иначе MessageSendError."""
    by = BY_STRATEGIES[locators.get(key, {}).get("by", "css")]
    deadline = time.time() + ELEMENT_WAIT_SECONDS

    while time.time() < deadline:
        for selector in candidate_list(locators, key):
            for element in driver.find_elements(by, selector):
                if element.is_displayed():
                    return element
        time.sleep(0.5)

    raise MessageSendError(f"Элемент '{key}' не найден на странице {driver.current_url}")


def _click(driver, element) -> None:
    driver.execute_script("arguments[0].click();", element)


def _type_text(element, text: str) -> None:
    lines = text.split("\n")

    for index, line in enumerate(lines):
        for char in line:
            element.send_keys(char)
            time.sleep(random.uniform(*KEYSTROKE_DELAY))

        if index < len(lines) - 1:
            element.send_keys(Keys.SHIFT, Keys.ENTER)


def _box_still_has_text(message_box) -> bool:
    try:
        return bool(message_box.text.strip())
    except StaleElementReferenceException:
        # Поле перерисовано после отправки — обычный признак успеха.
        return False

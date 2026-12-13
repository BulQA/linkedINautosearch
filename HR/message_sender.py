"""Отправка одного сообщения контакту первого круга через раздел «Сообщения»."""

import time
from urllib.parse import urlsplit

from selenium.common.exceptions import (
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from core.driver_utils import random_sleep
from vacancies.locators import candidate_list
from HR.outreach_models import Contact
from core.page_guard import ensure_not_blocked
from HR.outreach_config import MESSAGE_HISTORY_SELECTORS

ELEMENT_WAIT_SECONDS = 10
COMPOSE_URL = "https://www.linkedin.com/messaging/compose/"
RECIPIENT_INPUT = "main .msg-thread input.msg-connections-typeahead__search-field"
RECIPIENT_OPTIONS = "main .msg-thread .msg-connections-typeahead__search-result dt"
RECIPIENT_PILLS = ".msg-connections-typeahead__added-recipients .artdeco-pill__text"
FIRST_DEGREE_LABELS = {"1st", "1-й", "1-ый", "1-ლი", "1-ელ"}
SEND_ICON_SELECTOR = "svg#paper-plane-diagonal-outline-small"

BY_STRATEGIES = {"css": By.CSS_SELECTOR, "xpath": By.XPATH}

MESSAGE_BOX_DISCOVERY_SCRIPT = """
const root = arguments[0] || document;
const isVisible = (element) => {
    const rect = element.getBoundingClientRect();
    const style = window.getComputedStyle(element);
    return rect.width > 0 && rect.height > 0
        && style.display !== 'none' && style.visibility !== 'hidden';
};
const editorSelector = 'textarea, input[type="text"], input:not([type]), [contenteditable]';
const editors = Array.from(root.querySelectorAll(editorSelector)).filter((element) =>
    isVisible(element) && (element.isContentEditable || (
        element.matches('textarea, input') && !element.disabled && !element.readOnly
    ))
);
const formEditor = editors.find((element) =>
    element.closest('[id^="msg-form-"], form.msg-form')
);
if (formEditor) return formEditor;

const labelOf = (element) => [
    element.getAttribute('aria-label'),
    element.getAttribute('placeholder'),
    element.getAttribute('data-placeholder'),
].filter(Boolean).join(' ').toLowerCase();
const labeledEditor = editors.find((element) =>
    /напишите сообщение|write a message|type a message/.test(labelOf(element))
);
return labeledEditor || null;
"""


class MessageSendError(RuntimeError):
    """Сообщение не удалось отправить (кнопка/поле не найдены или текст не ушёл)."""


def send_message(driver, locators: dict, contact: Contact, text: str) -> bool:
    """Отправляет текст; возвращает False, если в открывшемся чате уже есть история."""
    dialog, message_box = _open_message_composer(driver, locators, contact)
    if _has_existing_conversation(driver, dialog):
        return False

    message_box.click()
    _type_text(message_box, text)
    random_sleep(0.8, 1.8)

    if not _wait_for_composer_text(message_box, text):
        raise MessageSendError(
            f"Текст не появился в поле ввода сообщения: {contact.profile_url}"
        )

    _click_send_button(driver, locators, message_box, root=dialog)

    if not _wait_for_sent_message(
        dialog, text, fallback_root=driver,
        dialog_selectors=candidate_list(locators, "message_dialog"),
    ):
        raise MessageSendError(
            f"LinkedIn не подтвердил появление отправленного текста в переписке: "
            f"{contact.profile_url}"
        )

    if _box_still_has_text(message_box):
        raise MessageSendError(f"Текст остался в поле ввода: {contact.profile_url}")

    return True


def has_existing_conversation(driver, locators: dict, contact: Contact) -> bool:
    """Открывает чат контакта и проверяет, есть ли в нём сообщения до нового ввода."""
    dialog, _message_box = _open_message_composer(driver, locators, contact)
    return _has_existing_conversation(driver, dialog)


def _open_message_composer(driver, locators: dict, contact: Contact):
    driver.get(COMPOSE_URL)
    ensure_not_blocked(driver)

    name = _normalize_name(contact.full_name)
    if not name:
        raise MessageSendError(f"Имя адресата не сохранено: {contact.profile_url}")

    wait = WebDriverWait(
        driver, ELEMENT_WAIT_SECONDS, ignored_exceptions=(StaleElementReferenceException,)
    )
    try:
        field = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, RECIPIENT_INPUT)))
        field.send_keys(contact.full_name.strip())
        wait.until(lambda browser: _select_recipient(browser, name))
        dialog = wait.until(lambda browser: _dialog_for_recipient(browser, locators, name))
    except TimeoutException as error:
        ensure_not_blocked(driver)
        raise MessageSendError(
            f"Не удалось выбрать контакт первого круга в разделе «Сообщения»: {contact.full_name}"
        ) from error

    ensure_not_blocked(driver)
    url = urlsplit(driver.current_url)
    if (
        url.scheme != "https"
        or url.hostname != "www.linkedin.com"
        or not url.path.startswith("/messaging/")
    ):
        raise MessageSendError(f"LinkedIn открыл страницу вне раздела «Сообщения»: {contact.profile_url}")
    return dialog, _wait_for(driver, locators, "message_box", root=dialog)


def _normalize_name(name: str) -> str:
    return " ".join(name.split()).casefold()


def _select_recipient(driver, name: str) -> bool:
    matches = []
    for label in driver.find_elements(By.CSS_SELECTOR, RECIPIENT_OPTIONS):
        if not label.is_displayed():
            continue
        displayed_name, _, degree = label.text.replace("·", "•").rpartition("•")
        if _normalize_name(displayed_name) == name and _normalize_name(degree) in FIRST_DEGREE_LABELS:
            matches.append(label)

    if len(matches) > 1:
        raise MessageSendError(f"Несколько контактов первого круга с именем {matches[0].text}")
    if not matches:
        return False

    matches[0].find_element(By.XPATH, "./ancestor::li[1]").click()
    return True


def _dialog_for_recipient(driver, locators: dict, name: str):
    for selector in candidate_list(locators, "message_dialog"):
        for dialog in driver.find_elements(By.CSS_SELECTOR, selector):
            if not dialog.is_displayed():
                continue
            recipients = [
                _normalize_name(pill.text)
                for pill in dialog.find_elements(By.CSS_SELECTOR, RECIPIENT_PILLS)
                if pill.is_displayed()
            ]
            if recipients == [name]:
                return dialog
    return None


def _has_existing_conversation(driver, dialog=None) -> bool:
    # Даём истории отрисоваться после появления composer.
    random_sleep(0.5, 1.0)
    for selector in MESSAGE_HISTORY_SELECTORS:
        try:
            search_root = dialog if dialog is not None else driver
            elements = search_root.find_elements(By.CSS_SELECTOR, selector)
            for element in elements:
                try:
                    has_content = bool((element.text or "").strip()) or bool(
                        element.find_elements(By.CSS_SELECTOR, "img, video, audio, a[href]")
                    )
                    if element.is_displayed() and has_content:
                        return True
                except WebDriverException:
                    continue
        except WebDriverException:
            continue
    return False


def _wait_for_composer_text(message_box, text: str, timeout: float = 3.0) -> bool:
    """Проверяет, что введённый текст появился в редакторе."""
    expected = " ".join(text.split())
    if not expected:
        return False

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            actual = " ".join(_composer_text(message_box).split())
            if expected in actual:
                return True
        except WebDriverException:
            pass
        time.sleep(0.2)
    return False


def _wait_for_sent_message(
    dialog, text: str, timeout: float = 10.0, fallback_root=None, dialog_selectors=()
) -> bool:
    """Подтверждает отправку по появлению текста в истории диалога."""
    expected = " ".join(text.split())
    if not expected:
        return False

    if dialog is None and fallback_root is None:
        return False

    search_root = dialog
    deadline = time.time() + timeout
    while time.time() < deadline:
        if search_root is None and fallback_root is not None:
            search_root = next((
                candidate
                for selector in dialog_selectors
                for candidate in fallback_root.find_elements(By.CSS_SELECTOR, selector)
                if candidate.is_displayed()
            ), None)
        if search_root is None:
            time.sleep(0.5)
            continue

        for selector in MESSAGE_HISTORY_SELECTORS:
            try:
                elements = search_root.find_elements(By.CSS_SELECTOR, selector)
            except StaleElementReferenceException:
                # После отправки LinkedIn может заменить диалог при переходе на его постоянный URL.
                search_root = None
                break
            except WebDriverException:
                continue

            for element in elements:
                try:
                    visible_text = " ".join((element.text or "").split())
                    if element.is_displayed() and expected in visible_text:
                        return True
                except WebDriverException:
                    continue
        time.sleep(0.5)
    return False


def _wait_for(driver, locators: dict, key: str, root=None):
    """Первый видимый элемент среди кандидатов локатора; иначе MessageSendError."""
    by = BY_STRATEGIES[locators.get(key, {}).get("by", "css")]
    selectors = candidate_list(locators, key)
    search_root = root if root is not None else driver
    deadline = time.time() + ELEMENT_WAIT_SECONDS

    while time.time() < deadline:
        try:
            for selector in selectors:
                for element in search_root.find_elements(by, selector):
                    if element.is_displayed():
                        return element

            if key == "message_box":
                element = _find_message_box_via_dom(driver, root)
                if element is not None and element.is_displayed():
                    return element
        except StaleElementReferenceException:
            pass
        time.sleep(0.5)

    selector_count = len(selectors)
    editor_details = _visible_editor_details(driver) if key == "message_box" else None
    editor_note = f"; видимые редакторы: {editor_details or 'не обнаружены'}" if key == "message_box" else ""
    raise MessageSendError(
        f"Элемент '{key}' не найден на странице {driver.current_url} "
        f"(проверено локаторов: {selector_count}{editor_note})"
    )


def _find_message_box_via_dom(driver, root=None):
    """Ищет текущий редактор по accessible label через Selenium execute_script."""
    try:
        return driver.execute_script(MESSAGE_BOX_DISCOVERY_SCRIPT, root)
    except WebDriverException:
        return None


def _visible_editor_details(driver):
    """Возвращает безопасные DOM-атрибуты видимых редакторов для диагностики."""
    try:
        return driver.execute_script("""
            const visible = (element) => {
                const rect = element.getBoundingClientRect();
                const style = window.getComputedStyle(element);
                return rect.width > 0 && rect.height > 0
                    && style.display !== 'none' && style.visibility !== 'hidden';
            };
            return Array.from(document.querySelectorAll(
                'textarea, input, [role="textbox"], [contenteditable="true"]'
            )).filter(visible).slice(0, 12).map((element) => ({
                tag: element.tagName,
                id: element.id || '',
                class: typeof element.className === 'string' ? element.className : '',
                role: element.getAttribute('role') || '',
                ariaLabel: element.getAttribute('aria-label') || '',
                placeholder: element.getAttribute('placeholder') || '',
                contenteditable: element.getAttribute('contenteditable') || '',
            }));
        """)
    except WebDriverException:
        return []


def _click(driver, element) -> None:
    driver.execute_script("arguments[0].click();", element)


def _click_send_button(driver, locators: dict, message_box, root=None) -> None:
    """Ждёт активации кнопки, ищет её по SVG при необходимости, затем использует Enter как запасной путь."""
    try:
        button = _wait_for_enabled_send_button(driver, locators, root=root)
        _click(driver, button)
        return
    except (MessageSendError, WebDriverException):
        # У кнопки может измениться класс или она может остаться disabled.
        # В таком случае Enter отправит сообщение из активного поля.
        try:
            message_box.send_keys(Keys.ENTER)
            return
        except WebDriverException as error:
            raise MessageSendError("Не удалось отправить сообщение кнопкой или клавишей Enter") from error


def _wait_for_enabled_send_button(driver, locators: dict, root=None):
    """Ждёт видимую и активную кнопку отправки, включая fallback по SVG-иконке."""
    deadline = time.time() + ELEMENT_WAIT_SECONDS
    search_root = root if root is not None else driver
    while time.time() < deadline:
        try:
            by = BY_STRATEGIES[locators.get("message_send", {}).get("by", "css")]
            for selector in candidate_list(locators, "message_send"):
                for button in search_root.find_elements(by, selector):
                    if button.is_displayed() and button.is_enabled():
                        return button

            # LinkedIn иногда меняет классы кнопки, сохраняя SVG-иконку.
            icons = search_root.find_elements(By.CSS_SELECTOR, SEND_ICON_SELECTOR)
            for icon in icons:
                try:
                    button = icon.find_element(By.XPATH, "./ancestor::button[1]")
                    if button.is_displayed() and button.is_enabled():
                        return button
                except WebDriverException:
                    continue
        except WebDriverException:
            # Иконка может быть перерисована React между поиском и проверкой.
            pass

        time.sleep(0.5)

    raise MessageSendError(f"Кнопка отправки не стала активной: {driver.current_url}")


def _type_text(element, text: str) -> None:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    for index, line in enumerate(lines):
        if line:
            # Отправляем строку одним вызовом: посимвольные команды могут
            # терять фокус при перерисовке contenteditable в LinkedIn.
            element.send_keys(line)

        if index < len(lines) - 1:
            element.send_keys(Keys.SHIFT, Keys.ENTER)


def _box_still_has_text(message_box) -> bool:
    try:
        return bool(_composer_text(message_box).strip())
    except StaleElementReferenceException:
        # Поле перерисовано после отправки — обычный признак успеха.
        return False


def _composer_text(message_box) -> str:
    if message_box.tag_name in ("textarea", "input"):
        return message_box.get_property("value") or ""
    return message_box.text or ""

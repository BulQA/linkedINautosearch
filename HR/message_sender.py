"""Отправка одного сообщения контакту первого круга через раздел «Сообщения»."""

import re
import time
import unicodedata
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit

from selenium.common.exceptions import (
    ElementNotInteractableException,
    ElementClickInterceptedException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from core.browser_tab import PlaywrightTab
from core.console import log
from core.driver_utils import random_sleep
from vacancies.locators import candidate_list
from HR.outreach_models import Contact
from core.page_guard import ensure_not_blocked
from HR.outreach_config import MESSAGE_HISTORY_SELECTORS

ELEMENT_WAIT_SECONDS = 10
HISTORY_SETTLE_SECONDS = 1.5
COMPOSE_URL = "https://www.linkedin.com/messaging/compose/"
RECIPIENT_INPUT = (
    "main input.msg-connections-typeahead__search-field, "
    "main .msg-connections-typeahead input[role='combobox']"
)
RECIPIENT_OPTIONS = (
    "main .msg-connections-typeahead__search-result dt, "
    "main .msg-connections-typeahead__search-result:not(:has(dt)), "
    "main .msg-connections-typeahead [role='option']:not(:has(dt, .msg-connections-typeahead__search-result))"
)
# В том же блоке есть кнопка «+» для рекомендаций. Учитываем только плашки.
RECIPIENT_PILLS = (
    ":is(.msg-connections-typeahead, .msg-connections-typeahead__added-recipients) "
    ":is(.artdeco-pill__text, .artdeco-pill:not(:has(.artdeco-pill__text)), "
    ".msg-connections-typeahead__added-recipient:not(:has(.artdeco-pill, .artdeco-pill__text)))"
)
PROFILE_LINKS = (
    "a[href*='/in/']:not(.msg-connections-typeahead__search-result *, [role='option'] *, "
    ".msg-s-message-list__event *, .msg-s-event-listitem *, .msg-s-message-group *)"
)
HISTORY_LOADING = "[aria-busy='true'], [role='progressbar'], .artdeco-loader"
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


class ConversationCheckError(MessageSendError):
    """Не удалось подтвердить получателя или проверить историю до ввода текста."""


@contextmanager
def _explicit_waits(driver):
    if isinstance(driver, PlaywrightTab):
        yield
        return
    # Иначе каждый отсутствующий селектор истории блокирует опрос ещё на 2 секунды.
    previous = driver.timeouts.implicit_wait
    driver.implicitly_wait(0)
    try:
        yield
    finally:
        driver.implicitly_wait(previous)


def send_message(driver, locators: dict, contact: Contact, text: str) -> bool:
    """Отправляет текст; возвращает False, если в открывшемся чате уже есть история."""
    with _explicit_waits(driver):
        try:
            dialog, message_box = _open_message_composer(driver, locators, contact)
            if _has_existing_conversation(driver, dialog, contact):
                return False
        except MessageSendError as error:
            raise ConversationCheckError(str(error)) from error

    log(f"Ввожу сообщение в проверенном диалоге — {contact.full_name}.")
    message_box.click()
    _type_text(message_box, text)
    random_sleep(0.8, 1.8)

    if not _wait_for_composer_text(message_box, text):
        raise MessageSendError(
            f"Текст не появился в поле ввода сообщения: {contact.profile_url}"
        )

    log(f"Повторно проверяю получателя перед отправкой — {contact.full_name}.")
    _confirm_recipient(dialog, contact)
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
    with _explicit_waits(driver):
        dialog, _message_box = _open_message_composer(driver, locators, contact)
        return _has_existing_conversation(driver, dialog, contact)


def _open_message_composer(driver, locators: dict, contact: Contact):
    name = _normalize_name(contact.full_name)
    if not name:
        raise MessageSendError(f"Имя адресата не сохранено: {contact.profile_url}")

    wait = WebDriverWait(
        driver, ELEMENT_WAIT_SECONDS, ignored_exceptions=(StaleElementReferenceException,)
    )
    stage = "открытие формы нового сообщения"
    log(f"1/6 Открываю форму нового сообщения для {contact.full_name}.")
    try:
        driver.get(COMPOSE_URL)
        _check_messaging_url(driver, contact)
        stage = "поиск поля получателя"
        log("2/6 Ищу поле получателя.")
        field = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, RECIPIENT_INPUT)))
        stage = "ввод имени"
        field.clear()
        field.send_keys(contact.full_name.strip())
        stage = "поиск точного совпадения среди контактов первого круга"
        log(f"3/6 Введено имя «{contact.full_name}». Жду результаты первого круга.")
        wait.until(lambda browser: _select_recipient(browser, name, contact.profile_url))
        stage = "подтверждение адресата после выбора"
        log("4/6 Результат выбран. Проверяю адресата в открытом диалоге.")
        dialog = wait.until(lambda browser: _dialog_for_recipient(browser, locators, contact))
        _check_messaging_url(driver, contact)
        stage = "поиск редактора сообщения"
        log(f"5/6 Адресат подтверждён — {contact.full_name}. Ищу редактор сообщения.")
        editor = _wait_for(driver, locators, "message_box", root=dialog)
        log("Редактор найден в диалоге выбранного контакта.")
        return dialog, editor
    except TimeoutException as error:
        ensure_not_blocked(driver)
        reason = f"Таймаут на этапе «{stage}» для {contact.full_name}."
        log(reason)
        raise MessageSendError(reason) from error
    except (ElementNotInteractableException, ElementClickInterceptedException,
            StaleElementReferenceException) as error:
        ensure_not_blocked(driver)
        reason = f"Ошибка на этапе «{stage}» для {contact.full_name}: {type(error).__name__}."
        log(reason)
        raise MessageSendError(reason) from error
    except MessageSendError as error:
        log(f"Этап «{stage}» не пройден: {error}")
        raise


def _check_messaging_url(driver, contact):
    ensure_not_blocked(driver)
    url = urlsplit(driver.current_url)
    origin = urlsplit(COMPOSE_URL)
    if (
        (url.scheme, url.netloc) != (origin.scheme, origin.netloc)
        or not url.path.startswith("/messaging/")
    ):
        raise MessageSendError(f"LinkedIn открыл страницу вне раздела «Сообщения»: {contact.profile_url}")


def _normalize_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", name)
    text = re.sub(r"[\u200b\u200e\u200f\ufeff]", "", text)
    return " ".join(text.split()).casefold()


def _same_profile(href, expected):
    url = urlsplit(href or "")
    if url.hostname not in ("www.linkedin.com", "linkedin.com") or not url.path.startswith("/in/"):
        return False
    return unquote(url.path).rstrip("/").casefold() == unquote(urlsplit(expected).path).rstrip("/").casefold()


def _first_degree_name(text):
    # Имя и степень могут быть в разных строках. После степени бывает должность.
    text = re.sub("[‐‑–−]", "-", _normalize_name(text))
    match = re.match(r"^(.+?)(?:\s*[•·]\s*|\s+)(1(?:st|-\w+))(?=\s|$)", text)
    if match and match[2] in FIRST_DEGREE_LABELS:
        return match[1].strip()
    return None


def _select_recipient(driver, name: str, profile_url="") -> bool:
    matches = []
    for label in driver.find_elements(By.CSS_SELECTOR, RECIPIENT_OPTIONS):
        if not label.is_displayed():
            continue
        if _first_degree_name(label.text) == name:
            matches.append(label)

    if len(matches) > 1:
        raise MessageSendError(f"Несколько контактов первого круга с именем {matches[0].text}")
    if not matches:
        return False

    row = matches[0].find_element(By.XPATH, "./ancestor-or-self::*[self::li or @role='option'][1]")
    if profile_url:
        for link in row.find_elements(By.CSS_SELECTOR, "a[href*='/in/']"):
            if not _same_profile(link.get_attribute("href"), profile_url):
                raise MessageSendError("Ссылка в результатах поиска ведёт на другой профиль.")
    log(f"Найден один контакт первого круга «{name}». Нажимаю на результат.")
    row.click()
    return True


def _recipient_evidence(dialog, contact):
    """Учитываем только выбранных получателей и карточку внутри текущего диалога."""
    name = _normalize_name(contact.full_name)
    recipients = []
    matching_card = False
    for element in dialog.find_elements(By.CSS_SELECTOR, f"{RECIPIENT_PILLS}, {PROFILE_LINKS}"):
        if not element.is_displayed():
            continue
        if element.tag_name == "a":
            href = element.get_attribute("href")
            if not _same_profile(href, contact.profile_url):
                raise MessageSendError(f"В диалоге открыт другой профиль, ожидался {contact.full_name}.")
            text = element.text
            if _normalize_name(text) == name or _first_degree_name(text) == name:
                matching_card = True
        else:
            text = element.text or element.get_attribute("aria-label") or ""
            text = re.sub(r"^(?:удалить|remove)\s+", "", _normalize_name(text))
            recipients.append(text.rstrip(" ×✕"))

    if len(recipients) > 1:
        raise MessageSendError("В диалоге выбрано несколько получателей.")
    if recipients and recipients != [name]:
        raise MessageSendError(f"На плашке «{recipients[0]}», ожидался получатель «{contact.full_name}».")
    if recipients:
        return "плашка получателя"
    if matching_card:
        return "имя и ссылка в карточке профиля"
    return None


def _dialog_for_recipient(driver, locators: dict, contact: Contact):
    selectors = candidate_list(locators, "message_dialog")
    selectors.append("main .msg-convo-wrapper:not(:has(.msg-thread))")
    for selector in selectors:
        for dialog in driver.find_elements(By.CSS_SELECTOR, selector):
            if dialog.is_displayed():
                evidence = _recipient_evidence(dialog, contact)
                if evidence:
                    log(f"Подтверждение адресата — {evidence}.")
                    return dialog
    return None


def _confirm_recipient(dialog, contact):
    try:
        if not dialog.is_displayed() or not _recipient_evidence(dialog, contact):
            raise MessageSendError(f"Не удаётся повторно подтвердить адресата {contact.full_name}.")
    except WebDriverException as error:
        raise MessageSendError("Диалог изменился при повторной проверке получателя.") from error


def _history_present(root) -> bool:
    for selector in MESSAGE_HISTORY_SELECTORS:
        for element in root.find_elements(By.CSS_SELECTOR, selector):
            if element.is_displayed() and (
                (element.text or "").strip()
                or element.find_elements(By.CSS_SELECTOR, "img, video, audio, a[href]")
            ):
                return True
    return False


def _history_loading(dialog) -> bool:
    # До первого сообщения контейнер с aria-busy может иметь нулевую высоту.
    if dialog.get_dom_attribute("aria-busy") == "true":
        return True
    return any(
        el.get_dom_attribute("aria-busy") == "true" or el.is_displayed()
        for el in dialog.find_elements(By.CSS_SELECTOR, HISTORY_LOADING)
    )


def _has_existing_conversation(driver, dialog=None, contact=None) -> bool:
    root = dialog if dialog is not None else driver
    if contact is None:
        return _history_present(root)

    log(f"6/6 Проверяю историю переписки с {contact.full_name}.")
    empty_since = None
    loading = False

    def read_history(browser):
        nonlocal empty_since, loading
        ensure_not_blocked(browser)
        if _history_loading(root):
            if not loading:
                log("История ещё загружается. Жду завершения загрузки.")
            loading = True
            empty_since = None
            return False
        loading = False
        if _history_present(root):
            return "history"
        if empty_since is None:
            empty_since = time.monotonic()
            log("Сообщений пока нет. Повторно проверяю после отрисовки диалога.")
        if time.monotonic() - empty_since >= HISTORY_SETTLE_SECONDS:
            return "empty"
        return False

    try:
        result = WebDriverWait(driver, ELEMENT_WAIT_SECONDS, poll_frequency=0.25).until(read_history)
        _confirm_recipient(dialog, contact)
    except MessageSendError as error:
        log(f"Проверка истории прервана: {error}")
        raise
    except WebDriverException as error:
        ensure_not_blocked(driver)
        reason = f"Не удалось прочитать историю {contact.full_name}: {type(error).__name__}."
        log(reason)
        raise MessageSendError(reason) from error
    if result == "history":
        log(f"Переписка с {contact.full_name} уже есть. Пропускаю контакт.")
        return True
    log(f"Диалог с {contact.full_name} проверен. Предыдущих сообщений нет.")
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
    """Ищет текущий редактор по accessible label."""
    try:
        if isinstance(driver, PlaywrightTab):
            return driver.find_editor(MESSAGE_BOX_DISCOVERY_SCRIPT, root)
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

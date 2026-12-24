"""Переход из профиля знакомого в его сеть и отправка из проверенной карточки."""

import json
import re
from dataclasses import dataclass
from threading import Event
from urllib.parse import parse_qsl, urlsplit

from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from core.browser_tab import PlaywrightTab
from core.page_guard import ensure_not_blocked
from HR.invitations.cards import READ_PAGE, Card, Member, clean, parse_card, profile_url
from HR.outreach_models import Contact


CONNECTIONS_XPATH = (
    "/html/body/div[1]/div[1]/div[2]/div[2]/div/main/div/div/section/div/div/div[2]"
    "/div/div/section/div/div/div[2]/div[2]/a/p"
)
WAIT_SECONDS = 10
CONTACT_COUNT = re.compile(r"\d\+?\s*(?:контакт|связ|connection)", re.I)
SEND_WITHOUT_NOTE = {
    "send without a note", "send without note", "отправить без сообщения",
    "отправить без заметки", "отправить без примечания", "отправить без записки",
    "отправить без сопроводительного сообщения", "отправить без добавления заметки",
}


class InvitationLimitError(RuntimeError):
    """LinkedIn ограничил отправку приглашений."""


class SearchError(RuntimeError):
    """Страницу контактов не удалось надёжно прочитать."""


class RecipientError(SearchError):
    """Ошибка конкретного приглашения, после которой можно проверить другого HR."""


class ResultsUnavailable(SearchError):
    """Сеть та же, но сейчас нельзя проверить карточки на странице."""


class NextPageTimeout(SearchError):
    """Сеть подтверждена, но следующая страница не загрузилась."""


@dataclass(frozen=True)
class Page:
    url: str
    cards: list[Card]
    next_button: object | None
    dialog: dict | None
    alerts: str

    @property
    def result_ids(self):
        return [card.member.result_id or card.member.member_id for card in self.cards]


def _wait(driver):
    return WebDriverWait(
        driver, WAIT_SECONDS, poll_frequency=0.3, ignored_exceptions=(StaleElementReferenceException,),
    )


def _click(driver, element):
    # Один вызов на проверенном элементе. Не повторяем клик при потере фокуса окна.
    if isinstance(driver, PlaywrightTab):
        return element.click()
    driver.execute_script("arguments[0].click()", element)


def network_id(url: str) -> str:
    """Общая выдача людей не доказывает, что открыты контакты выбранного HR."""
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in ("www.linkedin.com", "linkedin.com")
            or parts.path.rstrip("/") != "/search/results/people"):
        return ""
    filters = [
        value for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() in {"connectionof", "connectionsof", "facetconnectionof"}
    ]
    if len(filters) != 1:
        return ""

    # LinkedIn меняет connectionOf с ["ID"] на "ID" при переходе «Далее».
    value = filters[0]
    if value.startswith(("[", '"')):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return ""
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return ""
    return value


def _connections_link(driver):
    ensure_not_blocked(driver)
    for label in driver.find_elements(By.XPATH, CONNECTIONS_XPATH):
        link = label.find_element(By.XPATH, "./parent::a")
        href = link.get_attribute("href") or ""
        scope = network_id(href)
        # У ссылки с клиентской навигацией адрес может появиться только после клика.
        counter = CONTACT_COUNT.search(label.text)
        if label.is_displayed() and (scope or (counter and (not href or href.endswith("#")))):
            return label, scope
    # При сдвиге контейнеров находим ссылку по фильтру сети и подписи счётчика.
    for link in driver.find_elements(By.CSS_SELECTOR, "main a[href*='/search/results/people']"):
        scope = network_id(link.get_attribute("href") or "")
        if scope and link.is_displayed() and CONTACT_COUNT.search(link.text):
            return link, scope
    return None


def open_network(driver, source: Contact) -> Page | None:
    url = profile_url(source.profile_url)
    if not url:
        return None
    driver.get(url)
    ensure_not_blocked(driver)
    if profile_url(driver.current_url).casefold() != url.casefold():
        return None
    try:
        label, scope = _wait(driver).until(_connections_link)
    except TimeoutException:
        return None
    _click(driver, label)
    if not scope:
        def opened_network(browser):
            ensure_not_blocked(browser)
            return network_id(browser.current_url)

        try:
            scope = _wait(driver).until(opened_network)
        except TimeoutException:
            return None
    return read_results(driver, scope)


def _read_page(driver, scope: str, *, check_delivery=False) -> Page | None:
    ensure_not_blocked(driver)
    url = driver.current_url
    if not scope or network_id(url) != scope:
        return None
    raw = driver.read_controls(READ_PAGE) if isinstance(driver, PlaywrightTab) else driver.execute_script(READ_PAGE)
    dialog = raw["dialog"]
    alerts = "\n".join(clean(line).casefold() for line in raw["alerts"].splitlines())
    notice = clean(alerts + " " + (dialog["text"].casefold() if dialog else ""))
    if any(marker in notice for marker in (
        "invitation limit", "weekly limit", "out of invitations", "лимит приглашений",
        "лимит на отправку", "ограничение на отправку", "недельного лимита",
    )):
        raise InvitationLimitError
    if raw["empty"]:
        return Page(url, [], None, dialog, alerts)
    cards = [card for row in raw["rows"] if (card := parse_card(row))]
    if cards or dialog or (check_delivery and alerts):
        return Page(url, cards, raw["next"], dialog, alerts)
    return None


def read_results(driver, scope: str, previous: Page | None = None) -> Page:
    def loaded(browser, *, allow_partial=False):
        page = _read_page(browser, scope)
        if not page or page.dialog:
            return page
        if previous and (page.url == previous.url or page.result_ids == previous.result_ids):
            return None
        if not allow_partial and any(card.actions_loading for card in page.cards):
            return None
        return page

    try:
        page = _wait(driver).until(loaded)
    except TimeoutException as error:
        ensure_not_blocked(driver)
        owner = network_id(driver.current_url)
        if not owner:
            raise SearchError("Не удалось подтвердить фильтр контактов в адресе страницы LinkedIn.") from error
        if owner != scope:
            raise SearchError("LinkedIn открыл список контактов другого человека.") from error
        # У части людей кнопок может не быть. Заново читаем только текущую выдачу.
        page = loaded(driver, allow_partial=True)
        if not page:
            if previous:
                raise NextPageTimeout("Не удалось загрузить следующую страницу контактов.") from error
            raise ResultsUnavailable("Не удалось прочитать карточки в списке контактов HR.") from error
    if page.dialog:
        raise ResultsUnavailable("LinkedIn открыл дополнительное окно. Проверьте его вручную.")
    return page


def next_page(driver, page: Page) -> Page:
    ensure_not_blocked(driver)
    _click(driver, page.next_button)
    return read_results(driver, network_id(page.url), previous=page)


def connect_button(page: Page, member: Member):
    matches = [c for c in page.cards if c.member.member_id == member.member_id]
    if len(matches) != 1 or matches[0].member != member:
        return None
    return matches[0].connect


def _pending(card: Card, member: Member) -> bool:
    if not card.pending or card.member.contact.full_name != member.contact.full_name:
        return False
    if card.member.member_id == member.member_id:
        return True
    # При смене Connect на Pending LinkedIn может убрать числовой ID с кнопки.
    return bool(member.result_id and member.result_id == card.member.member_id)


def _no_note_button(dialog: dict, member: Member):
    """Проверяем адресата именно в тексте окна, без подписей кнопок и карточек за ним."""
    if dialog.get("ambiguous"):
        raise RecipientError("LinkedIn открыл несколько окон. Не удалось выбрать приглашение.")
    body = clean(dialog["text"]).casefold()
    for action in reversed(dialog["buttons"]):
        body = body.removesuffix(clean(action["text"]).casefold()).rstrip()
    name = clean(member.contact.full_name).casefold()
    recipient = re.search(
        r"(?:приглашение (?:участнику|участнице|пользователю|для)|invitation (?:to|for)) (.+)", body,
    )
    if not name or not recipient or not re.match(rf"{re.escape(name)}(?=$|[,.!?…]| by adding\b)", recipient[1]):
        raise RecipientError("Не удалось сверить имя получателя в окне приглашения LinkedIn.")
    matches = [
        b for b in dialog["buttons"]
        if clean(b["text"] or b.get("label", "")).casefold() in SEND_WITHOUT_NOTE
    ]
    if len(matches) != 1 or matches[0]["element"] is None:
        raise RecipientError("Не удалось выбрать кнопку «Отправить без заметки» в окне LinkedIn.")
    return matches[0]["element"]


def _sent_notice(alerts: str, member: Member) -> bool:
    name = re.escape(clean(member.contact.full_name).casefold())
    recipient = r"(?:(?:участнику|участнице|пользователю) )?"
    return bool(re.search(
        rf"(?:приглашение (?:было )?отправлено {recipient}{name}|"
        rf"приглашение {recipient}{name} (?:было )?отправлено|"
        rf"invitation (?:was )?sent to {name}|invitation to {name} has been sent)(?=$|[.!…,\n])",
        alerts,
    ))


def _delivered(before: Page, after: Page, member: Member) -> bool:
    return any(_pending(c, member) for c in after.cards) or (
        _sent_notice(after.alerts, member) and not _sent_notice(before.alerts, member)
    )


def recheck_invitation(driver, page: Page, member: Member) -> bool:
    """Один раз перечитываем выдачу, не повторяя ни один клик."""
    scope = network_id(page.url)
    ensure_not_blocked(driver)
    if not scope or network_id(driver.current_url) != scope:
        raise SearchError("Сеть контактов изменилась во время отправки приглашения.")
    driver.get(page.url)
    refreshed = read_results(driver, scope)
    return _delivered(page, refreshed, member)


def send_invitation(driver, page: Page, member: Member, button, *, stop: Event | None = None) -> bool:
    """Отдельно ждём появления окна и результата. Каждый клик возможен только один раз."""
    scope = network_id(page.url)
    ensure_not_blocked(driver)
    if not scope or driver.current_url != page.url or page.dialog:
        raise SearchError("Список контактов изменился. Запустите поиск заново.")
    _click(driver, button)
    dialog_error = None

    def result(browser, *, submitted=False):
        nonlocal dialog_error
        updated = _read_page(browser, scope, check_delivery=True)
        if updated is None:
            return False
        if updated.dialog:
            if submitted:
                return False
            try:
                return _no_note_button(updated.dialog, member)
            except RecipientError as error:
                # Подпись и кнопки могут отрисоваться позже самого окна.
                dialog_error = error
                return False
        return _delivered(page, updated, member)

    try:
        outcome = _wait(driver).until(result)
    except TimeoutException as error:
        if dialog_error:
            raise dialog_error from error
        raise RecipientError(
            "После нажатия «Установить контакт» не обнаружено ни окна приглашения, ни подтверждения отправки."
        ) from error
    if outcome is True:
        return True

    ensure_not_blocked(driver)
    if network_id(driver.current_url) != scope:
        raise SearchError("Сеть контактов изменилась перед подтверждением приглашения.")
    if stop is not None and stop.is_set():
        raise SearchError("Отправка остановлена до подтверждения приглашения в LinkedIn.")
    _click(driver, outcome)
    try:
        return _wait(driver).until(lambda browser: result(browser, submitted=True))
    except TimeoutException as error:
        raise RecipientError("После нажатия «Отправить без заметки» LinkedIn не подтвердил отправку.") from error

"""Сбор списка контактов (1-й круг) со страницы «Мои контакты» LinkedIn."""

import re

from selenium.webdriver.common.by import By

from core.driver_utils import random_sleep
from HR.outreach_config import (
    CONNECTIONS_URL,
    MAX_SCROLL_ROUNDS,
    STAGNANT_ROUNDS_TO_STOP,
)
from HR.outreach_models import Contact, normalize_profile_url
from core.page_guard import ensure_not_blocked

PROFILE_LINKS_SELECTOR = "main a[href*='/in/']"

# Не опираемся на CSS-классы карточек (LinkedIn их часто меняет): берём ссылки
# на профили и текст ближайшего контейнера. Имя — первая строка, заголовок — вторая.
EXTRACT_CARDS_JS = """
const seen = new Set();
const cards = [];
for (const anchor of document.querySelectorAll(arguments[0])) {
    const url = anchor.href.split('?')[0];
    if (seen.has(url)) continue;
    seen.add(url);
    const card = anchor.closest('li') || anchor.parentElement.parentElement;
    cards.push({url: url, lines: (card.innerText || '').split('\\n')});
}
return cards;
"""

SCROLL_TO_LAST_LINK_JS = """
const links = document.querySelectorAll(arguments[0]);
if (links.length) links[links.length - 1].scrollIntoView({block: 'end'});
"""

COUNT_LINKS_JS = "return document.querySelectorAll(arguments[0]).length;"

SHOW_MORE_XPATH = (
    "//main//button[contains(., 'Show more') or contains(., 'Показать')]"
)

UI_NOISE = re.compile(
    r"^(connected\b|message$|сообщение$|подключен|remove connection|[•·]|\d+(st|nd|rd|th)$)",
    re.IGNORECASE,
)


def contact_from_card(url: str, lines: list):
    """Превращает строки карточки в Contact; None, если имя найти не удалось."""
    meaningful = [
        line.strip() for line in lines
        if line.strip() and not UI_NOISE.match(line.strip())
    ]

    if not meaningful:
        return None

    headline = meaningful[1] if len(meaningful) > 1 else ""
    return Contact(
        full_name=meaningful[0],
        profile_url=normalize_profile_url(url),
        headline=headline,
    )


def collect_connections(driver, stop_event=None) -> list:
    driver.get(CONNECTIONS_URL)
    random_sleep(3.0, 5.0, stop_event)
    ensure_not_blocked(driver)

    _scroll_until_list_is_exhausted(driver, stop_event)
    if stop_event and stop_event.is_set():
        return []
    ensure_not_blocked(driver)

    raw_cards = driver.execute_script(EXTRACT_CARDS_JS, PROFILE_LINKS_SELECTOR)
    contacts = (contact_from_card(card["url"], card["lines"]) for card in raw_cards)
    return [contact for contact in contacts if contact]


def _scroll_until_list_is_exhausted(driver, stop_event=None) -> None:
    previous_count = 0
    stagnant_rounds = 0

    for _ in range(MAX_SCROLL_ROUNDS):
        if stop_event and stop_event.is_set():
            return
        ensure_not_blocked(driver)
        driver.execute_script(SCROLL_TO_LAST_LINK_JS, PROFILE_LINKS_SELECTOR)
        random_sleep(1.5, 3.0, stop_event)
        if stop_event and stop_event.is_set():
            return
        _click_show_more_if_present(driver, stop_event)

        count = driver.execute_script(COUNT_LINKS_JS, PROFILE_LINKS_SELECTOR)
        stagnant_rounds = stagnant_rounds + 1 if count == previous_count else 0

        if stagnant_rounds >= STAGNANT_ROUNDS_TO_STOP:
            return

        previous_count = count


def _click_show_more_if_present(driver, stop_event) -> None:
    for button in driver.find_elements(By.XPATH, SHOW_MORE_XPATH):
        if button.is_displayed():
            driver.execute_script("arguments[0].click();", button)
            random_sleep(1.0, 2.0, stop_event)
            return

"""Разбор карточки человека отдельно от блока общих контактов."""

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from HR.outreach_models import Contact


DEGREE = re.compile(r"(?:^|\s|[•·])([123])(?:st|nd|rd|-[йя]|-ой|-ый|-е|-ლი)\+?$", re.I)
MEMBER_ID = re.compile(r"urn:li:member:(\d+)(?:_|$)")
CONNECT = {"connect", "установить контакт", "добавить в контакты"}
PENDING = {
    "pending", "в ожидании", "ожидает", "на рассмотрении", "запрос отправлен",
    "приглашение отправлено", "ожидает подтверждения", "ожидает ответа", "ожидание",
    "запрос на рассмотрении", "в ожидании ответа", "ожидание ответа", "invitation sent",
}


@dataclass(frozen=True)
class Member:
    member_id: str
    contact: Contact
    result_id: str = ""


@dataclass(frozen=True)
class Card:
    member: Member
    degree: int
    connect: object | None
    pending: bool
    actions_loading: bool = False


def profile_url(href: str) -> str:
    url = urlsplit(href)
    if url.scheme != "https" or url.netloc not in ("www.linkedin.com", "linkedin.com"):
        return ""
    match = re.fullmatch(r"/in/([\w-]+)/?", unquote(url.path))
    return "https://www.linkedin.com/in/" + quote(match[1]) if match else ""


def clean(text: str) -> str:
    text = re.sub(r"[\u200b\u200e\u200f\ufeff]", "", text)
    return " ".join(re.sub("[‐‑–−]", "-", text).split())


def _is_connect(button: dict, name: str) -> bool:
    label = clean(button["label"]).casefold()
    key = button["key"]
    if key and "urn:li:member:" in key and not key.endswith("_connect"):
        return False
    if label and label not in CONNECT and label not in (
        f"пригласить участника {name} установить контакт",
        f"пригласить участницу {name} установить контакт",
        f"invite {name} to connect", f"connect with {name}",
    ):
        return False
    return clean(button["text"]).casefold() in CONNECT and button["element"] is not None


def parse_card(row: dict) -> Card | None:
    title = clean(row["title"])
    degree = DEGREE.search(title)
    if not degree:
        return None
    name = title[:degree.start()].rstrip(" •·")
    if not name or name.casefold() in {"linkedin member", "участник linkedin"}:
        return None
    url = profile_url(row["url"])
    buttons = row["buttons"]
    ids = {m[1] for b in buttons if (m := MEMBER_ID.search(b["key"]))}
    if len(ids) > 1:
        return None
    # В новой выдаче имя — span[role=link] без href. ID берём у кнопки,
    # а при смене кнопки сверяем также контейнер SearchResults.
    member_id = next(iter(ids), "") or row["resultId"] or url
    if not member_id:
        return None
    contact = Contact(name, url, clean(row["headline"]), clean(row["location"]))
    member = Member(member_id, contact, row["resultId"])
    pending = clean(row.get("actionText", "")).casefold() in PENDING or any(
        clean(b["text"] or b["label"]).casefold() in PENDING or b["key"].endswith("_pending")
        or clean(b["label"]).casefold().startswith((
            "withdraw invitation", "отозвать приглашение", "отозвать запрос",
        ))
        for b in buttons
    )
    actions = [b["element"] for b in buttons if _is_connect(b, name.casefold())]
    connect = actions[0] if degree[1] == "2" and len(actions) == 1 and not pending else None
    # LinkedIn сначала показывает имя и должность, позже заполняет блок действий.
    loading = degree[1] == "2" and bool(row["resultId"]) and not buttons and not row.get("actionText")
    return Card(member, int(degree[1]), connect, pending, actions_loading=loading)


# Узел с должностью лежит рядом с именем. Текст блока общих контактов
# ниже по дереву нельзя использовать ни как имя, ни как признак HR.
READ_PAGE = r"""
const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
const text = el => el?.innerText?.trim() || '';
const elements = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
const buttonSelector = 'button, [role="button"], input[type="submit"], input[type="button"]';
const buttonText = el => el.matches('input') ? el.value : text(el);
const buttons = root => elements(root, buttonSelector)
    .filter(el => !el.closest('[aria-hidden="true"]') && !el.parentElement?.closest('button'))
    .map(el => ({
        text: buttonText(el), key: el.getAttribute('componentkey') || '', label: el.getAttribute('aria-label') || '',
        element: el.matches(':disabled') || el.closest('[aria-disabled="true"], [inert]') ? null : el
    }));
const main = document.querySelector('main, [role="main"]');
// Окно artdeco и уведомления LinkedIn могут находиться в открытом Shadow DOM.
// Карточки при этом остаются в main. Ищем окна во всех корнях, чтобы не
// подтверждать приглашение, если поверх него открыто ещё одно окно.
const roots = [document];
for (const root of roots) {
    for (const host of root.querySelectorAll('*')) {
        if (host.shadowRoot && !host.closest('[aria-hidden="true"], [inert]')) roots.push(host.shadowRoot);
    }
}
const overlays = selector => roots.flatMap(root => elements(root, selector))
    .filter(el => !el.closest('[aria-hidden="true"], [inert]'));
const alerts = overlays(
    '[role="alert"], [role="status"], .artdeco-toast-item, [aria-live="polite"], [aria-live="assertive"]'
).map(el => text(el).replace(/\s+/g, ' '));
const modalSelector = '[role="dialog"], [role="alertdialog"], [aria-modal="true"], dialog[open], .artdeco-modal';
const modals = overlays(modalSelector);
// В некоторых вариантах окна нет role. Берём только локальный блок с заголовком
// приглашения и кнопками, никогда не поднимаемся до всей выдачи.
const noteTitle = /(?:добавить заметку в приглашение|add a note to your invitation)\s*\?/i;
for (const action of overlays(buttonSelector)) {
    const label = buttonText(action) || action.getAttribute('aria-label') || '';
    if (!/^(отправить\s+без|send\s+without)\s+/i.test(label) || action.closest(modalSelector)) continue;
    for (let box = action.parentElement; box && box !== document.body && box !== main; box = box.parentElement) {
        if (box.querySelector('main, [role="main"], .entity-result, [componentkey^="SearchResultsACo"], [id^="SearchResultsACo"]')) break;
        if (!noteTitle.test(text(box).replace(/\s+/g, ' '))) continue;
        modals.push(box);
        break;
    }
}
const panels = [...new Set(modals)].filter(el => !modals.some(parent => parent !== el && parent.contains(el)));
const dialog = panels.length ? {
    text: panels.map(text).join('\n'),
    buttons: panels.length === 1 ? buttons(panels[0]) : [],
    ambiguous: panels.length > 1
} : null;
const rows = [];
if (main) {
    const results = '[componentkey^="SearchResultsACo"], [id^="SearchResultsACo"]';
    for (const actions of main.querySelectorAll(results)) {
        if (actions.closest('aside, [role="complementary"]')) continue;
        let row = actions.parentElement;
        const selector = 'p span[role="link"], p a[href*="/in/"]';
        while (row && row !== main && !row.querySelector(selector)) row = row.parentElement;
        if (!row || row === main || !main.contains(row) || row.querySelectorAll(results).length !== 1) continue;
        const link = row.querySelector(selector);
        const title = link.closest('p');
        if (!visible(title)) continue;
        const info = elements(title.parentElement, 'p');
        rows.push({
            title: text(title), headline: text(info[1]), location: text(info[2]),
            url: link.closest('a[href*="/in/"]')?.href || '',
            resultId: actions.id || actions.getAttribute('componentkey'),
            actionText: text(actions), buttons: buttons(actions)
        });
    }
    for (const row of elements(main, '.entity-result, li.reusable-search__result-container:not(:has(.entity-result))')) {
        const link = row.querySelector('a[href*="/in/"]');
        if (!link || row.querySelector(results) || row.closest('aside')) continue;
        const lines = text(row).split('\n');
        rows.push({title: text(row.querySelector('.entity-result__title-text')) || lines[0],
                   headline: text(row.querySelector('.entity-result__primary-subtitle')) || lines[1] || '',
                   location: text(row.querySelector('.entity-result__secondary-subtitle')),
                   url: link.href, resultId: '', buttons: buttons(row)});
    }
}
const empty = main && /^(no results found|no results for|we couldn.t find any results|ничего не найдено|поиск не дал результатов|результатов не найдено)/im.test(main.innerText);
const next = main && elements(main, 'button, a[rel="next"]').find(el =>
    !el.disabled && el.getAttribute('aria-disabled') !== 'true' &&
    /^(next|далее|вперед|вперёд|следующая страница)$/i.test(el.getAttribute('aria-label') || text(el)));
return {rows, empty, next: next ?? null, dialog, alerts: alerts.join('\n')};
"""

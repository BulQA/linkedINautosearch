"""Вход в новый контекст LinkedIn до выдачи рабочих вкладок."""

import asyncio
import math
from urllib.parse import urlsplit

from playwright.async_api import Page

from core.page_guard import BLOCKED_URL_MARKERS, SessionBlockedError


FEED = "https://www.linkedin.com/feed/"
LOGIN = "https://www.linkedin.com/checkpoint/lg/login"


def import_cookies(saved):
    """База может содержать как expiry Selenium, так и expires Playwright."""
    result = []
    for item in saved:
        if not isinstance(item, dict) or not item.get("name") or not isinstance(item.get("value"), str):
            continue
        domain = item.get("domain") or ".linkedin.com"
        if not isinstance(domain, str) or not isinstance(item["name"], str):
            continue
        domain = domain.lower()
        if domain != "linkedin.com" and not domain.endswith(".linkedin.com"):
            continue
        cookie = {
            "name": item["name"], "value": item["value"], "domain": domain,
            "path": item.get("path") or "/", "secure": True,
            "httpOnly": bool(item.get("httpOnly", item["name"] == "li_at")),
        }
        if item.get("sameSite") in ("Strict", "Lax", "None"):
            cookie["sameSite"] = item["sameSite"]
        try:
            expires = float(item.get("expires", item.get("expiry", -1)))
            if math.isfinite(expires) and expires > 0:
                cookie["expires"] = expires
        except (TypeError, ValueError, OverflowError):
            pass
        result.append(cookie)
    return result


def has_session(cookies):
    return any(c["name"] == "li_at" and c["value"] for c in cookies)


def _check_origin(page):
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in ("www.linkedin.com", "linkedin.com"):
        raise SessionBlockedError("Не удалось подтвердить адрес страницы LinkedIn.")
    if "/challenge" in url.path or ("/checkpoint/" in url.path and "/lg/login" not in url.path):
        raise SessionBlockedError("LinkedIn запросил подтверждение входа.")
    return url.path


async def _signed_in(page):
    path = _check_origin(page)
    if any(marker in path for marker in BLOCKED_URL_MARKERS):
        return False
    return has_session(await page.context.cookies(FEED))


async def authenticate(page: Page, site: dict):
    """Никогда не очищаем cookies, пока контекстом пользуются другие задачи."""
    saved = import_cookies(site.get("cookies") or [])
    if has_session(saved):
        await page.context.add_cookies(saved)
        await page.goto(FEED, wait_until="domcontentloaded")
        if await _signed_in(page):
            return
        await page.context.clear_cookies()

    if not site.get("login") or not site.get("password"):
        raise SessionBlockedError("Подключите LinkedIn заново.")
    await page.goto(LOGIN, wait_until="domcontentloaded")
    _check_origin(page)
    await page.locator('#username, input[name="session_key"], input[type="email"]').first.fill(site["login"])
    _check_origin(page)
    password = page.locator('#password, input[name="session_password"], input[type="password"]').first
    await password.fill(site["password"])
    _check_origin(page)
    await password.press("Enter")
    for _ in range(50):
        if await _signed_in(page):
            return
        await asyncio.sleep(0.5)
    raise SessionBlockedError("Не удалось подтвердить вход в LinkedIn. Проверьте подключение.")

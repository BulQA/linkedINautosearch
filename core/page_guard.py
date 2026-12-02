"""Обнаружение того, что LinkedIn потребовал проверку и автоматику нужно остановить."""

BLOCKED_URL_MARKERS = ("/checkpoint", "/challenge", "/authwall", "/login", "/uas/login")


class SessionBlockedError(RuntimeError):
    """LinkedIn перенаправил на проверку/логин — дальше действовать нельзя."""


def is_blocked_page(driver) -> bool:
    url = driver.current_url.lower()
    return any(marker in url for marker in BLOCKED_URL_MARKERS)


def ensure_not_blocked(driver) -> None:
    if is_blocked_page(driver):
        raise SessionBlockedError(f"LinkedIn запросил проверку: {driver.current_url}")

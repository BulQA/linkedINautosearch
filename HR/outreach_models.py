from dataclasses import dataclass

from HR.outreach_config import MAX_TEMPLATE_LENGTH

BMP_LAST_CODE_POINT = 0xFFFF


@dataclass(frozen=True)
class Contact:
    full_name: str
    profile_url: str
    headline: str = ""
    location: str = ""

    @property
    def first_name(self) -> str:
        tokens = self.full_name.split()
        return tokens[0].strip(",.") if tokens else ""


def normalize_profile_url(url: str) -> str:
    """Убирает трекинговые параметры и хвостовой слэш — ключ для дедупликации."""
    return url.split("?")[0].split("#")[0].rstrip("/")


def validate_template(template: str):
    """Возвращает текст ошибки или None, если шаблон пригоден к отправке."""
    if not template.strip():
        return "Сообщение пустое."

    if len(template) > MAX_TEMPLATE_LENGTH:
        return f"Сообщение длиннее {MAX_TEMPLATE_LENGTH} символов."

    if any(ord(char) > BMP_LAST_CODE_POINT for char in template):
        # chromedriver не умеет печатать символы вне BMP (большинство эмодзи).
        return "Уберите эмодзи — браузер не может их напечатать."

    return None


def render_message(template: str, contact: Contact) -> str:
    """Подставляет {first_name} и {full_name}. Остальные фигурные скобки не трогаем."""
    return (
        template
        .replace("{first_name}", contact.first_name)
        .replace("{full_name}", contact.full_name)
    )

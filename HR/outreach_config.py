"""Настройки рассылки HR. Всё, что можно менять без правки логики, — здесь."""

CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"

# Лимиты безопасности: чем агрессивнее рассылка, тем выше риск блокировки аккаунта.
DAILY_MESSAGE_LIMIT = 20
ROLLING_WINDOW_SECONDS = 24 * 3600
MIN_DELAY_BETWEEN_MESSAGES = 45
MAX_DELAY_BETWEEN_MESSAGES = 120

# Скан списка контактов.
MAX_SCROLL_ROUNDS = 60
STAGNANT_ROUNDS_TO_STOP = 3

MAX_TEMPLATE_LENGTH = 1000
PREVIEW_CONTACTS_COUNT = 10

# Текстовые элементы существующих сообщений в открытом окне переписки LinkedIn.
# Composer намеренно не включён: он есть и в новом пустом чате.
MESSAGE_HISTORY_SELECTORS = (
    ".msg-s-event-listitem__body",
    ".msg-s-event-listitem__message-bubble",
    ".msg-s-message-group__message-bubble",
    ".msg-s-message-list__event .msg-s-message-group",
)

"""Единые кадры Telegram и завершение анимации без сетевых вызовов."""

import threading
from unittest.mock import Mock

import pytest
from telebot.apihelper import ApiTelegramException

from core import loading
from core.loading import Loading, loading_frame


def test_dot_bounces_and_elapsed_time_is_independent_of_frame_number():
    frames = [loading_frame("A & B", "<HR>", step=i, elapsed=125.9) for i in range(9)]
    assert frames[0] == "<b>A &amp; B</b>\n<code>● ○ ○ ○ ○   02:05</code>\n\n&lt;HR&gt;"
    assert "○ ○ ○ ○ ●" in frames[4]
    assert frames == frames[::-1]
    assert len(set(frames)) == 5


def test_loading_keeps_latest_progress_and_stops_on_cancel(monkeypatch):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    bot, keyboard, stop = Mock(), Mock(), threading.Event()
    shown = threading.Event()

    def edit(text, *args, **kwargs):
        if "100 из 200" in text:
            stop.set()
            shown.set()

    bot.edit_message_text.side_effect = edit
    with Loading(bot, 10, "Поиск", message_id=77, reply_markup=keyboard, stop_event=stop) as status:
        for n in range(101):
            status.update(f"{n} из 200", title="Приглашения")
        assert shown.wait(2)
        status._worker.join(timeout=2)
        assert not status._worker.is_alive()

    edits = bot.edit_message_text.call_args_list
    assert edits[0].args[0] == loading_frame("Поиск")
    assert "<b>Приглашения</b>" in edits[-1].args[0]
    assert all(c.args[1:] == (10, 77) and c.kwargs["reply_markup"] is keyboard for c in edits)
    bot.send_message.assert_not_called()
    bot.delete_message.assert_not_called()


def test_telegram_throttling_delays_only_next_frame(monkeypatch):
    bot = Mock()
    bot.edit_message_text.side_effect = [
        ApiTelegramException("editMessageText", None, {
            "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 17},
        }),
        None,
    ]
    indicator = Loading(bot, 10, "Поиск", message_id=77, already_shown=True)
    waits = Mock(side_effect=[False, False, True])
    monkeypatch.setattr(indicator._done, "wait", waits)
    monkeypatch.setattr(loading, "monotonic", lambda: 100)
    with indicator:
        indicator._worker.join(timeout=2)
    assert [c.args[0] for c in waits.call_args_list] == [loading.FRAME_SECONDS, 17, loading.FRAME_SECONDS]
    assert bot.edit_message_text.call_count == 2


def test_dismissed_status_is_not_recreated():
    bot = Mock()
    bot.send_message.return_value.message_id = 77
    bot.delete_message.side_effect = ApiTelegramException("deleteMessage", None, {
        "error_code": 400, "description": "Bad Request: message to delete not found",
    })
    with Loading(bot, 10, "Поиск"):
        pass
    bot.send_message.assert_called_once()
    bot.delete_message.assert_called_once()
    bot.edit_message_text.assert_not_called()


@pytest.mark.parametrize("fail", [False, True])
def test_linkedin_signin_hides_status_before_result(monkeypatch, fail):
    monkeypatch.setenv("BOT_TOKEN", "12345:offline")
    import bot as app

    bot = Mock()
    bot.send_message.return_value.message_id = 77
    monkeypatch.setattr(app, "bot", bot)
    monkeypatch.setattr(app.threading, "Timer", Mock())
    for name in ("add_site", "update_cookies", "set_linked", "refresh_main_menu_markup"):
        monkeypatch.setattr(app, name, Mock())
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    shown = threading.Event()
    bot.edit_message_text.side_effect = lambda *a, **kw: shown.set()

    def authenticate(login, password):
        assert shown.wait(2)
        if fail:
            raise RuntimeError(password)
        return True, []

    monkeypatch.setattr(app.browser_sessions, "auth_site", authenticate)
    message = Mock(content_type="text", text="Test1!offline", message_id=10)
    message.chat.id = message.from_user.id = 42
    app.finalize_auth(message, "linkedin", "offline@example.org", 9)
    start, result = bot.send_message.call_args_list
    assert start.args[1] == loading_frame("🔐 Вхожу в LinkedIn")
    assert shown.is_set()
    assert [call[0] for call in bot.method_calls][-2:] == ["delete_message", "send_message"]
    assert ("Не удалось" if fail else "успешна") in result.args[1]
    assert message.text not in str(bot.method_calls)

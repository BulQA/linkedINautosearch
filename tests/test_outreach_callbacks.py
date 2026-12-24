import threading
from unittest.mock import ANY, Mock

import pytest
from selenium.common.exceptions import NoSuchWindowException
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from HR import outreach_callbacks, outreach_db
from HR import outreach_service as service
from HR.outreach_callbacks import CB_CANCEL_TEMPLATE, CB_STOP, TEMPLATE_PROMPT, Draft, OutreachFlow
from HR.outreach_models import Contact
from core import loading
from core.notifications import CB_DISMISS_INFO


def assert_only_ok(call):
    rows = call.kwargs["reply_markup"].keyboard
    assert [[(btn.text, btn.callback_data) for btn in row] for row in rows] == [
        [("ОК", CB_DISMISS_INFO)]
    ]


@pytest.fixture
def start_outreach(monkeypatch):
    monkeypatch.setattr(outreach_callbacks, "get_site", lambda *_: {"is_linked": True})
    bot, call = Mock(), Mock()
    call.from_user.id, call.message.chat.id = 42, 10
    driver_factory = Mock(side_effect=AssertionError("Unexpected Chrome start"))
    sender = service.OutreachService(None, driver_factory=driver_factory)
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        yield OutreachFlow(bot, sender, threading.Lock()), bot, call
    driver_factory.assert_not_called()


def test_start_shows_pending_rechecks_then_separately_asks_for_template(start_outreach):
    flow, bot, call = start_outreach
    sent = Contact("Sent", "https://linkedin.com/in/sent")
    outreach_db.record_outreach(42, sent, service.STATUS_SENT, verified=True)
    dialog = Contact("Dialog", "https://linkedin.com/in/dialog")
    outreach_db.record_outreach(42, dialog, service.STATUS_EXISTING_CONVERSATION)
    for i in range(2):
        contact = Contact(f"HR {i}", f"https://linkedin.com/in/error-{i}")
        outreach_db.record_outreach(42, contact, service.STATUS_FAILED)

    flow._on_start(call)

    bot.answer_callback_query.assert_called_once_with(call.id)
    history, prompt = bot.send_message.call_args_list
    assert history.args == (
        10,
        "📋 Вы уже связывались с HR:\n"
        "├ Отправили сообщений: 1\n"
        "├ Ранее обнаружена переписка: 1\n"
        "└ Ошибок проверки: 2\n\n"
        "📨 Максимум отправок после проверки: 2",
    )
    assert_only_ok(history)
    assert prompt.args == (10, TEMPLATE_PROMPT)
    assert prompt.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_CANCEL_TEMPLATE
    bot.register_next_step_handler.assert_called_once_with(bot.send_message.return_value, flow._on_template)


def test_start_exhausted_quota_shows_only_history_and_cancels_old_prompt(start_outreach):
    flow, bot, call = start_outreach
    flow._template_prompts[42] = (10, 77)
    for i in range(service.DAILY_MESSAGE_LIMIT):
        contact = Contact(f"HR {i}", f"https://linkedin.com/in/sent-{i}")
        outreach_db.record_outreach(42, contact, service.STATUS_SENT, verified=True)
    pending = Contact("Ready", "https://linkedin.com/in/pending")
    outreach_db.record_outreach(42, pending, service.STATUS_CANDIDATE)

    flow._on_start(call)

    bot.send_message.assert_called_once()
    history = bot.send_message.call_args
    assert "Отправили сообщений: 20" in history.args[1]
    assert "Доступно для рассылки: 0" in history.args[1]
    assert_only_ok(history)
    bot.edit_message_reply_markup.assert_called_once_with(10, 77, reply_markup=None)
    bot.clear_step_handler_by_chat_id.assert_called_once_with(10)
    bot.register_next_step_handler.assert_not_called()
    assert 42 not in flow._template_prompts


@pytest.mark.parametrize("history", ["new", "expired", "unverified", "other_user"])
def test_start_without_recent_verified_sends_only_asks_for_template(start_outreach, history):
    flow, bot, call = start_outreach
    if history != "new":
        contact = Contact("Other", "https://linkedin.com/in/other")
        outreach_db.record_outreach(
            99 if history == "other_user" else 42, contact,
            service.STATUS_SENT, verified=history != "unverified",
        )
        if history == "expired":
            outreach_db.outreach_table.update({"timestamp": 1})
    flow._on_start(call)
    bot.send_message.assert_called_once()
    assert bot.send_message.call_args.args == (10, TEMPLATE_PROMPT)
    bot.register_next_step_handler.assert_called_once()


@pytest.mark.parametrize("reason", [None, service.STOP_BY_USER, service.STOP_BLOCKED])
def test_summary_replaces_stop_with_only_ok(reason, monkeypatch):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    bot, sender = Mock(), Mock()
    flow = OutreachFlow(bot, sender, threading.Lock())
    contact = Contact("HR <Test>", "https://linkedin.com/in/example")
    shown = threading.Event()

    def edit(text, *args, **kwargs):
        if "Обработано контактов: 9/9" in text:
            shown.set()

    bot.edit_message_text.side_effect = edit

    def campaign(tg_id, candidates, template, stop_event, show_progress, *, confirmed_limit):
        show_progress(9, 9, contact, service.STATUS_SENT)
        assert shown.wait(2)
        return service.CampaignReport(sent=9, stop_reason=reason)

    sender.send_campaign.side_effect = campaign
    sender.remaining_today.return_value = 10
    flow._send(10, 42, Draft("Hi", [contact], 100), 101)

    *updates, summary = bot.edit_message_text.call_args_list
    progress = updates[-1]
    assert "HR &lt;Test&gt;" in progress.args[0]
    assert progress.args[1:] == (10, 101)
    assert progress.kwargs["parse_mode"] == "HTML"
    assert progress.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_STOP
    assert summary.args[1:] == (10, 101)
    assert "Отправлено: 9" in summary.args[0]
    assert "После рассылки доступно <b>10</b> из 20" in summary.args[0]
    assert_only_ok(summary)
    bot.send_message.assert_not_called()


@pytest.mark.parametrize("progress_fails", [False, True])
def test_ok_on_preview_only_after_confirmation_succeeds(monkeypatch, progress_fails):
    bot, call = Mock(), Mock()
    call.from_user.id, call.message.chat.id, call.message.message_id = 42, 10, 100
    flow = OutreachFlow(bot, Mock(), threading.Lock())
    flow._drafts[42] = Draft("Hi", [], 100)
    worker = Mock()
    monkeypatch.setattr(outreach_callbacks.threading, "Thread", worker)
    if progress_fails:
        bot.send_message.side_effect = [ConnectionResetError(), Mock()]

    flow._on_confirm(call)

    if progress_fails:
        assert 42 in flow._drafts
        worker.assert_not_called()
        bot.edit_message_reply_markup.assert_not_called()
        assert "reply_markup" not in bot.send_message.call_args.kwargs
    else:
        worker.return_value.start.assert_called_once()
        assert bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data == CB_STOP
        assert bot.edit_message_reply_markup.call_args.args == (10, 100)
        assert_only_ok(bot.edit_message_reply_markup.call_args)


def test_preview_and_summary_reflect_one_previous_send_and_nine_new_sends(monkeypatch):
    bot = Mock()
    sender = service.OutreachService(None, Mock(), Mock(), Mock())
    flow = OutreachFlow(bot, sender, threading.Lock())
    send = Mock(return_value=True)
    monkeypatch.setattr(service, "send_message", send)
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        previous = Contact("Previous", "https://linkedin.com/in/previous")
        outreach_db.record_outreach(42, previous, service.STATUS_SENT, verified=True)
        for i in range(9):
            contact = Contact(f"HR {i}", f"https://linkedin.com/in/hr-{i}")
            outreach_db.record_outreach(42, contact, service.STATUS_CANDIDATE)

        flow._scan(10, 42, "Hi")
        preview = bot.send_message.call_args
        assert "До рассылки доступно <b>19</b> из 20" in preview.args[1]
        assert "последние 24 часа" in preview.args[1]
        assert preview.kwargs["reply_markup"].keyboard[0][0].text == "✅ Отправить до 9"

        flow._send(10, 42, flow._drafts[42], 101)
        assert send.call_count == 9
        summary = bot.edit_message_text.call_args.args[0]
        assert "Отправлено: 9" in summary
        assert "После рассылки доступно <b>10</b> из 20" in summary


def test_preview_and_button_share_one_limit_check():
    bot, sender = Mock(), Mock()
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/hr-{i}") for i in range(3)]
    sender.find_candidates.return_value = service.ScanResult(None, contacts)
    sender.remaining_today.return_value = 2
    OutreachFlow(bot, sender, threading.Lock())._scan(10, 42, "Hi")

    sender.remaining_today.assert_called_once_with(42)
    preview = bot.send_message.call_args
    assert "До рассылки доступно <b>2</b>" in preview.args[1]
    assert "Максимум отправок после проверки: 2" in preview.args[1]
    assert preview.kwargs["reply_markup"].keyboard[0][0].text == "✅ Отправить до 2"


@pytest.mark.parametrize("cached", [False, True])
def test_preview_omits_contact_list_and_preserves_full_draft(cached):
    bot, sender = Mock(), Mock()
    contacts = [
        Contact(f"Name{i} Surname{i}", f"https://linkedin.com/in/{i}", f"HR Manager {i}")
        for i in range(100)
    ]
    sender.find_candidates.return_value = service.ScanResult(None if cached else 150, contacts)
    sender.remaining_today.return_value = 20
    flow = OutreachFlow(bot, sender, threading.Lock())
    flow._scan(10, 42, "Hi, {first_name}! <QA>")

    preview = bot.send_message.call_args
    text = preview.args[1]
    assert "100" in text and "Максимум отправок после проверки: 20" in text
    assert "<i>Hi, Name0! &lt;QA&gt;</i>" in text
    assert "Surname" not in text and "HR Manager" not in text and "…и ещё" not in text
    assert "Name1" not in text and "linkedin.com" not in text
    assert flow._drafts[42].candidates == contacts
    assert [row[0].callback_data for row in preview.kwargs["reply_markup"].keyboard] == [
        outreach_callbacks.CB_CONFIRM, outreach_callbacks.CB_CANCEL_DRAFT,
    ]


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("remaining", [0, 2, 10])
def test_scan_draft_button_and_send_use_the_same_count(cached, remaining):
    bot, sender = Mock(), Mock()
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(4)]
    sender.find_candidates.return_value = service.ScanResult(None if cached else 4, contacts)
    sender.remaining_today.return_value = remaining
    flow = OutreachFlow(bot, sender, threading.Lock())
    flow._scan(10, 42, "Hi")
    preview = bot.send_message.call_args
    available = min(4, remaining)
    if not available:
        assert "Доступно для рассылки: 0" in preview.args[1]
        assert_only_ok(preview)
        assert "После подтверждения" not in preview.args[1]
        assert 42 not in flow._drafts
        return
    assert f"Максимум отправок после проверки: {available}" in preview.args[1]
    assert preview.kwargs["reply_markup"].keyboard[0][0].text == f"✅ Отправить до {available}"
    sender.send_campaign.return_value = service.CampaignReport(sent=available)
    flow._send(10, 42, flow._drafts[42], 101)
    assert sender.send_campaign.call_args.kwargs["confirmed_limit"] == available


def test_summary_keeps_send_count_when_limit_is_unavailable():
    bot, sender = Mock(), Mock()
    sender.send_campaign.return_value = service.CampaignReport(sent=1)
    sender.remaining_today.side_effect = OSError("unavailable")
    flow = OutreachFlow(bot, sender, threading.Lock())
    flow._send(10, 42, Draft("Hi", [], 100), 101)

    summary = bot.edit_message_text.call_args
    assert "Отправлено: 1" in summary.args[0]
    assert "Остаток лимита временно недоступен" in summary.args[0]
    assert_only_ok(summary)


@pytest.mark.parametrize("step", ["template", "draft"])
def test_cancelled_outreach_removes_action_buttons(step):
    bot, call = Mock(), Mock()
    flow = OutreachFlow(bot, Mock(), threading.Lock())
    call.from_user.id, call.message.chat.id, call.message.message_id = 42, 10, 100
    if step == "template":
        flow._template_prompts[42] = (10, 100)
        flow._on_cancel_template(call)
    else:
        flow._drafts[42] = Draft("Hi", [], 100)
        flow._on_cancel_draft(call)
    assert_only_ok(bot.edit_message_text.call_args)


def test_preview_error_has_no_keyboard():
    bot, scanner = Mock(), Mock()
    scanner.find_candidates.return_value = service.ScanResult(1, [])
    bot.send_message.side_effect = [Mock(), ConnectionResetError("reset"), Mock()]
    flow = OutreachFlow(bot, scanner, threading.Lock())

    flow._scan(10, 42, "Hi")

    assert "Не удалось показать результаты" in bot.send_message.call_args.args[1]
    assert "reply_markup" not in bot.send_message.call_args.kwargs


@pytest.mark.parametrize("scan_fails", [False, True])
def test_search_animates_one_message_and_stops_before_result(monkeypatch, scan_fails):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    bot, scanner = Mock(), Mock()
    bot.send_message.side_effect = [Mock(message_id=100), Mock(message_id=101)]
    two_edits = threading.Event()
    workers = []

    def edit(*args, **kwargs):
        workers.append(threading.current_thread())
        if len(workers) >= 2:
            two_edits.set()

    def scan(tg_id, *, stop_event):
        assert not stop_event.is_set()
        assert two_edits.wait(timeout=2)
        if scan_fails:
            raise RuntimeError("scan failed")
        return service.ScanResult(0, [])

    bot.edit_message_text.side_effect = edit
    scanner.find_candidates.side_effect = scan
    flow = OutreachFlow(bot, scanner, threading.Lock())
    flow._scan(10, 42, "Hi")

    status, result = bot.send_message.call_args_list
    assert status.args == (10, loading.loading_frame(outreach_callbacks.SCAN_TITLE))
    assert status.kwargs["reply_markup"].keyboard[0][0].callback_data.startswith(loading.STOP_SEARCH)
    edits = bot.edit_message_text.call_args_list
    assert [call.args[0] for call in edits[:2]] == [
        loading.loading_frame(outreach_callbacks.SCAN_TITLE, step=step) for step in (1, 2)
    ]
    assert all(call.args[1:] == (10, 100) for call in edits)
    assert all(not worker.is_alive() for worker in workers)
    bot.delete_message.assert_called_once()
    assert bot.delete_message.call_args.args == (10, 100)
    assert [call[0] for call in bot.method_calls][-2:] == ["delete_message", "send_message"]
    if scan_fails:
        assert "scan failed" in result.args[1]
        assert "reply_markup" not in result.kwargs
    else:
        assert_only_ok(result)


def test_animation_failure_preserves_scan_result(monkeypatch):
    monkeypatch.setattr(loading, "FRAME_SECONDS", 0.01)
    bot, scanner = Mock(), Mock()
    bot.send_message.side_effect = [Mock(message_id=100), Mock(message_id=101)]
    attempted = threading.Event()

    def edit(*args, **kwargs):
        attempted.set()
        raise ConnectionResetError()

    def scan(tg_id, *, stop_event):
        assert not stop_event.is_set()
        assert attempted.wait(timeout=2)
        return service.ScanResult(1, [Contact("First", "https://linkedin.com/in/first")])

    bot.edit_message_text.side_effect = edit
    scanner.find_candidates.side_effect = scan
    scanner.remaining_today.return_value = 10
    flow = OutreachFlow(bot, scanner, threading.Lock())
    flow._scan(10, 42, "Hi")

    bot.edit_message_text.assert_called_once()
    bot.delete_message.assert_called_once()
    assert flow._drafts[42].preview_message_id == 101
    assert "Максимум отправок после проверки: 1" in bot.send_message.call_args.args[1]


@pytest.mark.parametrize("step", ["create", "delete"])
def test_temporary_status_failure_does_not_hide_scan_result(step):
    bot, scanner = Mock(), Mock()
    scanner.find_candidates.return_value = service.ScanResult(0, [])
    if step == "create":
        bot.send_message.side_effect = [ConnectionResetError(), Mock(message_id=101)]
    else:
        bot.send_message.side_effect = [Mock(message_id=100), Mock(message_id=101)]
        bot.delete_message.side_effect = ConnectionResetError()

    OutreachFlow(bot, scanner, threading.Lock())._scan(10, 42, "Hi")

    scanner.find_candidates.assert_called_once_with(42, stop_event=ANY)
    assert "Результаты последней проверки" in bot.send_message.call_args.args[1]
    assert_only_ok(bot.send_message.call_args)
    if step == "create":
        bot.delete_message.assert_not_called()
    else:
        assert bot.edit_message_text.call_args.args[1:] == (10, 100)
        assert_only_ok(bot.edit_message_text.call_args)


def test_template_error_keeps_cancel_on_original_prompt():
    bot = Mock()
    flow = OutreachFlow(bot, Mock(), threading.Lock())
    flow._template_prompts[42] = (10, 100)
    message = Mock(content_type="text", text="")
    message.chat.id, message.from_user.id = 10, 42

    flow._on_template(message)

    assert "reply_markup" not in bot.send_message.call_args.kwargs
    bot.register_next_step_handler.assert_called_once_with(bot.send_message.return_value, flow._on_template)
    assert flow._template_prompts[42] == (10, 100)


def test_empty_scan_shows_previous_history_without_opening_chats(monkeypatch):
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(5)]
    history = {
        c.profile_url: service.STATUS_SENT if i < 3 else service.STATUS_EXISTING_CONVERSATION
        for i, c in enumerate(contacts)
    }
    duplicate = Contact("HR 0", contacts[0].profile_url + "/?tracking=1")
    excluded = Contact("Other", "https://linkedin.com/in/other")
    history[excluded.profile_url] = service.STATUS_SENT
    hr_filter = Mock()
    hr_filter.is_target.side_effect = lambda c: c != excluded
    scanner = service.OutreachService(hr_filter, Mock(), Mock(), Mock())
    check = Mock()
    monkeypatch.setattr(service, "get_cached_candidates", lambda _: [])
    monkeypatch.setattr(service, "get_contacted_statuses", lambda _: history)
    monkeypatch.setattr(service, "collect_connections", lambda _, stop_event: contacts + [duplicate, excluded])
    monkeypatch.setattr(service, "send_message", check)
    monkeypatch.setattr(service, "record_outreach", Mock())
    bot = Mock()
    flow = OutreachFlow(bot, scanner, threading.Lock())

    flow._scan(10, 42, "Hi")

    check.assert_not_called()
    assert_only_ok(bot.send_message.call_args)
    assert bot.send_message.call_args.args[1] == (
        "📋 Результаты последней проверки:\n"
        "╔ Уже отправляли сообщение: 3\n"
        "╠ Ранее общались: 2\n"
        "╚ К проверке: 0\n\n"
        "✅ Доступно для рассылки: 0"
    )


def test_check_outcomes_appear_only_after_confirmation(monkeypatch):
    contacts = [Contact(f"HR {i}", f"https://linkedin.com/in/{i}") for i in range(4)]
    scanner = service.OutreachService(Mock(), Mock(), Mock(), Mock())
    monkeypatch.setattr(service, "collect_connections", lambda _, stop_event: contacts)
    send = Mock(side_effect=[
        False, service.ConversationCheckError("unreadable"), True, service.MessageSendError("error"),
    ])
    monkeypatch.setattr(service, "send_message", send)
    bot = Mock()
    flow = OutreachFlow(bot, scanner, threading.Lock())
    with TinyDB(storage=MemoryStorage) as db:
        monkeypatch.setattr(outreach_db, "outreach_table", db.table("outreach_log"))
        flow._scan(10, 42, "Hi")
        send.assert_not_called()
        preview = bot.send_message.call_args.args[1]
        assert "╚ К проверке: 4" in preview
        assert "Максимум отправок после проверки: 4" in preview
        assert "Ошибок проверки:" not in preview
        assert "Так получит первый адресат" not in preview

        flow._send(10, 42, flow._drafts[42], 101)
        summary = bot.edit_message_text.call_args.args[0]
        assert "Отправлено: 1" in summary
        assert "Уже есть переписка: 1" in summary
        assert "Ошибок проверки: 1" in summary
        assert "Ошибок отправки: 1" in summary
        assert "В очереди на повтор после ошибок: 2" in summary
        assert "После рассылки доступно <b>19</b>" in summary
        assert_only_ok(bot.edit_message_text.call_args)


def test_scan_releases_browser_and_user_after_both_launches_fail(monkeypatch):
    factory = Mock(side_effect=[NoSuchWindowException(), NoSuchWindowException(), Mock()])
    authenticate = Mock()
    scanner = service.OutreachService(Mock(), factory, authenticate, Mock())
    monkeypatch.setattr(service, "get_cached_candidates", lambda _: [])
    monkeypatch.setattr(service, "get_contacted_statuses", lambda _: {})
    collect = Mock(return_value=[])
    monkeypatch.setattr(service, "collect_connections", collect)
    bot = Mock()
    lock = threading.Lock()
    flow = OutreachFlow(bot, scanner, lock)

    assert flow._try_lock(42)
    flow._scan(10, 42, "Hi")

    assert "Обе попытки" in bot.send_message.call_args.args[1]
    assert "reply_markup" not in bot.send_message.call_args.kwargs
    assert not lock.locked()
    assert not flow._is_busy(42)
    authenticate.assert_not_called()
    collect.assert_not_called()

    assert flow._try_lock(42)
    flow._scan(10, 42, "Hi")
    collect.assert_called_once()
    assert "Доступно для рассылки: 0" in bot.send_message.call_args.args[1]
    assert_only_ok(bot.send_message.call_args)
    assert not flow._is_busy(42)

from unittest.mock import Mock, call

import pytest

from HR import message_sender
from HR.outreach_models import Contact
from vacancies.locators import DEFAULT_LOCATORS, load_locators


def test_detects_user_supplied_linkedin_message_element(monkeypatch):
    message = Mock()
    message.text = "Hi Nikolay, thanks for applying."
    message.is_displayed.return_value = True
    message.find_elements.return_value = []
    driver = Mock()
    driver.find_elements.side_effect = lambda _by, selector: (
        [message] if selector == ".msg-s-event-listitem__body" else []
    )
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)

    assert message_sender._has_existing_conversation(driver)
    driver.find_elements.assert_any_call(
        message_sender.By.CSS_SELECTOR, ".msg-s-event-listitem__body"
    )


def test_existing_message_is_searched_inside_the_open_dialog(monkeypatch):
    bubble = Mock()
    bubble.text = "Предыдущее сообщение"
    bubble.is_displayed.return_value = True
    bubble.find_elements.return_value = []
    dialog = Mock()
    dialog.find_elements.side_effect = lambda _by, selector: (
        [bubble] if selector == ".msg-s-event-listitem__body" else []
    )
    driver = Mock()
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)

    assert message_sender._has_existing_conversation(driver, dialog)
    dialog.find_elements.assert_any_call(
        message_sender.By.CSS_SELECTOR, ".msg-s-event-listitem__body"
    )
    driver.find_elements.assert_not_called()


def test_empty_conversation_is_not_detected(monkeypatch):
    driver = Mock()
    driver.find_elements.return_value = []
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)

    assert not message_sender._has_existing_conversation(driver)


def test_empty_message_composer_is_not_treated_as_history(monkeypatch):
    composer = Mock()
    composer.text = ""
    composer.is_displayed.return_value = True
    composer.find_elements.return_value = []
    driver = Mock()
    driver.find_elements.side_effect = lambda _by, selector: (
        [composer] if "contenteditable" in selector else []
    )
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)

    assert not message_sender._has_existing_conversation(driver)
    assert all(
        "contenteditable" not in selector
        for selector in message_sender.MESSAGE_HISTORY_SELECTORS
    )


def test_hidden_or_empty_message_bubble_is_not_history(monkeypatch):
    bubble = Mock()
    bubble.text = ""
    bubble.is_displayed.return_value = False
    bubble.find_elements.return_value = []
    driver = Mock()
    driver.find_elements.side_effect = lambda _by, selector: (
        [bubble] if selector == ".msg-s-event-listitem__body" else []
    )
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)

    assert not message_sender._has_existing_conversation(driver)


def test_type_text_sends_lines_in_batches_and_preserves_newlines():
    composer = Mock()

    message_sender._type_text(composer, "პირველი ხაზი\r\nმეორე ხაზი")

    assert composer.send_keys.call_args_list == [
        call("პირველი ხაზი"),
        call(message_sender.Keys.SHIFT, message_sender.Keys.ENTER),
        call("მეორე ხაზი"),
    ]


def test_send_button_locator_from_project_config_finds_enabled_button(monkeypatch):
    configured_locators = load_locators()
    send_locator = configured_locators["message_send"]
    assert send_locator["by"] == "css"
    assert send_locator["active"] == "button.msg-form__send-button"
    assert send_locator["active"] in send_locator["candidates"]

    button = Mock()
    button.is_displayed.return_value = True
    button.is_enabled.return_value = True
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/in/nino"
    driver.find_elements.side_effect = lambda _by, selector: (
        [button] if selector == send_locator["active"] else []
    )
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    found = message_sender._wait_for_enabled_send_button(
        driver, configured_locators
    )

    assert found is button
    driver.find_elements.assert_any_call(
        message_sender.By.CSS_SELECTOR, send_locator["active"]
    )


def test_message_composer_locator_is_scoped_to_open_dialog(monkeypatch):
    locators = load_locators()
    dialog = Mock()
    message_box = Mock()
    message_box.is_displayed.return_value = True
    dialog.find_elements.side_effect = lambda _by, selector: (
        [message_box]
        if selector == locators["message_box"]["active"]
        else []
    )
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/in/nino"
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    found = message_sender._wait_for(
        driver, locators, "message_box", root=dialog
    )

    assert found is message_box
    dialog.find_elements.assert_any_call(
        message_sender.By.CSS_SELECTOR, locators["message_box"]["active"]
    )
    driver.find_elements.assert_not_called()


def test_message_composer_rejects_editor_outside_dialog(monkeypatch):
    locators = load_locators()
    dialog = Mock()
    dialog.find_elements.return_value = []
    message_box = Mock()
    message_box.is_displayed.return_value = True
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/in/nino"
    driver.execute_script.return_value = None
    driver.find_elements.side_effect = lambda _by, selector: (
        [message_box] if selector == locators["message_box"]["active"] else []
    )
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)
    clock = iter((0, 1, 11))
    monkeypatch.setattr(message_sender.time, "time", lambda: next(clock))

    with pytest.raises(message_sender.MessageSendError, match="message_box"):
        message_sender._wait_for(driver, locators, "message_box", root=dialog)
    driver.find_elements.assert_not_called()


def test_message_composer_prefers_field_in_open_dialog_over_other_visible_editor():
    locators = load_locators()
    form_editor = "[id^='msg-form-'] [contenteditable]:not([contenteditable='false'])"
    message_box = Mock()
    dialog = Mock()
    dialog.find_elements.side_effect = lambda _by, selector: (
        [message_box] if selector == form_editor else []
    )
    driver = Mock()
    driver.find_elements.return_value = [Mock()]

    assert message_sender._wait_for(driver, locators, "message_box", root=dialog) is message_box
    driver.find_elements.assert_not_called()


def test_message_composer_supports_accessible_linkedin_text_field(monkeypatch):
    locators = load_locators()
    selector = "[id^='msg-form-'] [role='textbox']"
    text_field = Mock()
    text_field.is_displayed.return_value = True
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/messaging/compose/"
    driver.find_elements.side_effect = lambda _by, found_selector: (
        [text_field] if found_selector == selector else []
    )
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    found = message_sender._wait_for(driver, locators, "message_box")

    assert found is text_field
    driver.find_elements.assert_any_call(message_sender.By.CSS_SELECTOR, selector)


def test_message_composer_uses_selenium_dom_fallback(monkeypatch):
    locators = load_locators()
    text_field = Mock()
    text_field.is_displayed.return_value = True
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/messaging/compose/"
    driver.find_elements.return_value = []
    driver.execute_script.return_value = text_field
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    found = message_sender._wait_for(driver, locators, "message_box")

    assert found is text_field
    driver.execute_script.assert_called_with(message_sender.MESSAGE_BOX_DISCOVERY_SCRIPT, None)


def test_composer_text_must_appear_before_sending(monkeypatch):
    message_box = Mock()
    message_box.text = "Привет, Nino!"

    assert message_sender._wait_for_composer_text(message_box, "Привет, Nino!")
    assert not message_sender._wait_for_composer_text(message_box, "Другой текст", timeout=0)


def test_textarea_composer_reads_live_value():
    message_box = Mock(tag_name="textarea", text="")
    message_box.get_property.side_effect = ["Привет!\nКак дела?", ""]

    assert message_sender._wait_for_composer_text(message_box, "Привет!\nКак дела?")
    assert not message_sender._box_still_has_text(message_box)
    assert message_box.get_property.call_args_list == [call("value"), call("value")]


def test_send_message_does_not_click_send_when_composer_stays_empty(monkeypatch):
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    dialog, message_box = Mock(), Mock()
    monkeypatch.setattr(
        message_sender, "_open_message_composer", lambda *_: (dialog, message_box)
    )
    monkeypatch.setattr(message_sender, "_has_existing_conversation", lambda *_: False)
    monkeypatch.setattr(message_sender, "_type_text", Mock())
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(message_sender, "_wait_for_composer_text", lambda *_: False)
    click_send = Mock()
    monkeypatch.setattr(message_sender, "_click_send_button", click_send)

    with pytest.raises(message_sender.MessageSendError, match="не появился в поле ввода"):
        message_sender.send_message(Mock(), {}, contact, "Привет!")

    click_send.assert_not_called()


def test_opens_full_page_messaging_and_selects_only_first_degree_contact(monkeypatch):
    locators = load_locators()
    driver = Mock(current_url="https://www.linkedin.com/messaging/thread/new/")
    contact = Contact("Nino Beridze", "https://www.linkedin.com/in/nino")
    field, dialog, composer = Mock(), Mock(), Mock()
    field.is_displayed.return_value = True
    first = Mock(text="Nino Beridze • 1-й")
    first.find_element.return_value.find_elements.return_value = []
    third = Mock(text="Nino Beridze • 3-й и выше")
    pill = Mock(text="Nino Beridze")
    dialog.find_elements.return_value = [pill]
    driver.find_element.return_value = field
    driver.find_elements.side_effect = lambda _by, selector: {
        message_sender.RECIPIENT_OPTIONS: [first, third],
        locators["message_dialog"]["active"]: [dialog],
    }.get(selector, [])
    wait_for_editor = Mock(return_value=composer)
    monkeypatch.setattr(message_sender, "_wait_for", wait_for_editor)

    assert message_sender._open_message_composer(driver, locators, contact) == (dialog, composer)

    driver.get.assert_called_once_with(message_sender.COMPOSE_URL)
    field.send_keys.assert_called_once_with(contact.full_name)
    first.find_element.return_value.click.assert_called_once()
    third.find_element.assert_not_called()
    wait_for_editor.assert_called_once_with(driver, locators, "message_box", root=dialog)


def test_recipient_search_rejects_ambiguous_first_degree_names():
    driver = Mock()
    options = [Mock(text="Nino Beridze • 1-й"), Mock(text="Nino Beridze • 1st")]
    driver.find_elements.return_value = options

    with pytest.raises(message_sender.MessageSendError, match="Несколько контактов"):
        message_sender._select_recipient(driver, "nino beridze")

    for option in options:
        option.find_element.assert_not_called()


@pytest.mark.parametrize("label", [
    "Mariam\u00a0Tskitishvili · 1‑й", "Mariam Tskitishvili\n•\n1st\nHR",
    "Mariam Tskitishvili\n1-й", "Mariam Tskitishvili • 1-ლი",
])
def test_first_degree_label_variants(label):
    assert message_sender._first_degree_name(label) == "mariam tskitishvili"


@pytest.mark.parametrize("label", [
    "Mariam Gordeziani · 1-й", "Mariam Tskitishvili • 2-й", "Mariam Tskitishvili",
])
def test_search_does_not_click_wrong_or_unverified_recipient(label):
    option = Mock(text=label)
    driver = Mock()
    driver.find_elements.return_value = [option]
    assert not message_sender._select_recipient(driver, "mariam tskitishvili")
    option.find_element.assert_not_called()


def test_search_rejects_same_name_with_different_profile():
    label = Mock(text="Mariam Tskitishvili · 1-й")
    row = label.find_element.return_value
    link = Mock()
    link.get_attribute.return_value = "https://www.linkedin.com/in/other"
    row.find_elements.return_value = [link]
    driver = Mock()
    driver.find_elements.return_value = [label]
    with pytest.raises(message_sender.MessageSendError, match="другой профиль"):
        message_sender._select_recipient(driver, "mariam tskitishvili", "https://linkedin.com/in/mariam")
    row.click.assert_not_called()


@pytest.mark.parametrize("names", [
    ["Mariam Gordeziani"], ["Mariam Tskitishvili", "Mariam Gordeziani"], [],
])
def test_missing_wrong_or_multiple_recipients_prevent_sending(monkeypatch, names):
    contact = Contact("Mariam Tskitishvili", "https://www.linkedin.com/in/mariam")
    dialog, box = Mock(), Mock()
    dialog.find_elements.return_value = [Mock(tag_name="span", text=name) for name in names]
    monkeypatch.setattr(message_sender, "_open_message_composer", lambda *_: (dialog, box))
    monkeypatch.setattr(message_sender, "_has_existing_conversation", lambda *_: False)
    monkeypatch.setattr(message_sender, "_wait_for_composer_text", lambda *_: True)
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    click = Mock()
    monkeypatch.setattr(message_sender, "_click_send_button", click)
    with pytest.raises(message_sender.MessageSendError):
        message_sender.send_message(Mock(), {}, contact, "Hi")
    click.assert_not_called()


@pytest.mark.parametrize("stage, expected", [
    ("field", "поиск поля получателя"),
    ("options", "поиск точного совпадения"),
    ("dialog", "подтверждение адресата"),
])
def test_timeout_identifies_exact_stage(monkeypatch, capsys, stage, expected):
    contact = Contact("Nino Beridze", "https://www.linkedin.com/in/nino")
    driver = Mock(current_url=message_sender.COMPOSE_URL)
    driver.find_element.return_value.is_displayed.return_value = stage != "field"
    driver.find_elements.return_value = []
    monkeypatch.setattr(message_sender, "ELEMENT_WAIT_SECONDS", 0)
    monkeypatch.setattr(message_sender, "_select_recipient", lambda *_: stage == "dialog")
    with pytest.raises(message_sender.MessageSendError, match=expected):
        message_sender.has_existing_conversation(driver, DEFAULT_LOCATORS, contact)
    output = capsys.readouterr().out
    assert expected in output
    assert "6/6" not in output
    assert "Предыдущих сообщений нет" not in output


@pytest.mark.parametrize("state", ["busy", "unreadable"])
def test_unavailable_history_does_not_mean_new_conversation(monkeypatch, state):
    contact = Contact("Nino Beridze", "https://www.linkedin.com/in/nino")
    driver = Mock(current_url=message_sender.COMPOSE_URL)
    dialog, box = Mock(), Mock()
    busy = Mock()
    busy.is_displayed.return_value = False
    busy.get_dom_attribute.return_value = "true"

    def find(_by, selector):
        if selector == message_sender.HISTORY_LOADING:
            return [busy] if state == "busy" else []
        if selector in message_sender.MESSAGE_HISTORY_SELECTORS:
            if state == "unreadable":
                raise message_sender.StaleElementReferenceException()
            return []
        return [Mock(text=contact.full_name, tag_name="span")]

    dialog.find_elements.side_effect = find
    monkeypatch.setattr(message_sender, "_open_message_composer", lambda *_: (dialog, box))
    monkeypatch.setattr(message_sender, "ELEMENT_WAIT_SECONDS", 0)
    monkeypatch.setattr(message_sender, "HISTORY_SETTLE_SECONDS", 0)
    with pytest.raises(message_sender.ConversationCheckError, match="прочитать историю"):
        message_sender.send_message(driver, DEFAULT_LOCATORS, contact, "Hi")
    box.click.assert_not_called()
    box.send_keys.assert_not_called()


def test_click_send_button_uses_enabled_configured_locator(monkeypatch):
    button = Mock()
    monkeypatch.setattr(
        message_sender, "_wait_for_enabled_send_button", lambda *_args, **_kwargs: button
    )
    click = Mock()
    monkeypatch.setattr(message_sender, "_click", click)
    message_box = Mock()
    driver = Mock()

    message_sender._click_send_button(driver, DEFAULT_LOCATORS, message_box)

    click.assert_called_once_with(driver, button)
    message_box.send_keys.assert_not_called()


def test_sent_message_is_confirmed_by_text_in_history(monkeypatch):
    bubble = Mock()
    bubble.text = "Привет, Nino! Спасибо за отклик."
    bubble.is_displayed.return_value = True
    dialog = Mock()
    dialog.find_elements.side_effect = lambda _by, selector: (
        [bubble] if selector == ".msg-s-event-listitem__body" else []
    )
    monkeypatch.setattr(message_sender.time, "time", lambda: 0)
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    assert message_sender._wait_for_sent_message(
        dialog, "Привет,\nNino! Спасибо за отклик.", timeout=1
    )


def test_send_confirmation_finds_history_after_full_page_dialog_is_replaced(monkeypatch):
    old_dialog = Mock()
    old_dialog.find_elements.side_effect = message_sender.StaleElementReferenceException()
    message = Mock(text="Hi Nino!")
    new_dialog = Mock()
    new_dialog.find_elements.return_value = [message]
    driver = Mock()
    driver.find_elements.return_value = [new_dialog]
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)
    selector = "main .msg-thread"

    assert message_sender._wait_for_sent_message(
        old_dialog, "Hi Nino!", fallback_root=driver, dialog_selectors=[selector]
    )
    driver.find_elements.assert_called_once_with(message_sender.By.CSS_SELECTOR, selector)


def test_empty_composer_does_not_confirm_send_without_history(monkeypatch):
    dialog = Mock()
    dialog.find_elements.return_value = []
    clock = iter((0, 2))
    monkeypatch.setattr(message_sender.time, "time", lambda: next(clock))
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    assert not message_sender._wait_for_sent_message(
        dialog, "Привет!", timeout=1
    )


@pytest.mark.parametrize("confirmed", [True, False])
def test_send_message_returns_success_only_after_history_confirmation(
    monkeypatch, confirmed
):
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    dialog, message_box = Mock(), Mock()
    dialog.find_elements.return_value = [Mock(tag_name="span", text=contact.full_name)]
    monkeypatch.setattr(
        message_sender, "_open_message_composer", lambda *_: (dialog, message_box)
    )
    monkeypatch.setattr(message_sender, "_has_existing_conversation", lambda *_: False)
    monkeypatch.setattr(message_sender, "_type_text", Mock())
    monkeypatch.setattr(message_sender, "_wait_for_composer_text", lambda *_: True)
    monkeypatch.setattr(message_sender, "_click_send_button", Mock())
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(
        message_sender, "_wait_for_sent_message", lambda *_args, **_kwargs: confirmed
    )
    message_box.text = ""

    if confirmed:
        assert message_sender.send_message(Mock(), {}, contact, "Привет!")
    else:
        with pytest.raises(message_sender.MessageSendError, match="не подтвердил"):
            message_sender.send_message(Mock(), {}, contact, "Привет!")

    message_sender._click_send_button.assert_called_once()

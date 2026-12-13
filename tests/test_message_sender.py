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


def test_profile_message_locator_uses_visible_russian_label():
    locators = load_locators()
    message_button = locators["message_button"]
    assert message_button["by"] == "xpath"
    assert "Отправить сообщение" in message_button["active"]
    assert message_button["active"] in message_button["candidates"]


def test_message_composer_locator_is_scoped_to_open_bubble(monkeypatch):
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


def test_message_composer_falls_back_to_page_if_outside_dialog(monkeypatch):
    locators = load_locators()
    dialog = Mock()
    dialog.find_elements.return_value = []
    message_box = Mock()
    message_box.is_displayed.return_value = True
    driver = Mock()
    driver.current_url = "https://www.linkedin.com/in/nino"
    driver.find_elements.side_effect = lambda _by, selector: (
        [message_box] if selector == locators["message_box"]["active"] else []
    )
    monkeypatch.setattr(message_sender.time, "sleep", lambda *_: None)

    found = message_sender._wait_for(
        driver, locators, "message_box", root=dialog
    )

    assert found is message_box
    driver.find_elements.assert_any_call(
        message_sender.By.CSS_SELECTOR, locators["message_box"]["active"]
    )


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
    driver.execute_script.assert_called_with(message_sender.MESSAGE_BOX_DISCOVERY_SCRIPT)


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


def test_message_dialog_locator_uses_stable_overlay_class():
    dialog = load_locators()["message_dialog"]
    assert dialog["by"] == "css"
    assert dialog["active"] == ".msg-overlay-conversation-bubble__content-wrapper"
    assert dialog["active"] in dialog["candidates"]


def test_open_message_composer_clicks_profile_action_then_uses_overlay(monkeypatch):
    driver = Mock()
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    button, dialog, composer = Mock(), Mock(), Mock()
    wait_for = Mock(side_effect=[button, composer])
    monkeypatch.setattr(message_sender, "_wait_for", wait_for)
    wait_for_optional = Mock(return_value=dialog)
    monkeypatch.setattr(message_sender, "_wait_for_optional", wait_for_optional)
    click = Mock()
    monkeypatch.setattr(message_sender, "_click", click)
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(message_sender, "ensure_not_blocked", lambda *_: None)

    result = message_sender._open_message_composer(driver, {}, contact)

    assert result == (dialog, composer)
    driver.get.assert_called_once_with(contact.profile_url)
    assert [call.args[2] for call in wait_for.call_args_list] == [
        "message_button", "message_box"
    ]
    wait_for_optional.assert_called_once_with(
        driver, {}, "message_dialog", timeout=2.0
    )
    assert wait_for.call_args_list[-1].kwargs["root"] is dialog
    click.assert_called_once_with(driver, button)


def test_open_message_composer_falls_back_when_bubble_wrapper_is_absent(monkeypatch):
    driver = Mock()
    contact = Contact("Nino Beridze", "https://linkedin.com/in/nino")
    button, composer = Mock(), Mock()
    wait_for = Mock(side_effect=[button, composer])
    monkeypatch.setattr(message_sender, "_wait_for", wait_for)
    monkeypatch.setattr(message_sender, "_wait_for_optional", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(message_sender, "_click", Mock())
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(message_sender, "ensure_not_blocked", lambda *_: None)

    dialog, message_box = message_sender._open_message_composer(driver, {}, contact)

    assert dialog is None
    assert message_box is composer
    assert wait_for.call_args_list[-1].kwargs["root"] is None


def test_open_message_composer_follows_profile_link_if_click_does_not_open_editor(
    monkeypatch,
):
    profile_url = "https://www.linkedin.com/in/nino/"
    compose_url = "https://www.linkedin.com/messaging/compose/?recipient=nino&interop=msgOverlay"
    driver = Mock(current_url=profile_url)
    contact = Contact("Nino Beridze", profile_url)
    button, composer = Mock(), Mock()
    button.get_attribute.return_value = compose_url
    wait_for = Mock(
        side_effect=[button, message_sender.MessageSendError("no editor"), composer]
    )
    monkeypatch.setattr(message_sender, "_wait_for", wait_for)
    monkeypatch.setattr(message_sender, "_wait_for_optional", lambda *args, **kwargs: None)
    monkeypatch.setattr(message_sender, "_click", Mock())
    monkeypatch.setattr(message_sender, "random_sleep", lambda *_: None)
    monkeypatch.setattr(message_sender, "ensure_not_blocked", lambda *_: None)

    assert message_sender._open_message_composer(driver, {}, contact) == (None, composer)
    assert driver.get.call_args_list == [call(profile_url), call(compose_url)]




def test_click_send_button_uses_enabled_configured_locator(monkeypatch):
    button = Mock()
    monkeypatch.setattr(
        message_sender, "_wait_for_enabled_send_button", lambda *_: button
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

"""Verify activation, exact text and scoped workflow effects without replay."""

from __future__ import annotations

from collections import deque
import re
from time import monotonic, sleep

from .models import ActionCandidate
from .agent_control import AGENTS, empty_message, message_field, message_matches
from .text_input import expected_after, utf16_length
from .web_navigation import WEB_OPERATIONS, site, web_url_matches


def editor_readiness(state: object) -> dict:
    """Expose bounded capability facts without document values, carets or handles."""

    return {"focused_window_available": state.focused_window_available,
            "field_count": len(state.text_fields),
            "can_type_count": sum(item.can_type for item in state.text_fields),
            **state.editor_diagnostics}


def note_body(state: object):
    """Bind creation to one writable Notes body, never a search field or guessed editor."""

    fields = [item for item in state.text_fields if item.bundle_id == "com.apple.Notes"
              and item.role == "AXTextArea" and (item.focusable or item.focused)
              and (item.selected_text_writable or item.keyboard_writable)]
    return fields[0] if len(fields) == 1 else None


def selected_notes(state: object) -> set[str]:
    """Use native selected-row identity independently of editor focus."""

    return {item.id for item in state.workflow_targets if item.kind == "note_selection"}


def same_created_note(desktop: object, created: object, state: object) -> bool:
    """Keep later focus/typing bound to the new note, even when the body handle is reused."""

    original, current = note_body(created), note_body(state)
    return bool(created.active == state.active and original and current
                and desktop.text.same_target(original, current, typing=False)
                and selected_notes(created) == selected_notes(state))


CLOCK = re.compile(r'\d:\d\d')  # playback times and clocks move on their own
SHOWN = ('AXRole', 'AXTitle', 'AXDescription', 'AXValue', 'AXSelected', 'AXChildren')
CONTENT_NODES, CONTENT_SECONDS = 1500, 0.4


def contents(text, window):
    """What the window shows, in order: its texts and its controls' names and values. Local only, never sent or saved.

    None when it could not all be read in time, so a cut-off reading is never mistaken for a change.
    """

    if window is None:
        return None
    shown, pending, deadline = [], deque([window]), monotonic() + CONTENT_SECONDS
    for _ in range(CONTENT_NODES):
        if not pending:
            break
        if monotonic() > deadline:
            return None
        role, *values, children = text.read_many(pending.popleft(), SHOWN)
        # Only what can be compared: native objects differ on every read.
        facts = tuple(v[:200] if isinstance(v, str) else v for v in values if isinstance(v, (str, int, float)))
        if any(isinstance(v, str) and v for v in facts) and not any(isinstance(v, str) and CLOCK.search(v) for v in facts) or role in CHECKED:
            shown.append((role, facts))
        pending.extend(list(children or ())[:300])
    return tuple(shown)


CHECKED = {'AXCheckBox', 'AXRadioButton', 'AXPopUpButton', 'AXTextField', 'AXTextArea'}


class Settled:
    """Whether the window now shows something else, and has stopped changing: an advert or a loading page keeps moving."""

    def __init__(self, text, window):
        self.text, self.window = text, window
        self.title = text.read(window, 'AXTitle') if window is not None else None
        self.start, self.last, self.since = contents(text, window), None, 0.0

    def changed(self):
        if self.start is None:
            return False
        now = contents(self.text, self.window)
        if now is None or now == self.start:
            self.last = None
            return False
        if now != self.last:
            self.last, self.since = now, monotonic()
            return False
        return monotonic() - self.since >= 0.3


def verify_action(desktop: object, action: ActionCandidate, before: object, timeout_seconds: float = 3,
                  *, observations: list | None = None, diagnostics: dict | None = None, cancel_event=None,
                  settled=None) -> bool:
    """Wait for preparation readiness or the exact effect, without replaying dispatch."""

    expected_bundle = action.parameters["bundle_identifier"]
    agent = desktop.request.agent_bundle == expected_bundle
    original = None
    expected_value = expected_caret = None
    if action.kind in {"TYPE_TEXT", "FOCUS_FIELD"}:
        original = next(item for item in before.text_fields if item.id == action.parameters["element_id"])
        if action.kind == "TYPE_TEXT":
            text = action.parameters["text"]
            if agent:
                if not empty_message(original, desktop.text):
                    return False
                expected_value = text
            else:
                expected_value = expected_after(original, text)
            expected_caret = (original.selection[0] + utf16_length(text), 0)
    if action.kind == "PRESS_CONTROL" and any(item.id == action.parameters["element_id"] and item.url
                                              for item in before.workflow_targets):
        timeout_seconds *= 2  # real pages often take longer than 3 s to commit a navigation
    deadline = monotonic() + timeout_seconds
    details = diagnostics if diagnostics is not None else {}
    while True:
        if cancel_event is not None and cancel_event.is_set():
            details["reason"] = "cancelled"
            return False
        state = desktop.snapshot()
        if observations is not None:
            observations[:] = [state]
        details.update(reason="effect_not_observed", editor_readiness=editor_readiness(state))
        if action.kind in {'KEYBOARD_ACTION', 'SCROLL'}:
            target = next(item for item in before.interaction_targets if item.id == action.parameters['element_id'])
            if desktop.interactions.verified(target, before, state):
                details['reason'] = ('agent_composer_cleared' if target.command == 'enter' and target.bundle in AGENTS.values()
                                     else 'native_command_effect_observed')
                return True
        if action.kind == "OPEN_ITEM" and state.document_url == action.parameters["url"]:
            details["reason"] = "destination_document_observed"
            return True
        if state.active and state.active.bundle_id == expected_bundle:
            if action.kind in {"OPEN_APP", "FOCUS_APP"}:
                menu_ready = action.parameters.get('continue_workflow') and any(
                    item.kind == 'find' or item.kind == 'control' and item.role == 'AXMenuItem' for item in state.workflow_targets)
                # Finder's Find menu and TextEdit's New menu work without an existing window.
                if agent:
                    if message_field(state.text_fields, desktop.text) and not state.editor_diagnostics.get('scan_limit_reached'):
                        details["reason"] = "agent_message_box_ready"
                        return True
                    details["reason"] = "agent_message_box_unavailable"
                elif state.focused_window_available or menu_ready or not (action.parameters.get("continue_typing") or action.parameters.get("continue_workflow")):
                    details["reason"] = "app_ready"
                    return True
            elif action.kind == "CREATE_NOTE":
                old_notes, new_notes = selected_notes(before), selected_notes(state)
                current = note_body(state)
                details["reason"] = "note_identity_unproven" if current else "note_body_missing_or_ambiguous"
                if current:
                    details.update(body_focused=current.focused, body_empty=current.value == "" if current.value is not None else None,
                                   caret_at_start=current.selection == (0, 0) if current.selection is not None else None)
                    previous = next((item for item in before.text_fields if item.id == current.id), None)
                    if len(new_notes) == 1 and new_notes != old_notes:
                        details["reason"] = "note_selection_changed"
                        return True
                    if previous is None and note_body(before) is not None and current.can_type and current.value == "" and current.selection == (0, 0) and not desktop.text.equal(note_body(before).element, current.element):
                        details["reason"] = "note_editor_changed"
                        return True
                    if current.can_type and current.value == "" and current.selection == (0, 0) and previous and (previous.value not in {None, ""} or not desktop.text.equal(previous.window, current.window)):
                        details["reason"] = "new_empty_body"
                        return True
            elif action.kind in WEB_OPERATIONS:
                details["reason"] = "browser_url_unobserved"
                if web_url_matches(action.parameters["url"], state.browser_url, search=action.kind == "SEARCH_WEB"):
                    details["reason"] = "browser_url_observed"
                    return True
                # Sites redirect; a browser already in front that left its page for the requested site did as asked.
                if (action.kind == "OPEN_WEBSITE" and before.active and before.active.bundle_id == expected_bundle and before.browser_url
                        and state.browser_url and state.browser_url != before.browser_url
                        and site(state.browser_url) == site(action.parameters["url"]) != site(before.browser_url)):
                    details["reason"] = "site_redirect_observed"
                    return True
            elif action.kind == "PREPARE_SEARCH":
                if any(item.kind == "query" for item in state.workflow_targets):
                    details["reason"] = "search_query_available"
                    return True
            elif action.kind == "PRESS_CONTROL":
                details["reason"] = "control_effect_unobserved"
                previous = next(item for item in before.workflow_targets if item.id == action.parameters["element_id"])
                if previous.role == 'AXWindow':
                    current = desktop.text.read(desktop.text.application(previous.pid), 'AXFocusedWindow')
                    if current and desktop.text.equal(current, previous.element) and desktop.text.read(current, 'AXTitle') == previous.label:
                        details['reason'] = 'requested_window_focused'
                        return True
                    if monotonic() >= deadline:
                        return False
                    sleep(0.05)
                    continue
                if previous.role == "AXMenuItem":
                    # TextEdit's File > New proves itself with a window that wasn't open before, holding an editor.
                    window = desktop.text.read(desktop.text.application(previous.pid), "AXFocusedWindow")
                    if (window is not None and not any(desktop.text.equal(window, old) for old in previous.windows)
                            and any(desktop.text.equal(item.window, window) for item in state.text_fields)):
                        details["reason"] = "new_window_observed"
                        return True
                    if monotonic() >= deadline:
                        return False
                    sleep(0.05)
                    continue
                current = next((item for item in state.workflow_targets if item.id == previous.id), None)
                application = desktop.text.application(previous.pid)
                same_window = desktop.text.equal(desktop.text.read(application, 'AXFocusedWindow'), previous.window)
                if previous.conversation and (desktop.request.title
                        or desktop.request.number):
                    title = str(desktop.text.read(previous.window, 'AXTitle') or '').casefold()
                    name = previous.label.casefold()
                    apps = ('claude',) if expected_bundle == AGENTS['claude'] else ('codex', 'chatgpt')
                    titles = {name} | {name + sep + app for sep in (' - ', ' — ', ' | ') for app in apps}
                    # Two distinct threads can share a title. Only selection identifies a numbered duplicate.
                    changed = (previous.window_title and title in titles and previous.window_title.casefold() not in titles
                               and not previous.ambiguous)
                    selected = (current and current.conversation and current.selected and not previous.selected
                                and previous.label == current.label and previous.url == current.url
                                and desktop.text.equal(previous.element, current.element))
                    # Claude marks no selection and keeps its window title, but its page moves to the chat's own URL.
                    navigated = (previous.url and state.browser_url != before.browser_url
                                 and web_url_matches(previous.url, state.browser_url))
                    if same_window and state.active.pid == previous.pid and (changed or selected or navigated):
                        details['reason'] = 'conversation_selected'
                        return True
                    if monotonic() >= deadline:
                        return False
                    sleep(0.05)
                    continue
                if previous.url:
                    if same_window and state.browser_url != before.browser_url and web_url_matches(previous.url, state.browser_url):
                        details['reason'] = 'link_destination_observed'
                        return True
                    if same_window and state.browser_url and before.browser_url and state.browser_url != before.browser_url:
                        details['reason'] = 'link_navigation_observed'  # redirects land elsewhere than the href
                        return True
                    # A link is verified by its destination, never unrelated editor changes.
                    if monotonic() >= deadline:
                        return False
                    sleep(0.05)
                    continue
                if same_window and state.browser_url and state.browser_url != before.browser_url:
                    details['reason'] = 'browser_navigation_observed'
                    return True
                if current and desktop.text.equal(previous.element, current.element) and desktop.text.equal(previous.window, current.window):
                    if current.selected != previous.selected or current.expanded != previous.expanded:
                        details["reason"] = "control_state_changed"
                        return True
                old_fields = {item.id for item in before.text_fields}
                # An AX rebuild also mints new IDs; a real new editor is a new element that took focus or a new window.
                if any(item.id not in old_fields
                       and not any(desktop.text.equal(item.element, old.element) for old in before.text_fields)
                       and (item.focused or not any(desktop.text.equal(item.window, old.window) for old in before.text_fields))
                       for item in state.text_fields):
                    details["reason"] = "editor_changed"
                    return True
                if state.document_url and state.document_url != before.document_url:
                    details["reason"] = "document_changed"
                    return True
                title = desktop.text.read(desktop.text.read(application, 'AXFocusedWindow'), 'AXTitle')
                if (state.active.pid == previous.pid and settled is not None and title and title != settled.title
                        and title.casefold() == previous.label.casefold()):
                    details["reason"] = "window_named_after_control"  # System Settings can replace its window while loading
                    return True
                if same_window and state.active.pid == previous.pid and settled is not None and settled.changed():
                    details["reason"] = "window_contents_changed"
                    return True
            elif action.kind in {"SEARCH", "SELECT_ITEM"}:
                identifier = action.parameters["element_id"]
                previous = next((item for item in before.workflow_targets if item.id == identifier), None)
                current = next((item for item in state.workflow_targets if item.id == identifier), None)
                if previous and current and desktop.text.equal(previous.element, current.element) and desktop.text.equal(previous.window, current.window):
                    if action.kind == "SEARCH" and current.value == action.parameters["text"]:
                        details["reason"] = "query_entered"
                        return True
                    if action.kind == "SELECT_ITEM" and current.selected and current.sole_selected and current.url == previous.url and current.identity == previous.identity:
                        details["reason"] = "sole_item_selected"
                        return True
            elif action.kind in {"TYPE_TEXT", "FOCUS_FIELD"}:
                current = next((item for item in state.text_fields if item.id == original.id), None)
                if agent and (state.editor_diagnostics.get('scan_limit_reached')
                              or message_field(state.text_fields, desktop.text) is not current):
                    current = None
                    details["reason"] = "agent_message_box_unavailable"
                if current and current.focused and desktop.text.same_target(original, current, typing=False):
                    if action.kind == "FOCUS_FIELD":
                        details["reason"] = "editor_focused"
                        return True
                    exact = message_matches(current, expected_value, desktop.text) if agent or expected_bundle in AGENTS.values() else current.value == expected_value
                    if exact and current.selection == expected_caret:
                        details["reason"] = "exact_insertion_observed"
                        return True
        if before is not None and state.active != before.active and action.kind not in {"OPEN_APP", "FOCUS_APP", "OPEN_ITEM"} | WEB_OPERATIONS:
            details["reason"] = "foreground_app_changed"
            return False
        if monotonic() >= deadline:
            return False
        if cancel_event is not None:
            cancel_event.wait(0.05)
        else:
            sleep(0.05)

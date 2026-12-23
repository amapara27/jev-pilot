"""Ground native editors and insert exact text without clipboard or submission keys."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Iterator
import unicodedata
from time import monotonic, sleep

import ApplicationServices as AX
from AppKit import NSAttributedString
from CoreFoundation import CFEqual
import Quartz

from .web_navigation import CLICK_BROWSERS
from .agent_control import AGENT_NODE_LIMIT, AGENTS, empty_message, prosemirror


MAX_VALUE_CHARACTERS = 65_536
MAX_NODES = 256
MAX_FIELDS = 32
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox"}
COLLECTION_ROLES = {"AXTable", "AXOutline", "AXList", "AXBrowser", "AXCollection"}
MENU_ROLES = {"AXMenuBar", "AXMenuBarItem", "AXMenu", "AXMenuItem"}


def native_true(value: object) -> bool:
    """Accept native Boolean true without requiring Python singleton identity."""

    return isinstance(value, (bool, int)) and value == 1


NO_ACCESS = ("This needs macOS Accessibility permission for the app you started Jev Pilot from. "
             "Run `jvpilot setup` to turn it on, then restart that app.")


class TextInputError(RuntimeError):
    """Display a local typing failure without exposing document contents."""

    def __init__(self, message: str, *, effect_sent: bool = False):
        super().__init__(message)
        self.effect_sent = effect_sent


# Text typed or keys pressed here run as shell commands; every guard uses this one set.
TERMINALS = frozenset({'com.apple.Terminal', 'com.googlecode.iterm2', 'com.cmuxterm.app', 'com.mitchellh.ghostty',
                       'dev.warp.Warp-Stable', 'net.kovidgoyal.kitty', 'com.github.wez.wezterm', 'org.alacritty',
                       'co.zeit.hyper', 'org.tabby'})


def utf16_length(text: str) -> int:
    """Use native UTF-16 units rather than Python code points for caret arithmetic."""

    return len(text.encode("utf-16-le")) // 2


def expected_insertion(value: str, selection: tuple[int, int], text: str) -> str:
    """Replace only a valid UTF-16 selection, rejecting split surrogate pairs."""

    start, length = selection
    units = value.encode("utf-16-le")
    if start < 0 or length < 0 or (start + length) * 2 > len(units):
        raise TextInputError("The editable field has an invalid caret or selection.")
    try:
        prefix = units[:start * 2].decode("utf-16-le")
        suffix = units[(start + length) * 2:].decode("utf-16-le")
    except UnicodeError as error:
        raise TextInputError("The selection splits a Unicode character.") from error
    return prefix + text + suffix


def expected_after(field, text):
    """What the box must hold after the insertion. Claude and Codex show a final break that is not part of the message."""

    agent = field.bundle_id in AGENTS.values() and field.selection[0] < len(field.value)
    return expected_insertion(field.value.removesuffix('\n') if agent else field.value, field.selection, text)


def unicode_chunks(text: str) -> Iterator[str]:
    """Keep surrogate pairs together in bounded paired keyboard events."""

    start = length = 0
    for index, character in enumerate(text):
        units = 2 if ord(character) > 0xFFFF else 1
        if length + units > 20:
            yield text[start:index]
            start, length = index, 0
        length += units
    if length:
        yield text[start:]


@dataclass(frozen=True)
class TextField:
    """Keep document text and AX handles local; expose only bounded targeting facts."""

    id: str
    pid: int
    bundle_id: str
    role: str
    label: str
    focused: bool
    focusable: bool
    selected_text_writable: bool
    keyboard_writable: bool
    value: str | None
    selection: tuple[int, int] | None
    element: object = field(compare=False, repr=False)
    window: object = field(compare=False, repr=False)

    @property
    def can_type(self) -> bool:
        """Only offer insertion when an exact baseline can be verified locally."""

        if not self.focused or self.value is None or self.selection is None:
            return False
        try:
            expected_insertion(self.value, self.selection, "")
        except (TextInputError, UnicodeError):
            return False
        if self.bundle_id in TERMINALS:
            # Never mistake a selection in Terminal's output for the input caret.
            return self.role == "AXTextArea" and self.selection == (utf16_length(self.value), 0)
        return self.selected_text_writable or self.keyboard_writable

    def provider_target(self) -> dict[str, object]:
        """Withhold document values, caret text, and native object handles from Jev."""

        return {
            "scope": "field", "element_id": self.id, "bundle_identifier": self.bundle_id,
            "process_identifier": self.pid, "role": self.role, "label": self.label,
            "focused": self.focused, "focusable": self.focusable, "can_type": self.can_type,
        }


class NativeText:
    """Read bounded AX fields and perform one guarded insertion or focus effect."""

    def __init__(self, *, ax=AX, quartz=Quartz, equal=CFEqual):
        self.ax, self.quartz, self.equal = ax, quartz, equal
        self.previous: tuple[TextField, ...] = ()
        self.next_id = 0
        self.scan_deadline = float("inf")
        self.scan_composer = False
        self.diagnostics: dict[str, object] = {}

    def count_reason(self, group: str, reason: str) -> None:
        """Count discovery failures without retaining labels or document contents."""

        counts = self.diagnostics.setdefault(group, {})
        counts[reason] = counts.get(reason, 0) + 1

    def read(self, element: object, name: str) -> object | None:
        """Treat unsupported/unreadable AX attributes as absent, not guessed values."""

        error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        return value if error == 0 else None

    def read_many(self, element: object, names: tuple) -> list:
        """Several attributes in one message to the app; absent or unreadable ones are None."""

        error, values = self.ax.AXUIElementCopyMultipleAttributeValues(element, names, 0, None)
        if error != 0 or values is None:
            return [None] * len(names)
        return [None if 'AXValue' in type(value).__name__ else value for value in values]

    def application(self, pid: int):
        """Recover an invalid app handle only through the same system-focused process."""

        ax = self.ax
        application = ax.AXUIElementCreateApplication(pid)
        ax.AXUIElementSetMessagingTimeout(application, 0.2)
        error, _ = ax.AXUIElementCopyAttributeValue(application, 'AXRole', None)
        self.application_resolution = {'source': 'pid', 'role_ax_error': int(error)}
        if error == 0:
            error, _ = ax.AXUIElementCopyAttributeValue(application, 'AXFocusedWindow', None)
            self.application_resolution['focused_window_ax_error'] = int(error)
        if error != AX.kAXErrorInvalidUIElement or not ax.AXIsProcessTrusted() or not all(
                hasattr(ax, name) for name in ('AXUIElementCreateSystemWide', 'AXUIElementGetPid')):
            return application
        system = ax.AXUIElementCreateSystemWide()
        ax.AXUIElementSetMessagingTimeout(system, 0.2)
        focus_error, focused = ax.AXUIElementCopyAttributeValue(system, 'AXFocusedApplication', None)
        self.application_resolution['focused_application_ax_error'] = int(focus_error)
        if focus_error == 0 and focused is not None:
            pid_error, focused_pid = ax.AXUIElementGetPid(focused, None)
            self.application_resolution['focused_pid_ax_error'] = int(pid_error)
            if pid_error == 0 and focused_pid == pid and self.read(focused, 'AXRole') == 'AXApplication':
                ax.AXUIElementSetMessagingTimeout(focused, 0.2)
                self.application_resolution['source'] = 'system_focused_pid_verified'
                return focused
        return application

    def settable(self, element: object, name: str) -> bool:
        """Check native write support before offering a focus or text operation."""

        error, writable = self.ax.AXUIElementIsAttributeSettable(element, name, None)
        return error == 0 and bool(writable)

    def safe_ancestry(self, element: object) -> bool:
        """Reject protected fields and descendants before ever reading their values."""

        current = element
        for _ in range(64):
            if monotonic() >= self.scan_deadline:
                return False
            role_error, raw_role = self.ax.AXUIElementCopyAttributeValue(current, "AXRole", None)
            subrole_error, raw_subrole = self.ax.AXUIElementCopyAttributeValue(current, "AXSubrole", None)
            absent = {AX.kAXErrorAttributeUnsupported, AX.kAXErrorNoValue}
            # AppKit menus, application roots and structural groups (e.g. Finder's toolbar search group) have no
            # meaningful subrole; secure, protected-content and parent checks below still apply to them.
            optional_subrole = role_error == 0 and raw_role in MENU_ROLES | {'AXApplication', 'AXGroup'} and subrole_error == AX.kAXErrorFailure
            if role_error != 0 or subrole_error not in absent | {0} and not optional_subrole:
                self.count_reason("ancestry_rejections", f"role_error_{role_error}_subrole_error_{subrole_error}")
                self.count_reason('ancestry_failure_roles', str(raw_role or 'unavailable')[:64])
                return False
            role = str(raw_role or "").casefold()
            subrole = str(raw_subrole or "").casefold()
            if "secure" in role + subrole or "password" in role + subrole:
                self.count_reason("ancestry_rejections", "secure_role")
                return False
            protected_error, protected = self.ax.AXUIElementCopyAttributeValue(current, "AXProtectedContent", None)
            if protected_error not in absent | {0}:
                self.count_reason("ancestry_rejections", f"protected_error_{protected_error}")
                return False
            if protected is not None and bool(protected):
                self.count_reason("ancestry_rejections", "protected_content")
                return False
            parent_error, parent = self.ax.AXUIElementCopyAttributeValue(current, "AXParent", None)
            if parent_error not in absent | {0}:
                self.count_reason("ancestry_rejections", f"parent_error_{parent_error}")
                return False
            if parent is None:
                return True
            current = parent
        return False

    def text_value(self, element, check):
        """Read bounded native text, proving nil empty bodies by character count."""

        error, value = self.ax.AXUIElementCopyAttributeValue(element, 'AXValue', None)
        check.update(value_ax_error=int(error), value_type=type(value).__name__[:64], value_source='unavailable')
        if error == 0 and isinstance(value, NSAttributedString):
            value = value.string()
            check['value_source'] = 'attributed_value'
        if error == 0 and isinstance(value, str):
            if len(value) <= MAX_VALUE_CHARACTERS:
                check['value_source'] = 'value' if check['value_source'] == 'unavailable' else check['value_source']
                return value
            return None
        count_error, count = self.ax.AXUIElementCopyAttributeValue(element, 'AXNumberOfCharacters', None)
        check['character_count_ax_error'] = int(count_error)
        check['character_count_type'] = type(count).__name__[:64]
        if count_error or not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= MAX_VALUE_CHARACTERS * 2:
            return None
        if count == 0:
            check['value_source'] = 'empty_character_count'
            return ''
        parameter = self.ax.AXValueCreate(self.ax.kAXValueCFRangeType, (0, count))
        if parameter is None:
            return None
        range_error, value = self.ax.AXUIElementCopyParameterizedAttributeValue(element, 'AXStringForRange', parameter, None)
        check['string_range_ax_error'] = int(range_error)
        if range_error == 0 and isinstance(value, str) and len(value) <= MAX_VALUE_CHARACTERS and utf16_length(value) == count:
            check['value_source'] = 'string_for_range'
            return value
        return None

    def inspect(self, element: object, pid: int, bundle_id: str, window: object, focused: object,
                *, identifier: str | None = None) -> TextField | None:
        """Retain focused text only after native availability and write checks."""

        role = self.read(element, "AXRole")
        if role not in TEXT_ROLES:
            return None
        is_focused = focused is not None and bool(self.equal(element, focused))
        enabled_error, enabled = self.ax.AXUIElementCopyAttributeValue(element, "AXEnabled", None)
        check = {"role": role, "focused": is_focused, "enabled_ax_error": int(enabled_error),
                 "enabled_value_type": type(enabled).__name__, "enabled_true": native_true(enabled)}
        checks = self.diagnostics.setdefault("text_field_checks", [])
        if len(checks) < MAX_FIELDS:
            checks.append(check)
        enabled_unsupported = enabled_error == AX.kAXErrorAttributeUnsupported
        if (enabled_error != 0 and not enabled_unsupported) or (enabled_error == 0 and not native_true(enabled)):
            reason = f"enabled_error_{enabled_error}" if enabled_error else "disabled_or_invalid_enabled"
            self.count_reason("excluded_text_fields", reason)
            return None
        if not self.safe_ancestry(element):
            return None
        observed_window = self.read(element, "AXWindow")
        if observed_window is not None and not self.equal(observed_window, window):
            self.count_reason("excluded_text_fields", "different_window")
            return None
        writable = self.settable(element, "AXSelectedText")
        keyboard = self.settable(element, "AXValue") or native_true(self.read(element, "AXEditable"))
        focusable = self.settable(element, "AXFocused")
        check.update(focusable=focusable, selected_text_writable=writable, keyboard_writable=keyboard)
        terminal = bundle_id == "com.apple.Terminal" and role == "AXTextArea"
        # Notes omits AXEnabled on its body. Only that specific unsupported
        # attribute may defer to positive write support; false/errors still block.
        # Terminal's special candidate allowance is not positive write evidence.
        if not (writable or keyboard or (terminal and not enabled_unsupported)):
            self.count_reason("excluded_text_fields", "no_write_support")
            return None
        check["availability_check"] = "write_support" if enabled_unsupported else "enabled_attribute"
        value, selection = None, None
        if is_focused:
            value = self.text_value(element, check)
            raw_range = self.read(element, "AXSelectedTextRange")
            if raw_range is not None:
                try:
                    success, native_range = self.ax.AXValueGetValue(raw_range, self.ax.kAXValueCFRangeType, None)
                    if success:
                        selection = (int(native_range[0]), int(native_range[1]))
                except (TypeError, ValueError):
                    pass
        if not is_focused:
            self.count_reason("unready_text_fields", "not_focused")
        elif value is None:
            self.count_reason("unready_text_fields", "unreadable_or_oversized_value")
        elif selection is None:
            self.count_reason("unready_text_fields", "missing_selection")
        else:
            try:
                expected_insertion(value, selection, "")
            except (TextInputError, UnicodeError):
                self.count_reason("unready_text_fields", "invalid_selection")
        if identifier is None:
            old = next((item for item in self.previous if item.pid == pid and self.equal(item.element, element)), None)
            if old:
                identifier = old.id
            else:
                identifier = f"field_{self.next_id}"
                self.next_id += 1
        labels = [self.read(element, name) for name in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXIdentifier")]
        label = next((item for item in labels if isinstance(item, str) and item), role)[:240]
        return TextField(identifier, pid, bundle_id, role, label, is_focused,
                         focusable, writable, keyboard or terminal,
                         value, selection, element, window)

    def recheck(self, field: TextField, application: object, window: object) -> TextField | None:
        """Rebuild a pinned focused field using the same checks as discovery."""

        self.scan_deadline = monotonic() + 0.5
        self.diagnostics = {}
        focused = self.read(application, "AXFocusedUIElement")
        if focused is None or not self.equal(focused, field.element):
            return None
        return self.inspect(field.element, field.pid, field.bundle_id, window, focused, identifier=field.id)

    def scan(self, pid: int, bundle_id: str, application: object, window: object) -> tuple[TextField, ...]:
        """Reach editor panes before broad lists consume the bounded scan budget."""

        self.scan_deadline = monotonic() + 2
        self.diagnostics = {"excluded_text_fields": {}, "unready_text_fields": {},
                            "protected_or_unreadable_nodes": 0, "deferred_collections": 0,
                            "queued_nodes_dropped": 0}
        focused = self.read(application, "AXFocusedUIElement")
        queue, deferred = deque([window]), deque()
        agent = bundle_id in AGENTS.values()
        composer = agent and self.scan_composer
        # A composer must be reachable through the visible window, even when focused.
        if not composer and focused is not None and self.read(focused, "AXRole") in TEXT_ROLES:
            queue.appendleft(focused)
        visited, fields = [], []
        # Electron sidebars can put the message box beyond the ordinary 256-node limit.
        limit = AGENT_NODE_LIMIT if agent else MAX_NODES
        if bundle_id in CLICK_BROWSERS and getattr(self, 'scan_forms', False):
            limit = 2048
        while (queue or deferred) and len(visited) < limit and len(fields) < MAX_FIELDS and monotonic() < self.scan_deadline:
            element = (queue or deferred).popleft()
            if element is None or any(self.equal(element, old) for old in visited):
                continue
            visited.append(element)
            # Walk only structural AX attributes in Electron. inspect checks the entire
            # ancestry before reading any field label, value or selection.
            if not agent and not self.safe_ancestry(element):
                self.diagnostics["protected_or_unreadable_nodes"] += 1
                continue
            role = self.read(element, "AXRole")
            if composer and role in {'AXStaticText', 'AXImage', 'AXButton', 'AXLink'}:
                continue
            if (agent or getattr(self, 'scan_forms', False)) and native_true(self.read(element, 'AXHidden')):
                continue
            # A text area's inline content is not another editor pane. Avoid
            # spending the discovery budget on every paragraph or attachment.
            if role in TEXT_ROLES:
                item = self.inspect(element, pid, bundle_id, window, focused)
                if item:
                    fields.append(item)
                continue
            children = None
            if role in COLLECTION_ROLES or role == "AXScrollArea":
                children = self.read(element, "AXVisibleChildren")
            if children is None:
                children = self.read(element, "AXChildren")
            if children is not None and not isinstance(children, str):
                destination = deferred if role in COLLECTION_ROLES else queue
                capacity = limit - len(destination)
                pending = children[:capacity]
                self.diagnostics["queued_nodes_dropped"] += max(0, len(children) - capacity)
                if role in COLLECTION_ROLES:
                    self.diagnostics["deferred_collections"] += 1
                    deferred.extend(pending)
                else:
                    # Depth-first container traversal reaches nested editors,
                    # while collection children remain behind sibling panes.
                    queue.extendleft(reversed(pending))
        self.diagnostics.update(visited_nodes=len(visited),
                                scan_limit_reached=bool(queue or deferred or self.diagnostics["queued_nodes_dropped"]
                                                        or monotonic() >= self.scan_deadline))
        self.previous = tuple(fields)
        return self.previous

    def same_target(self, before: TextField, after: TextField, *, typing: bool) -> bool:
        """Match native identity plus effect-relevant facts, including exact text/caret."""

        stable = (before.id, before.pid, before.bundle_id, before.role, before.label,
                  before.focusable, before.selected_text_writable, before.keyboard_writable)
        fresh = (after.id, after.pid, after.bundle_id, after.role, after.label,
                 after.focusable, after.selected_text_writable, after.keyboard_writable)
        same = stable == fresh and self.equal(before.element, after.element) and self.equal(before.window, after.window)
        if typing:
            same = same and after.can_type and before.focused == after.focused
            same = same and before.value == after.value and before.selection == after.selection
        return bool(same)

    def focus(self, target: TextField, guard: Callable[[], bool]) -> None:
        """Send a single AX focus request; verification is owned by the runtime."""

        if not target.focusable or not guard():
            raise TextInputError("The editable field is no longer available for focus.")
        error = self.ax.AXUIElementSetAttributeValue(target.element, "AXFocused", True)
        if error != 0:
            raise TextInputError(f"macOS did not confirm field focus (AX error {error}).", effect_sent=True)

    def key(self, pid: int, code: int, flags: int = 0) -> Callable[[], None]:
        """Prepare one key press; the returned function sends it. Every named key goes through here."""

        if not self.quartz.CGPreflightPostEventAccess():
            raise TextInputError('macOS denied event-posting permission.')
        events = [self.quartz.CGEventCreateKeyboardEvent(None, code, down) for down in (True, False)]
        if any(event is None for event in events):
            raise TextInputError('macOS could not create paired keyboard events.')
        for event in events:
            self.quartz.CGEventSetFlags(event, flags)

        def send():
            try:
                self.quartz.CGEventPostToPid(pid, events[0])
            finally:
                self.quartz.CGEventPostToPid(pid, events[1])  # never leave a key held down
        return send

    def insert(self, target: TextField, text: str, guard: Callable[[], bool], *, empty_value=False) -> None:
        """Replace AXSelectedText or send paired Unicode events, never replay errors."""

        if not target.can_type or not text:
            raise TextInputError("The focused field has no readable text/caret baseline.")
        from .followup import text_change
        text_change(self, target.element, target.pid, target.selection, text)  # what undo would put back
        if len(expected_insertion(target.value, target.selection, text)) > MAX_VALUE_CHARACTERS:
            raise TextInputError("The insertion exceeds the local document verification limit.")
        # Safari and Chromium can acknowledge AXSelectedText on a web text box without inserting text.
        safari_keyboard = target.bundle_id in CLICK_BROWSERS and target.role in {"AXTextField", "AXTextArea"} and target.keyboard_writable
        controls = [character for character in text if unicodedata.category(character) == "Cc" or character in "\u2028\u2029"]
        # Deliver ordinary ProseMirror input events without replacing the editor's full value.
        # It ignores AXSelectedText, empty or with a draft.
        agent_keyboard = (target.bundle_id in AGENTS.values() and not controls and target.keyboard_writable
                          and prosemirror(target, self))
        # An empty ProseMirror composer ignores AXSelectedText; its whole value keeps line breaks and posts no key.
        agent_value = (self.scan_composer and bool(controls) and target.role == "AXTextArea"
                       and empty_message(target, self) and prosemirror(target, self) and self.settable(target.element, "AXValue"))
        empty_value = empty_value or agent_value
        use_setter = empty_value or (target.selected_text_writable and not safari_keyboard and not agent_keyboard)
        if target.bundle_id in TERMINALS and controls:
            raise TextInputError("Terminal typing cannot contain submission or control characters.")
        if controls and (not use_setter or target.role != "AXTextArea"
                         or any(c not in "\n\t\u2028\u2029" for c in controls)):
            raise TextInputError("This field cannot insert multiline/control text without keyboard actions.")
        # For a composer the first event guard must see the empty baseline after event preparation.
        if (use_setter or not self.scan_composer) and not guard():
            raise TextInputError("The foreground or focused editor changed before insertion.")
        if use_setter:
            if empty_value and not agent_value and (target.value != '' or target.selection != (0, 0)):
                raise TextInputError('Whole-value insertion requires a verified empty message box.')
            # Setter failure may still have changed text. Never fall back after dispatch.
            error = self.ax.AXUIElementSetAttributeValue(target.element, "AXValue" if empty_value else "AXSelectedText", text)
            if error != 0:
                raise TextInputError(f"Text insertion was uncertain (AX error {error}); it was not retried.", effect_sent=True)
            if agent_value:
                # Codex applies the value ~60 ms later and leaves the caret at 0; place it after the prompt once it lands.
                deadline = monotonic() + 0.5
                while self.read(target.element, "AXValue") not in (text, text + "\n") and monotonic() < deadline:
                    sleep(0.02)
                self.ax.AXUIElementSetAttributeValue(target.element, "AXSelectedTextRange", self.ax.AXValueCreate(
                    self.ax.kAXValueCFRangeType, (utf16_length(text), 0)))
            return
        if not self.quartz.CGPreflightPostEventAccess():
            raise TextInputError("macOS has not granted keyboard event posting permission.")
        events = []
        for chunk in unicode_chunks(text):
            length = utf16_length(chunk)
            pair = [self.quartz.CGEventCreateKeyboardEvent(None, 0, down) for down in (True, False)]
            if any(event is None for event in pair):
                raise TextInputError("macOS could not create Unicode keyboard events.")
            for event in pair:
                self.quartz.CGEventSetFlags(event, 0)
                self.quartz.CGEventKeyboardSetUnicodeString(event, length, chunk)
            events.append(pair)
        sent = False
        for down, up in events:
            # Focus guards deliberately do not copy the document value per batch.
            if not guard():
                raise TextInputError("Focus changed during insertion; partial text was not retried.", effect_sent=sent)
            self.quartz.CGEventPostToPid(target.pid, down)
            self.quartz.CGEventPostToPid(target.pid, up)
            sent = True

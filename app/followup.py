"""Follow-ups on Jev Pilot's own last commands: do it again, "no, the second one", and undo.

Each command records what it changed as it changes it (text it typed, a control's earlier setting, the page, tab, app or
file it touched). Undo puts exactly that back after checking nothing has changed since; it never presses Command-Z on
the user's own work. Kept in memory for the session only, never sent to Jev or saved in a report.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
from time import monotonic, sleep

from AppKit import NSFileManager, NSURL
import Quartz

from .commands import ORDINAL, ORDINALS, ordinal
from .text_input import TextInputError
from .web_navigation import BROWSER_BUNDLES, browser_url

AGAIN = re.compile(r"(?:please\s+)?(?:do\s+(?:that|it|this)\s+again|(?:and\s+)?again|one\s+more\s+time|"
                   r"repeat\s+(?:that|it|the\s+last\s+(?:one|thing|command)))(?:\s+please)?[.!?]*", re.I)
UNDO_THAT = re.compile(r"(?:please\s+)?(?:undo\s+(?:that|it|this|the\s+last\s+(?:thing|command|step|one))|take\s+(?:that|it)\s+back)"
                       r"(?:\s+please)?[.!?]*", re.I)
UNDO = re.compile(r"(?:please\s+)?undo(?:\s+please)?[.!?]*", re.I)
CORRECT = re.compile(r"(?:no|nope|not\s+that(?:\s+one)?|wrong\s+one)[,.!]?\s+(?:(?:not\s+that(?:\s+one)?|that's\s+(?:wrong|not\s+it))[,.!]?\s+)?"
                     r"(?:i\s+meant?\s+|i\s+wanted\s+|try\s+|use\s+)?(?P<what>.+?)[.!?]*|i\s+meant\s+(?P<meant>.+?)[.!?]*", re.I)
NEIGHBOUR = re.compile(r"(?:(?:and|now|then)\s+)?(?:(?:open|click|play|try|go\s+to|show\s+me)\s+)?the\s+(?P<way>next|previous)\s+one[.!?]*", re.I)
MEMORY = 10  # commands that can be undone, newest last
SECONDS = 3.0
COMMAND = Quartz.kCGEventFlagMaskCommand
SHIFT = Quartz.kCGEventFlagMaskShift
# Browser commands, the shortcut each one is, and the command that reverses it.
KEYS = {'zoom_in': (24, COMMAND), 'zoom_out': (27, COMMAND), 'close_tab': (13, COMMAND), 'reopen_tab': (17, COMMAND | SHIFT),
        'new_tab': (17, COMMAND), 'back': (33, COMMAND), 'forward': (30, COMMAND), 'next_tab': (30, COMMAND | SHIFT),
        'previous_tab': (33, COMMAND | SHIFT)}
INVERSE = {'zoom_in': 'zoom_out', 'zoom_out': 'zoom_in', 'close_tab': 'reopen_tab', 'reopen_tab': 'close_tab',
           'new_tab': 'close_tab', 'back': 'forward', 'forward': 'back', 'next_tab': 'previous_tab', 'previous_tab': 'next_tab'}


def kind(goal):
    """Which follow-up a request is, or None: 'again', 'undo', 'undo_word' (the single word), 'correct', 'next', 'previous'."""

    goal = goal.strip()
    if AGAIN.fullmatch(goal):
        return 'again'
    if UNDO_THAT.fullmatch(goal):
        return 'undo'
    if UNDO.fullmatch(goal):
        return 'undo_word'
    neighbour = NEIGHBOUR.fullmatch(goal)
    if neighbour:
        return neighbour['way']
    if CORRECT.fullmatch(goal):
        return 'correct'
    return None


# What one command changed
class Change:
    """One thing a command changed. still(): unchanged since; restore(): put it back; back(): it is back."""

    lasting = ''  # why it can't be taken back, said plainly
    nothing = False  # recorded, but nothing to put back (select all, copy)
    kept = False  # read back exactly as it was

    def seal(self):
        """Read the state after the command; False when this changed nothing."""
        return True

    def still(self):
        return True

    def restore(self, desktop):
        pass

    def back(self):
        return True


def _value(text, node, name='AXValue'):
    value = text.read(node, name)
    return value if isinstance(value, (str, int, float)) else None


@dataclass(eq=False)
class TextChange(Change):
    text: object
    node: object
    pid: int
    before: str
    caret: tuple | None = None  # where the change began, so a correction types in the same place
    typed: str | None = None    # what Jev Pilot typed, for "do that again" and "no, I meant X" without asking Jev
    after: str | None = None
    what = 'the text'

    def seal(self):
        self.after = _value(self.text, self.node)
        return isinstance(self.after, str) and self.after != self.before

    def still(self):
        return _value(self.text, self.node) == self.after

    def restore(self, desktop):
        ax = self.text.ax
        ax.AXUIElementSetAttributeValue(self.node, 'AXFocused', True)
        if ax.AXUIElementSetAttributeValue(self.node, 'AXValue', self.before):
            raise TextInputError('The earlier text could not be put back.', effect_sent=False)
        if self.caret is not None:
            ax.AXUIElementSetAttributeValue(self.node, 'AXSelectedTextRange', ax.AXValueCreate(ax.kAXValueCFRangeType, self.caret))

    def back(self):
        return _value(self.text, self.node) in (self.before, self.before + '\n')


STATES = ('AXValue', 'AXSelected', 'AXMenuItemMarkChar')
SETTINGS = {'AXCheckBox', 'AXPopUpButton', 'AXSlider', 'AXRadioButton', 'AXMenuItem', 'AXTab', 'AXRow', 'AXCell', 'AXIncrementor'}


@dataclass(eq=False)
class ControlChange(Change):
    """A checkbox, pop-up, slider, radio button, tab, row or ticked menu item, and the one it replaced in its group."""

    text: object
    node: object
    pid: int
    role: str
    before: tuple
    sibling: object = None  # the member of its group that was chosen before
    after: tuple | None = None

    @property
    def what(self):
        return 'that setting'

    label: str = ''
    window: object = None

    def facts(self):
        if self.text.read(self.node, 'AXRole') is None and self.window is not None:
            self.node = _again(self.text, self.window, self.role, self.label) or self.node  # the page drew it again
        return tuple(_value(self.text, self.node, name) for name in STATES)

    def seal(self):
        self.after = self.facts()
        deadline = monotonic() + (1 if self.role in SETTINGS else 0)
        while self.after == self.before and monotonic() < deadline:
            sleep(0.1)  # a web page's pop-up reports its new value a moment late
            self.after = self.facts()
        if self.text.read(self.node, 'AXRole') is None:
            return False  # gone with its menu or page: the pop-up it set, or the page change, records what happened
        return self.after != self.before

    def still(self):
        return self.facts() == self.after

    @property
    def kept(self):
        # A setting that is still there and reads as before was left as it was; a button or link may act unseen.
        ticked = self.role != 'AXMenuItem' or bool(self.before[2])  # a menu item is a setting only when it shows a tick
        return self.role in SETTINGS and ticked and self.after == self.before and self.text.read(self.node, 'AXRole') is not None

    def restore(self, desktop):
        text, ax = self.text, self.text.ax
        if self.sibling is not None:
            if self.role in {'AXRow', 'AXCell'}:
                error = ax.AXUIElementSetAttributeValue(self.sibling, 'AXSelected', True)
            else:
                error = ax.AXUIElementPerformAction(self.sibling, 'AXPress')
        elif self.role == 'AXPopUpButton':
            error = self._choose(str(self.before[0]))
        elif isinstance(self.before[0], (int, float)) and self.role != 'AXCheckBox':
            start = _value(text, self.node)
            error = ax.AXUIElementSetAttributeValue(self.node, 'AXValue', self.before[0])
            deadline = monotonic() + 0.6
            while not error and _value(text, self.node) == start and monotonic() < deadline:
                sleep(0.1)
            if error or _value(text, self.node) == start:
                # A slider that takes no value, or takes it and ignores it (YouTube's seek bar), moves by its own steps.
                down, error = start > self.before[0], 0
                for _ in range(60):
                    current = _value(text, self.node)
                    if not isinstance(current, (int, float)) or (current <= self.before[0] if down else current >= self.before[0]):
                        break
                    error = ax.AXUIElementPerformAction(self.node, 'AXDecrement' if down else 'AXIncrement')
                    if error:
                        break
                    sleep(0.15)
                    self.step = max(getattr(self, 'step', 0), abs(_value(text, self.node) - current))
        elif self.role in {'AXRow', 'AXCell'} and self.before[1] is not None:
            error = ax.AXUIElementSetAttributeValue(self.node, 'AXSelected', bool(self.before[1]))
        else:
            error = ax.AXUIElementPerformAction(self.node, 'AXPress')  # a checkbox or switch flips back
        if error:
            raise TextInputError('The earlier setting could not be put back.', effect_sent=False)

    def _choose(self, title):
        """Open the pop-up and pick the item it showed before."""

        ax, read = self.text.ax, self.text.read
        for _ in range(2):  # a web page's menu sometimes doesn't open on the first press
            if ax.AXUIElementPerformAction(self.node, 'AXPress'):
                return 1
            deadline, seen = monotonic() + 1.5, False
            while monotonic() < deadline:
                menus = [child for child in read(self.node, 'AXChildren') or () if read(child, 'AXRole') == 'AXMenu']
                items = [item for menu in menus for item in read(menu, 'AXChildren') or () if read(item, 'AXTitle') == title]
                if not menus:  # a web page's pop-up opens its menu elsewhere in the window
                    items = [item for item in [_again(self.text, read(self.node, 'AXWindow'), 'AXMenuItem', title)] if item is not None]
                if len(items) == 1 and seen:
                    error = ax.AXUIElementPerformAction(items[0], 'AXPress')
                    if error != -25202:  # an item from a menu that was just rebuilt is gone: look again
                        return error
                seen = len(items) == 1
                sleep(0.3 if seen else 0.05)  # found twice, 0.3 s apart: a menu still being drawn drops a press
            ax.AXUIElementPerformAction(self.node, 'AXCancel')
            self.text.key(self.pid, 53, 0)()  # Escape: a web page's menu ignores AXCancel and stays open, holding the app
            sleep(0.3)
        return 1

    def back(self):
        now = self.facts()
        if self.sibling is not None:
            return now != self.after
        if isinstance(self.before[0], (int, float)) and isinstance(now[0], (int, float)) and self.role != 'AXCheckBox':
            return abs(now[0] - self.before[0]) <= getattr(self, 'step', 0)  # a step can pass the earlier value
        if self.role == 'AXPopUpButton' or isinstance(self.before[0], (int, float)):
            return now[0] == self.before[0]
        return now == self.before


@dataclass(eq=False)
class StyleChange(Change):
    """Bold, bigger and the like on selected text: the app's own Undo puts it back, used only when nothing changed since."""

    text: object
    node: object
    pid: int
    before: str | None
    value: str | None
    after: str | None = None
    what = 'the formatting'

    def seal(self):
        from .generic import _style
        self.after = _style(self.text, self.node)
        return self.after != self.before

    def still(self):
        from .generic import _style
        return _style(self.text, self.node) == self.after and _value(self.text, self.node) == self.value

    def restore(self, desktop):
        deadline = monotonic() + 1
        while not self.back() and monotonic() < deadline:
            sleep(0.1)  # the button that set it may have been pressed back already; the text redraws a moment later
        if self.back():
            return
        item = _menu_item(self.text, self.pid, lambda title: title.casefold().startswith('undo'))
        if item is None or self.text.ax.AXUIElementPerformAction(item, 'AXPress'):
            raise TextInputError('The formatting could not be put back.', effect_sent=False)

    def back(self):
        from .generic import _style
        return _style(self.text, self.node) == self.before


def _name(text, node):
    return str(text.read(node, 'AXTitle') or text.read(node, 'AXDescription') or '')


def _again(text, window, role, label, limit=3000):
    """The one control in the window with this role and name, or None."""

    if not label:
        return None
    found, pending = [], [window]
    for _ in range(limit):
        if not pending:
            break
        node = pending.pop()
        if text.read(node, 'AXRole') == role and _name(text, node) == label:
            found.append(node)
        pending.extend(text.read(node, 'AXChildren') or ())
    return found[0] if len(found) == 1 else None


def _menu_item(text, pid, wanted):
    """The app's Edit menu item whose title `wanted` accepts."""

    bar = text.read(text.application(pid), 'AXMenuBar')
    for top in text.read(bar, 'AXChildren') or ():
        for menu in text.read(top, 'AXChildren') or ():
            for item in text.read(menu, 'AXChildren') or ():
                title = str(text.read(item, 'AXTitle') or '')
                if title and wanted(title) and text.read(item, 'AXEnabled') is not False:
                    return item
    return None


@dataclass(eq=False)
class KeyChange(Change):
    """A browser command (zoom, tabs, back) reversed by its opposite command."""

    text: object
    pid: int
    command: str
    times: int = 1
    what = 'that'

    def restore(self, desktop):
        code, flags = KEYS[INVERSE[self.command]]
        for _ in range(self.times):
            self.text.key(self.pid, code, flags)()
            sleep(0.3)


OPPOSITE = {121: 116, 116: 121, 125: 126, 126: 125, 115: 119, 119: 115}  # page down/up, arrows, home/end


@dataclass(eq=False)
class KeysChange(Change):
    """Scrolling sent as keys (Chromium): the opposite keys."""

    text: object
    pid: int
    keys: tuple
    what = 'the scroll position'

    def restore(self, desktop):
        for code in self.keys:
            self.text.key(self.pid, code)()
            sleep(0.05)


@dataclass(eq=False)
class ScrollChange(Change):
    text: object
    node: object  # the scroll bar
    pid: int
    before: float
    after: float | None = None
    what = 'the scroll position'

    def seal(self):
        self.after = _value(self.text, self.node)
        return isinstance(self.after, (int, float)) and abs(self.after - self.before) > 1e-3

    def still(self):
        now = _value(self.text, self.node)
        return isinstance(now, (int, float)) and abs(now - self.after) < 0.02

    def restore(self, desktop):
        if self.text.ax.AXUIElementSetAttributeValue(self.node, 'AXValue', self.before):
            raise TextInputError('The earlier scroll position could not be put back.', effect_sent=False)

    def back(self):
        now = _value(self.text, self.node)
        return isinstance(now, (int, float)) and abs(now - self.before) < 0.02


@dataclass(eq=False)
class WheelChange(Change):
    """Scrolling where there is no scroll bar to read: the same wheel turns, the other way."""

    desktop: object
    element: object
    pid: int
    direction: int
    what = 'the scroll position'

    def restore(self, desktop):
        from .generic import _wheel
        _wheel(desktop, self.element, -self.direction)


@dataclass(eq=False)
class PageChange(Change):
    text: object
    window: object
    pid: int
    before: str
    after: str
    what = 'the page'

    def url(self):
        return browser_url(self.text, self.window)

    def still(self):
        # ponytail: a redirect that lands after the load wait reads as "changed since"; a settle window if that shows up
        return self.url() == self.after

    def restore(self, desktop):
        start = self.url()
        for command in ('back', 'forward'):  # the earlier page is behind, unless the command itself went back
            self.text.key(self.pid, *KEYS[command])()
            deadline = monotonic() + SECONDS
            while monotonic() < deadline and self.url() == start:
                sleep(0.1)
            if self.url() != start:
                return

    def back(self):
        deadline = monotonic() + SECONDS
        while monotonic() < deadline and self.url() != self.before:
            sleep(0.1)
        if self.url() != self.before:
            return False
        _loaded(self.text, self.window, deadline + SECONDS)  # the next command reads this page
        return True


def _loaded(text, window, deadline):
    """Wait until the window's pages say they finished loading, and a moment more for their lists to be drawn."""

    pages, pending = [], [window]
    for _ in range(200):
        if not pending:
            break
        node = pending.pop()
        if text.read(node, 'AXRole') == 'AXWebArea':
            pages.append(node)
            continue
        pending.extend(text.read(node, 'AXChildren') or ())
    while monotonic() < deadline and any(text.read(page, 'AXLoaded') is False for page in pages):
        sleep(0.1)
    sleep(0.5)


@dataclass(eq=False)
class TabChange(Change):
    """Tabs the command opened (closed again) or closed (reopened)."""

    text: object
    window: object
    pid: int
    before: int
    after: int
    what = 'the tabs'

    def count(self):
        from .generic import _tabs
        return len(_tabs(self.text, self.window)) or 1

    def still(self):
        return self.count() == self.after

    def restore(self, desktop):
        command = 'close_tab' if self.after > self.before else 'reopen_tab'
        for _ in range(abs(self.after - self.before)):
            self.text.key(self.pid, *KEYS[command])()
            sleep(0.4)

    def back(self):
        deadline = monotonic() + SECONDS
        while monotonic() < deadline and self.count() != self.before:
            sleep(0.1)
        return self.count() == self.before


@dataclass(eq=False)
class AppChange(Change):
    """The app that was in front comes back. An app is never quit."""

    desktop: object
    bundle: str
    what = 'the app in front'

    def restore(self, desktop):
        desktop.open_with(self.bundle)

    def back(self):
        front = self.desktop.frontmost()
        return front is not None and str(front.bundleIdentifier() or '') == self.bundle


@dataclass(eq=False)
class FileChange(Change):
    """A renamed file gets its earlier name; a new folder goes to the Trash while still empty."""

    folder: Path
    old: str | None
    new: str
    inode: int
    what = 'the file'

    def still(self):
        path = self.folder / self.new
        try:
            info = path.stat()
        except OSError:
            return False
        if info.st_ino != self.inode or self.old and (self.folder / self.old).exists():
            return False
        return bool(self.old) or path.is_dir() and not any(path.iterdir())

    def restore(self, desktop):
        path = self.folder / self.new
        if self.old:
            os.rename(path, self.folder / self.old)
            return
        url = NSURL.fileURLWithPath_(str(path))
        ok, _, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(url, None, None)
        if not ok:
            raise TextInputError('The new folder could not be moved to the Trash.', effect_sent=False)

    def back(self):
        return not (self.folder / self.new).exists() and (not self.old or (self.folder / self.old).exists())


@dataclass(eq=False)
class Lasting(Change):
    lasting: str = "I can't tell how to take that back"


class Nothing(Change):
    nothing = True


# Recording, while a command runs
def record(text, change):
    """Add one change to the running command's record, if one is being kept."""

    journal = getattr(text, 'journal', None)
    if journal is not None:
        journal.append(change)


def text_change(text, node, pid, caret=None, typed=None):
    value = _value(text, node)
    if isinstance(value, str):
        record(text, TextChange(text, node, pid, value, caret, typed))


def control_change(text, node, pid, role):
    """Before a press or a new value: how the control and its group look now."""

    if getattr(text, 'journal', None) is None or node is None:
        return
    if role == 'AXMenuItem' and text.read(text.read(text.read(node, 'AXParent'), 'AXParent'), 'AXRole') not in {'AXMenuBarItem', 'AXMenuItem'}:
        return  # a pop-up's menu, not the menu bar: the pop-up records the choice, and these items flicker as it closes
    before = tuple(_value(text, node, name) for name in STATES)
    sibling = None
    if role in {'AXRadioButton', 'AXTab', 'AXRow', 'AXCell', 'AXMenuItem', 'AXButton'}:
        group = text.read(text.read(node, 'AXParent'), 'AXChildren') or ()
        chosen = [other for other in group if not text.equal(other, node) and (
            text.read(other, 'AXMenuItemMarkChar') if role == 'AXMenuItem'
            else text.read(other, 'AXSelected') is True or role == 'AXRadioButton' and _value(text, other) == 1)]
        sibling = chosen[0] if len(chosen) == 1 else None
    window = text.read(node, 'AXWindow') if role != 'AXMenuItem' else None
    focused = text.read(text.application(pid), 'AXFocusedUIElement')
    if focused is not None and text.read(focused, 'AXRole') in {'AXTextArea', 'AXTextField'}:
        from .generic import _style
        style = _style(text, focused)
        if style is not None:  # recorded first, so undo presses the control back before reaching for the app's Undo
            record(text, StyleChange(text, focused, pid, style, _value(text, focused)))
    record(text, ControlChange(text, node, pid, role, before, sibling, label=_name(text, node), window=window))


def lasting(text, why):
    record(text, Lasting(lasting=why))


def interaction(text, target):
    """Before an old-loop keyboard, menu or scroll command."""

    from .agent_control import AGENTS
    command = target.command
    if getattr(text, 'journal', None) is None:
        return
    if command in INVERSE:
        record(text, KeyChange(text, target.pid, command))
    elif command == 'enter' and target.bundle in AGENTS.values():
        lasting(text, "A sent message can't be taken back")
    elif command in {'select_all', 'select_last_sentence', 'copy', 'find', 'address_bar'}:
        record(text, Nothing())
    elif target.editor is not None:
        text_change(text, target.editor.element, target.pid)
    elif command.startswith('scroll_') and target.bar is not None and not target.keys and isinstance(target.value, (int, float)):
        record(text, ScrollChange(text, target.bar, target.pid, target.value))
    elif target.keys and all(code in OPPOSITE for code in target.keys):
        record(text, KeysChange(text, target.pid, tuple(OPPOSITE[code] for code in reversed(target.keys))))


@dataclass
class Scene:
    """What a whole command can change outside one control: the app in front, its page and tabs, a Finder folder."""

    bundle: str | None = None
    pid: int | None = None
    window: object = None
    url: str | None = None
    tabs: int = 0
    tab: int | None = None  # which one is in front
    folder: Path | None = None
    files: dict = field(default_factory=dict)


def scene(desktop):
    from .generic import _tabs
    text, front = desktop.text, desktop.frontmost()
    if front is None:
        return Scene()
    bundle, pid = str(front.bundleIdentifier() or ''), int(front.processIdentifier())
    window = text.read(text.application(pid), 'AXFocusedWindow')
    now = Scene(bundle, pid, window)
    if window is None:
        return now
    if bundle in BROWSER_BUNDLES:
        shown = _tabs(text, window)
        now.url, now.tabs = browser_url(text, window), len(shown) or 1
        now.tab = shown.index(True) if True in shown else None
    elif bundle == 'com.apple.finder':
        now.folder = _folder(text, window)
        if now.folder is not None:
            try:
                now.files = {entry.name: entry.inode() for entry in os.scandir(now.folder) if not entry.name.startswith('.')}
            except OSError:
                now.folder = None
    return now


def _folder(text, window):
    """The folder the front Finder window shows. Finder names it to no one but AppleScript (one-time Automation prompt)."""

    try:
        out = subprocess.run(['osascript', '-e', 'tell application "Finder" to get POSIX path of (target of front Finder window as alias)'],
                             capture_output=True, text=True, timeout=2)
    except subprocess.TimeoutExpired:
        return None
    path = Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    return path if path is not None and path.is_dir() else None


def differences(desktop, before, after, keyed):
    """The whole-command changes, in the order undo should reverse them last."""

    found, text = [], desktop.text
    same = before.window is not None and after.window is not None and before.pid == after.pid and text.equal(before.window, after.window)
    if same and before.url and not keyed:
        if after.tabs != before.tabs:
            found.append(TabChange(text, after.window, after.pid, before.tabs, after.tabs))
        elif after.url and after.url != before.url and after.tab == before.tab:  # ponytail: a tab switch isn't undone, add when asked
            _loaded(text, after.window, monotonic() + SECONDS)  # a redirect lands first, so the page it ends on is the command's
            found.append(PageChange(text, after.window, after.pid, before.url, browser_url(text, after.window) or after.url))
    if before.folder and before.folder == after.folder and before.files != after.files:
        gone = {name: ino for name, ino in before.files.items() if name not in after.files}
        for name, ino in after.files.items():
            if name in before.files:
                continue
            old = next((was for was, number in gone.items() if number == ino), None)
            found.append(FileChange(before.folder, old, name, ino))
    if before.bundle and after.bundle != before.bundle:
        found.append(AppChange(desktop, before.bundle))
    return found


@dataclass
class Done:
    """One command Jev Pilot carried out, and how to take it back."""

    goal: str
    report: dict
    changes: list
    scene: list


def chosen(report):
    """The last thing the command picked: its label, list position and any typed or searched words."""

    label = position = words = None
    for step in report.get('steps', ()):
        decision = step.get('decision') or {}
        semantic = decision.get('semantic') or {}
        target = semantic.get('target') or {}
        if step.get('effect_sent'):
            label = target.get('label') or label
            position = target.get('position', position)
            parameters = (decision.get('selected_candidate') or {}).get('parameters') or {}
            words = (semantic.get('payload') or {}).get('text') or parameters.get('text') or parameters.get('query') or words
    return label, position, words


def corrected(goal, previous, report, position=None):
    """The last command with what it picked swapped for what the correction names; None when it can't be said."""

    label, picked, words = chosen(report)
    match = CORRECT.fullmatch(goal.strip())
    what = (match['what'] or match['meant']).strip() if match else ''
    number = position or ordinal(what) or ('last' if re.search(r'\blast\b', what, re.I) and re.search(r'\bone\b', what, re.I) else None)
    if number:
        old = ORDINAL.search(previous)
        if number == 'last' or not old or not 1 <= number <= len(ORDINALS):
            return None, number
        return previous[:old.start()] + ORDINALS[number - 1] + previous[old.end():], number
    what = re.sub(r'^(?:the\s+)?', '', what) if not words else what
    if words and words in previous:
        return previous.replace(words, what.strip('"“”'), 1), None
    if label:
        from .generic import words as content
        named = content(label)
        spots = [m for m in re.finditer(r"[\w'’]+", previous) if content(m[0]) & named]
        if spots:
            return previous[:spots[0].start()] + what + previous[spots[-1].end():], None
    return None, None


def typed(done):
    """The words a command only typed, or None: those can be typed again without asking Jev."""

    if done is None or done.scene or not done.changes or not all(isinstance(c, TextChange) and c.typed for c in done.changes):
        return None
    steps = done.report.get('steps') or ()
    if not steps or any(((step.get('decision') or {}).get('semantic') or {}).get('operation') != 'TYPE_TEXT' for step in steps):
        return None  # it did more than type (a click first, say): run it again in full
    return ''.join(change.typed for change in done.changes)


def type_here(desktop, words):
    """Type into the box that has the cursor, through the shared insertion checks, and confirm the exact result."""

    from .text_input import expected_after
    text, front = desktop.text, desktop.frontmost()
    if front is None:
        raise TextInputError('No app is in front; nothing was typed.')
    pid = int(front.processIdentifier())
    application = text.application(pid)
    node, window = text.read(application, 'AXFocusedUIElement'), text.read(application, 'AXFocusedWindow')
    text.scan_deadline = monotonic() + 0.5
    field = text.inspect(node, pid, str(front.bundleIdentifier() or ''), window, node) if node is not None else None
    if field is None or not field.can_type:
        raise TextInputError('No text box has the cursor; nothing was typed.')
    expected = expected_after(field, words)
    text.insert(field, words, lambda: text.equal(text.read(application, 'AXFocusedUIElement'), node))
    deadline = monotonic() + 1
    while _value(text, node) not in (expected, expected + '\n'):
        if monotonic() > deadline:
            raise TextInputError('The typed text was not observed in the box; it was not retried.', effect_sent=True)
        sleep(0.05)


def undo(desktop, done, cancel_event=None):
    """Put back everything one command changed. Returns (outcome, reason, effect_sent)."""

    stuck = next((change for change in done.changes + done.scene if change.lasting), None)
    if stuck is not None:
        return 'unsupported', f'{stuck.lasting}, so nothing was changed.', False
    moved = next((change for change in done.changes + done.scene if not change.still()), None)
    if moved is not None:
        return 'unsupported', f'{moved.what[0].upper() + moved.what[1:]} has changed since, so it was left alone.', False
    sent = False
    # Controls and text first, newest first; then pages, tabs, files and the app in front, which the command changed around them.
    for change in [*reversed(done.changes), *done.scene]:
        if cancel_event is not None and cancel_event.is_set():
            return 'cancelled', 'Stopped while undoing; what was already put back stays.', sent
        pid = getattr(change, 'pid', None)
        if pid is not None:
            front = desktop.frontmost()
            if front is None or int(front.processIdentifier()) != pid:
                bundle = next((str(app.bundleIdentifier()) for app in desktop.workspace.runningApplications()
                               if int(app.processIdentifier()) == pid), None)
                if bundle is None:
                    return 'incomplete', 'The app it happened in has closed; nothing further was put back.', sent
                desktop.open_with(bundle)
        try:
            change.restore(desktop)
        except TextInputError as error:
            return 'incomplete', f'{error} Nothing further was changed.', sent or error.effect_sent
        sent = True
        deadline = monotonic() + SECONDS
        while not change.back() and monotonic() < deadline:
            sleep(0.1)
        if not change.back():
            return 'incomplete', f'{change.what[0].upper() + change.what[1:]} did not go back as expected; nothing further was changed.', sent
    return 'completed', f'Undid “{done.goal}”.', sent

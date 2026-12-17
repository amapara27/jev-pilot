"""Ground generic AXPress controls plus stricter Notes/Finder workflows in live native state."""

from collections import deque, Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from time import monotonic
from urllib.parse import unquote, urlparse

from Foundation import NSDate, NSRunLoop, NSURL

from .agent_control import AGENT_NODE_LIMIT, AGENTS
from .text_input import TextInputError, native_true, COLLECTION_ROLES
from .web_navigation import CHROMIUM_CLICK_BROWSERS, CLICK_BROWSERS, normalize_web_url


NOTES = "com.apple.Notes"
FINDER = "com.apple.finder"
TEXTEDIT = "com.apple.TextEdit"
# Only menus that hold scoped workflow commands are opened (Notes New Note, Finder Open and Search, TextEdit New).
WORKFLOW_MENUS = {NOTES: {"file"}, FINDER: {"file", "edit"}, TEXTEDIT: {"file"}}
WORKFLOW_KINDS = {"CREATE_NOTE", "PREPARE_SEARCH", "SEARCH", "SELECT_ITEM", "OPEN_ITEM", "PRESS_CONTROL"}


def file_identity(url):
    """Resolve only local files, keeping identity and changes bound to the decision."""

    parsed = urlparse(str(url or ""))
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
        return None
    # Finder exposes file-reference URLs (/.file/id=...), which only Foundation maps to a path.
    if parsed.path.startswith("/.file/"):
        native = NSURL.URLWithString_(str(url)).filePathURL()
        if native is None:
            return None
        parsed = urlparse(str(native.absoluteString()))
    try:
        path = Path(unquote(parsed.path)).resolve(strict=True)
        info = path.stat()
    except (OSError, ValueError):
        return None
    return path.as_uri(), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


@dataclass(frozen=True)
class WorkflowTarget:
    """Keep native handles and file facts local; send only bounded targeting metadata."""

    id: str
    kind: str
    pid: int
    bundle_id: str
    label: str
    element: object = field(compare=False, repr=False)
    window: object = field(compare=False, repr=False)
    selected: bool = False
    url: str | None = None
    identity: tuple | None = None
    value: str | None = field(default=None, repr=False)
    ambiguous: bool = False
    role: str = ""
    sole_selected: bool = False
    expanded: bool | None = None
    web: bool = False
    result: bool = False
    conversation: bool = False
    window_title: str = field(default='', repr=False)
    windows: tuple = field(default=(), compare=False, repr=False)  # open windows before TextEdit's File > New

    def provider_target(self):
        """Build target facts; the outgoing request strips Finder and link URLs (safety reads them locally)."""

        return {"scope": "control" if self.kind == "control" else "finder_item", "bundle_identifier": self.bundle_id,
                "process_identifier": self.pid, "label": self.label, "url": self.url, "in_web": self.web,
                "selected": self.selected, "sole_selected": self.sole_selected, "ambiguous": self.ambiguous,
                "role": self.role}


class NativeWorkflows:
    """Observe bounded native controls and dispatch one guarded app-specific effect."""

    def __init__(self, text):
        self.text = text
        self.previous = ()
        self.next_id = 0
        self.diagnostics = {}

    def sole_selection(self, node):
        """Require one native collection selection; opening must never affect other files."""

        current = self.text.read(node, "AXParent")
        for _ in range(16):
            if current is None or monotonic() >= self.text.scan_deadline:
                return False
            rows = self.text.read(current, "AXSelectedRows")
            if rows is None:
                rows = self.text.read(current, "AXSelectedChildren")
            if rows is not None:
                return len(rows) == 1 and bool(self.text.equal(rows[0], node))
            current = self.text.read(current, "AXParent")
        return False

    def _web_label(self, node):
        """Read only visible static text inside an otherwise unnamed link or button."""

        text, parts = self.text, []
        pending = deque([node])
        remaining = 17
        while pending:
            child = pending.popleft()
            remaining -= 1
            if child is not node:
                if not text.safe_ancestry(child) or native_true(text.read(child, 'AXHidden')):
                    continue
                role = text.read(child, 'AXRole')
                if role == 'AXStaticText':
                    value = text.read(child, 'AXValue')
                    if isinstance(value, str) and value.strip():
                        parts.append(value.strip())
                if role not in {'AXGroup', 'AXHeading', 'AXParagraph'}:
                    continue
            children = text.read(child, 'AXChildren') or ()
            if len(children) + len(pending) > remaining:
                return ''
            pending.extendleft(reversed(children))
        label = ' '.join(parts)
        return label if len(label) <= 240 else ''

    def scan(self, pid, bundle, application, window, *, web_controls=False, numbering=False, titles=False):
        """Discover exact English menu actions, search fields and visible URL-backed items."""

        text, ax = self.text, self.text.ax
        menu_error, menu = ax.AXUIElementCopyAttributeValue(application, 'AXMenuBar', None)
        self.diagnostics = {'menu_bar_ax_error': int(menu_error), 'query_field_checks': []}
        queue = deque((node, False) for node in ([menu, window] if bundle in {FINDER, TEXTEDIT} else [window, menu]))
        deferred = deque()
        visited, found, selected_notes = [], [], []
        truncated = False
        agent_click = web_controls and bundle in AGENTS.values()
        sidebar_only = agent_click and titles and not numbering
        web_roles = {'AXButton', 'AXLink'}
        if sidebar_only and bundle == AGENTS['claude']:
            web_roles = {'AXLink'}
        elif agent_click and not titles:
            web_roles = {'AXButton'}
        check_renderer = web_controls and bundle in CHROMIUM_CLICK_BROWSERS
        window_title = str(text.read(window, 'AXTitle') or '')[:240] if agent_click and window is not None else ''
        # Only web pages need the big budget; a native window's named control is within 256 nodes.
        big = web_controls and (bundle in CLICK_BROWSERS or agent_click)
        limit = AGENT_NODE_LIMIT if agent_click else 2048 if big else 256
        deadline = monotonic() + (3 if big else 1)
        text.scan_deadline = deadline
        if titles and window is not None:
            windows = text.read(application, 'AXWindows') or ()
            if len(windows) > 64:
                raise TextInputError('Too many windows to identify the requested title.')
            for candidate in windows:
                if not text.safe_ancestry(candidate) or text.read(candidate, 'AXMinimized'):
                    continue
                title = text.read(candidate, 'AXTitle')
                if title and len(title) <= 240 and 'AXRaise' in (ax.AXUIElementCopyActionNames(candidate, None)[1] or ()):
                    old = next((item for item in self.previous if item.role == 'AXWindow' and item.pid == pid
                                and text.equal(item.element, candidate)), None)
                    if not old:
                        self.next_id += 1
                    found.append(WorkflowTarget(old.id if old else f'window_{self.next_id}', 'control', pid,
                                                bundle, str(title)[:240], candidate, window, role='AXWindow'))
        while (queue or deferred) and len(visited) < limit and monotonic() < deadline:
            if not queue:
                queue, deferred = deferred, deque()
            node, in_web = queue.popleft()
            if node is None or any(text.equal(node, old) for old in visited):
                continue
            visited.append(node)
            role = text.read(node, "AXRole")
            if agent_click:
                if role in {'AXMenuBar', 'AXStaticText', 'AXTextField', 'AXTextArea'}:
                    continue
                if sidebar_only and (text.read(node, 'AXSubrole') == 'AXLandmarkMain'
                        or 'thread-scroll-container' in (text.read(node, 'AXDOMClassList') or ())):
                    continue
            in_web = in_web or role == 'AXWebArea'
            if in_web and not (agent_click or web_controls and bundle in CLICK_BROWSERS):
                continue
            if web_controls and native_true(text.read(node, 'AXHidden')):
                continue
            browser_page = in_web and not agent_click
            label = ''
            press = available = False
            if not (browser_page or agent_click) or role in web_roles:
                # Walk web containers by role alone. Check the full ancestry before reading labels or values.
                if not text.safe_ancestry(node):
                    continue
                label = next((str(value) for attr in ('AXTitle', 'AXDescription')
                              if isinstance(value := text.read(node, attr), str) and value.strip()), '')[:240]
                if role == 'AXMenuBarItem' and label.casefold() not in WORKFLOW_MENUS.get(bundle, ()):
                    continue
                enabled_error, enabled = ax.AXUIElementCopyAttributeValue(node, "AXEnabled", None)
                error, actions = ax.AXUIElementCopyActionNames(node, None)
                if browser_page and check_renderer and (enabled_error == -25205 or native_true(enabled)):
                    # The renderer can publish names before AXPress. Poll only the first enabled control.
                    check_renderer = False
                    if error or 'AXPress' not in (actions or ()):
                        until = min(deadline, monotonic() + 0.5)
                        while (error or 'AXPress' not in (actions or ())) and monotonic() < until:
                            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
                            error, actions = ax.AXUIElementCopyActionNames(node, None)
                        # Refresh ancestry, name and enabled state after waiting.
                        visited.pop()
                        queue.appendleft((node, in_web))
                        continue
                press = error == 0 and "AXPress" in (actions or ())
                available = (enabled_error == 0 and native_true(enabled)) or (enabled_error == -25205 and press)
                if (browser_page or agent_click) and available and press and not label:
                    label = self._web_label(node)
                if numbering and not label and role in {'AXButton', 'AXLink'}:
                    label = 'Unnamed button' if role == 'AXButton' else 'Unnamed link'
            kind, url, identity, value, element = None, None, None, None, node
            if bundle == NOTES and role in {"AXTable", "AXOutline", "AXList"}:
                rows = list(text.read(node, "AXSelectedRows") or ())[:32]
                selected_notes.extend(rows)
                queue.extendleft((row, in_web) for row in rows[:max(0, 256 - len(queue))])
            if bundle == NOTES and role == "AXRow" and (native_true(text.read(node, "AXSelected")) or any(text.equal(node, row) for row in selected_notes)):
                kind, label = "note_selection", "Selected note"
            if available and press and role in {"AXMenuItem", "AXButton", "AXLink"}:
                # Menu items are never generic controls: their labels carry history, bookmark and file
                # titles, and a full menu tree floods Jev's request (152 TextEdit items).
                if not browser_page and role == "AXButton" and label and not text.read(node, "AXURL") and not text.read(node, "AXFilename"):
                    kind = "control"
                if browser_page and label and not text.read(node, "AXFilename"):
                    raw_url = text.read(node, 'AXURL')
                    raw_url = raw_url.absoluteString() if hasattr(raw_url, 'absoluteString') else raw_url
                    url = normalize_web_url(raw_url) if raw_url else None
                    if role == 'AXButton' and not raw_url or url:
                        kind = 'control'
                if agent_click and titles and role == 'AXLink' and label and not text.read(node, 'AXFilename'):
                    destination = text.read(node, 'AXURL')
                    destination = destination.absoluteString() if hasattr(destination, 'absoluteString') else destination
                    url = normalize_web_url(destination) if destination else None
                    if url and (bundle != AGENTS['claude'] or re.fullmatch(r'/chat/[^/]+/?', urlparse(url).path)):
                        kind = 'control'
                if bundle == TEXTEDIT and role == "AXMenuItem" and label.casefold() == "new":
                    kind, label = "control", "New Document"
                elif bundle == NOTES and label.casefold() == "new note":
                    kind = "new_note"
                elif bundle == FINDER and label.casefold() in {"find", "find…", "find...", "search"}:
                    # Newer Finder moved File > Find (⌘F) to Edit > Search.
                    kind = "find"
                elif bundle == FINDER and label.casefold() == "open":
                    kind = "open"
            if bundle == FINDER and role in {"AXTextField", "AXComboBox", "AXSearchField"} and (enabled_error == -25205 or enabled_error == 0 and native_true(enabled)):
                search = role == 'AXSearchField' or text.read(node, "AXSubrole") == "AXSearchField" or label.casefold() in {"search", "search text", "search field"}
                check = {'role': role, 'enabled_ax_error': int(enabled_error)}
                raw_value = text.text_value(node, check) if search else None
                if search and len(self.diagnostics['query_field_checks']) < 32:
                    self.diagnostics['query_field_checks'].append(check)
                if search and text.settable(node, "AXValue") and isinstance(raw_value, str) and len(raw_value) <= 4096:
                    kind, value = "query", raw_value
            if bundle == FINDER and role in {"AXRow", "AXCell", "AXButton", "AXImage"}:
                resolved = file_identity(text.read(node, "AXURL"))
                if resolved and text.settable(node, "AXSelected") and available:
                    kind, (url, identity) = "item", resolved
                    # Finder's AX title/description can include a full private path.
                    label = Path(unquote(urlparse(url).path)).name[:240]
            if bundle == FINDER and role == "AXTextField" and text.read(node, "AXFilename"):
                # List view puts the file URL on the name field, but its row holds the selection; sidebars have no filename.
                row = node
                for _ in range(3):
                    row = text.read(row, "AXParent") if row is not None else None
                    if row is not None and text.read(row, "AXRole") == "AXRow":
                        break
                resolved = file_identity(text.read(node, "AXURL"))
                if (resolved and available and row is not None and text.read(row, "AXRole") == "AXRow"
                        and text.safe_ancestry(row) and text.settable(row, "AXSelected")):
                    kind, (url, identity), element, value = "item", resolved, row, None
                    label = Path(unquote(urlparse(url).path)).name[:240]
            new_document = kind == "control" and role == "AXMenuItem"
            if kind and (window is not None or bundle == FINDER and kind == 'find' or new_document):
                old = next((item for item in self.previous if item.pid == pid and text.equal(item.element, element)), None)
                identifier = old.id if old else f"workflow_{self.next_id}"
                if not old:
                    self.next_id += 1
                conversation = (agent_click and in_web and kind == 'control'
                                and (bundle != AGENTS['claude'] or role == 'AXLink')
                                and self.conversation_control(node))
                selected = native_true(text.read(element, "AXSelected"))
                if conversation:
                    selected |= text.read(element, 'AXARIACurrent') in ('page', 'true')
                found.append(WorkflowTarget(identifier, kind, pid, bundle, label, element, window,
                                            selected, url, identity, value, role=role,
                                            sole_selected=self.sole_selection(element) if kind == "item" else False,
                                            expanded=native_true(text.read(node, "AXExpanded")) if kind == "control" and text.read(node, "AXExpanded") is not None else None,
                                            conversation=conversation,
                                            window_title=window_title,
                                            result=bool(browser_page and role == 'AXLink' and self.result_link(node)),
                                            web=in_web, windows=tuple(text.read(application, "AXWindows") or ()) if new_document else ()))
            # Document text and paragraph children never contribute workflow candidates.
            if role in {"AXTextArea", "AXTextField"}:
                continue
            # TextEdit's submenus (Open Recent) hold file names, never the New command.
            if bundle == TEXTEDIT and role == "AXMenuItem":
                continue
            # Closed menus report no visible children, so only collections/scroll areas prefer them (as in text_input).
            children = text.read(node, "AXVisibleChildren") if role in COLLECTION_ROLES or role == "AXScrollArea" else None
            if children is None:
                children = text.read(node, "AXChildren")
            capacity = max(0, limit - len(queue) - len(deferred))
            truncated |= len(children or ()) > capacity
            pending = [(child, in_web) for child in list(children or ())[:capacity]]
            if role in COLLECTION_ROLES and not browser_page:
                # Finder's sidebar comes first in the tree and would spend the scan budget before any file.
                # ponytail: about ten files fit in the 256-node budget; scan name cells only if that's too few.
                if bundle == FINDER and role == "AXOutline" and label.casefold() != "sidebar":
                    deferred.extendleft(reversed(pending))
                else:
                    deferred.extend(pending)
            else:
                queue.extendleft(reversed(pending))
        truncated |= monotonic() >= deadline
        # Multiple AX representations of the same URL are one item, not duplicate files.
        deduplicated = {}
        for item in found:
            key = (item.kind, item.url) if item.kind == "item" else item.id
            if key not in deduplicated or item.selected:
                deduplicated[key] = item
        found = list(deduplicated.values())
        # TextEdit's open panel repeats New Document as a button; the menu command is the one offer.
        if any(item.kind == "control" and item.role == "AXMenuItem" for item in found):
            found = [item for item in found if item.kind != "control" or item.role == "AXMenuItem" or item.label != "New Document"]
        counts = Counter((item.kind, item.label.casefold()) for item in found if item.kind in {'item', 'control'})
        found = [replace(item, ambiguous=counts[(item.kind, item.label.casefold())] > 1
                         or (web_controls and item.kind == 'control' and item.role != 'AXMenuItem' and bool(queue or deferred or truncated)))
                 if item.kind in {'item', 'control'} else item for item in found]
        self.previous = tuple(found)
        self.diagnostics.update(visited_nodes=len(visited), scan_limit_reached=bool(queue or deferred or truncated),
                                control_count=sum(item.kind in {'control', 'find', 'open', 'new_note'} for item in found),
                                query_count=sum(item.kind == 'query' for item in found))
        return self.previous

    def conversation_control(self, node):
        """Limit title matches to chat navigation, away from message actions."""

        text = self.text
        # Codex nests a Recents row 8-9 groups below its "Chat history" landmark; the web area still bounds the walk.
        for _ in range(16):
            if node is None or text.read(node, 'AXRole') == 'AXWebArea':
                break
            if text.read(node, 'AXSubrole') in {'AXLandmarkNavigation', 'AXLandmarkComplementary'}:
                return True
            if text.read(node, 'AXRole') in {'AXList', 'AXGroup', 'AXOutline'}:
                name = text.read(node, 'AXDescription') or text.read(node, 'AXTitle') or ''
                if re.search(r'\b(chats?|conversations?|threads?|sidebar|history|recents?)\b', str(name), re.I):
                    return True
            node = text.read(node, 'AXParent')
        return False

    def result_link(self, node):
        """Recognize heading links, excluding ordinary navigation links."""

        text = self.text
        if any(text.read(child, 'AXRole') == 'AXHeading' for child in list(text.read(node, 'AXChildren') or ())[:12]):
            return True
        parent = text.read(node, 'AXParent')
        for _ in range(4):
            if parent is None or text.read(parent, 'AXRole') == 'AXWebArea':
                break
            if text.read(parent, 'AXRole') == 'AXHeading':
                return True
            parent = text.read(parent, 'AXParent')
        return False

    def same_target(self, original, current):
        """Reject changed controls, windows, query baselines, selection or file identity."""

        same_window = (original.window is current.window if original.window is None or current.window is None
                       else self.text.equal(original.window, current.window))
        return original == current and self.text.equal(original.element, current.element) and same_window

    def execute(self, action, state, guard):
        """Send one prevalidated AX operation; uncertain effects never get a fallback."""

        target = next(item for item in state.workflow_targets if item.id == action.parameters["element_id"])
        ax = self.text.ax
        if not guard():
            raise TextInputError('The foreground app changed before the workflow; no effect was sent.')
        if target.role == 'AXWindow':
            error = ax.AXUIElementPerformAction(target.element, 'AXRaise')
        elif action.kind == "SEARCH":
            q = self.text.quartz
            if not q.CGPreflightPostEventAccess() or not self.text.settable(target.element, 'AXFocused'):
                raise TextInputError('Finder search cannot receive focus or Return; no query was entered.')
            events = [q.CGEventCreateKeyboardEvent(None, 36, down) for down in (True, False)]
            if any(event is None for event in events):
                raise TextInputError('macOS could not create Finder search Return events.')
            error = ax.AXUIElementSetAttributeValue(target.element, 'AXFocused', True)
            if error:
                raise TextInputError('Finder search could not receive focus.', effect_sent=True)
            error = ax.AXUIElementSetAttributeValue(target.element, "AXValue", action.parameters["text"])
            application = self.text.application(target.pid)
            if error or not guard() or not self.text.equal(self.text.read(application, 'AXFocusedWindow'), target.window) or not self.text.equal(self.text.read(application, 'AXFocusedUIElement'), target.element) or self.text.read(target.element, 'AXValue') != action.parameters['text']:
                raise TextInputError('Finder search changed before submission; Return was not sent.', effect_sent=True)
            for event in events:
                q.CGEventSetFlags(event, 0)
            try:
                q.CGEventPostToPid(target.pid, events[0])
            finally:
                q.CGEventPostToPid(target.pid, events[1])
        elif action.kind == "SELECT_ITEM":
            error = ax.AXUIElementSetAttributeValue(target.element, "AXSelected", True)
        else:
            if action.kind == "OPEN_ITEM":
                target = next(item for item in state.workflow_targets if item.id == action.parameters["open_control_id"])
            error = ax.AXUIElementPerformAction(target.element, "AXPress")
        if error:
            raise TextInputError(f"The app-specific Accessibility effect failed ({int(error)}); it was not retried.", effect_sent=True)

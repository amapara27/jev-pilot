"""Observe live app/editor/control targets and guard their native effects."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from time import monotonic

from AppKit import NSApplicationActivationPolicyRegular, NSWorkspace, NSWorkspaceOpenConfiguration
from ApplicationServices import kAXErrorNoValue
from Foundation import NSDate, NSRunLoop, NSBundle, NSURL

from .commands import SELECT_FILE, normalized_label
from .targeting import display_numbers, numbered_item, scoped_menu
from .models import ActionCandidate, Request
from .agent_control import AGENTS, agent_prompt, empty_message, message_field, message_matches
from .window_layout import layout_steps
from .decision import MAX_CHOICE_OPTIONS
from .semantics import SemanticError, SemanticMenu, TYPING_START, extract_payloads, requested_click, required_workflow_operations
from .text_input import NativeText, TextField, TextInputError, native_true, utf16_length
from .workflows import NativeWorkflows, WorkflowTarget, WORKFLOW_KINDS, TEXTEDIT, file_identity
from .verification import selected_notes
from .app_catalog import APP_ALIASES, APPLICATION_ROOTS, discover_applications
from .web_navigation import (SITE_NAMES, BROWSER_BUNDLES, CHROMIUM_CLICK_BROWSERS, CLICK_BROWSERS, SEARCH_SITES, WEB_OPERATIONS,
                             browser_url, normalize_web_url)
from .generic import execute as generic_execute
from .interactions import QUOTES, NativeInteractions, InteractionTarget, TAB_COMMANDS, WINDOW_COMMANDS, TEXT_COMMANDS

# Apps with built-in spoken aliases stay offered (typing and Notes flows need them); other installed apps stay local.
STOCK_APPS = {bundle for _, bundle, _ in APP_ALIASES}


@dataclass(frozen=True)
class AppState:
    """A running app's stable native identity and display name."""

    name: str
    bundle_id: str
    pid: int


@dataclass(frozen=True)
class DesktopState:
    """Compact native facts used to ground semantic choices and recheck effects."""

    active: AppState | None
    running: tuple[AppState, ...]
    ax_trusted: bool
    focused_window_available: bool
    text_fields: tuple[TextField, ...] = ()
    editor_diagnostics: dict[str, object] = field(default_factory=dict)
    workflow_targets: tuple[WorkflowTarget, ...] = ()
    document_url: str | None = None
    browser_url: str | None = None
    interaction_targets: tuple[InteractionTarget, ...] = ()

    def provider_state(self) -> dict[str, object]:
        """Send only the active app; candidates already describe named targets."""

        return {
            "active_application": _app_dict(self.active) if self.active else None,
            "accessibility_trusted": self.ax_trusted,
            "focused_window_available": self.focused_window_available,
        }


def _app_dict(app: AppState) -> dict[str, object]:
    return {"name": app.name, "bundle_identifier": app.bundle_id, "process_identifier": app.pid}


class DesktopError(RuntimeError):
    """A safe-to-display local macOS action or observation failure."""

    def __init__(self, message, *, handoff=False):
        super().__init__(message)
        self.handoff = handoff  # nothing was found or sent, so the generic loop may try


class MacDesktop:
    """Ground AX editors locally and execute only fresh, validated app/text effects."""

    request = Request()  # replaced at the start of every request

    def __init__(self, *, workspace=None, text=None, application_roots=APPLICATION_ROOTS) -> None:
        self.workspace = workspace if workspace is not None else NSWorkspace.sharedWorkspace()
        self.text = text if text is not None else NativeText()
        self.workflows = NativeWorkflows(self.text)
        self.interactions = NativeInteractions(self.text)
        self.applications = discover_applications(application_roots)

    def application_catalog(self, state: DesktopState | None = None) -> tuple:
        """Combine discovered bundles, running apps and familiar installed aliases."""

        catalog = {bundle: (name, bundle, aliases) for name, bundle, aliases in APP_ALIASES}
        catalog.update({item[1]: item for item in getattr(self, "applications", ())})
        if state is not None:
            for app in state.running + ((state.active,) if state.active else ()):
                name, bundle, aliases = catalog.get(app.bundle_id, (app.name, app.bundle_id, ()))
                catalog[bundle] = (name, bundle, tuple(sorted({*aliases, app.name.casefold()})))
        # Preserve every owner so the ambiguity check also covers the spoken spelling.
        for bundle, (name, _, aliases) in catalog.items():
            if {'chatgpt', 'chat gpt'}.intersection(aliases):
                catalog[bundle] = (name, bundle, tuple(sorted({*aliases, 'chatgpt', 'chat gpt'})))
        # The Codex bundle can be installed under the display name ChatGPT.
        for alias, bundle in AGENTS.items():
            if bundle in catalog:
                name, _, aliases = catalog[bundle]
                catalog[bundle] = (name, bundle, tuple(sorted({*aliases, alias})))
        # ponytail: an app uninstalled mid-session stays listed until chosen, when validate_action rechecks it.
        # Misses are never remembered, so a new install shows up.
        installed = self.__dict__.setdefault("_installed", set())
        installed.update(bundle for bundle in catalog if bundle not in installed
                         and self.workspace.URLForApplicationWithBundleIdentifier_(bundle) is not None)
        return tuple(item for bundle, item in catalog.items() if bundle in installed)

    def application_aliases(self) -> dict[str, str]:
        """Expose only unique installed aliases to early speech-prefix recognition."""

        owners = {}
        for _, bundle, aliases in self.application_catalog():
            for alias in aliases:
                owners.setdefault(alias, set()).add(bundle)
        return {alias: next(iter(bundles)) for alias, bundles in owners.items() if len(bundles) == 1}

    def default_browser(self) -> str | None:
        """Ask Launch Services for the current HTTPS handler without opening a URL."""

        if not hasattr(self.workspace, "URLForApplicationToOpenURL_"):
            return None
        url = self.workspace.URLForApplicationToOpenURL_(NSURL.URLWithString_("https://example.com/"))
        bundle = NSBundle.bundleWithURL_(url) if url is not None else None
        return str(bundle.bundleIdentifier()) if bundle and bundle.bundleIdentifier() else None

    def frontmost(self):
        """Read the frontmost app after a zero-wait main run-loop pass.

        NSWorkspace refreshes frontmostApplication only when the run loop runs; this CLI otherwise
        pumps it only during its own activations, so app switches between goals went unseen."""

        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.date())
        return self.workspace.frontmostApplication()

    def keyboard_app_pid(self):
        """Ask Accessibility which app has the keyboard, independently of NSWorkspace's cached front app."""

        ax = self.text.ax
        if not all(hasattr(ax, name) for name in ('AXUIElementCreateSystemWide', 'AXUIElementGetPid')):
            return None
        system = ax.AXUIElementCreateSystemWide()  # no timeout here: on this element it would change every AX call
        error, focused = ax.AXUIElementCopyAttributeValue(system, 'AXFocusedApplication', None)
        if error != 0 or focused is None:
            return None
        error, pid = ax.AXUIElementGetPid(focused, None)
        return int(pid) if error == 0 else None

    def checked_frontmost(self):
        """Refresh the front app until both macOS readings agree; report a disagreement that lasts."""

        deadline = monotonic() + 0.5
        while True:
            native = self.frontmost()
            pid = self.keyboard_app_pid()
            if native is None or pid is None or pid == int(native.processIdentifier()):
                return native, 'agreed'
            if monotonic() >= deadline:
                break
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
        # A background panel such as Spotlight can hold the keyboard without being an app the user switched to.
        regular = any(int(app.processIdentifier()) == pid and app.activationPolicy() == NSApplicationActivationPolicyRegular
                      for app in self.workspace.runningApplications())
        return native, 'disagreed' if regular else 'panel'

    def _renderer_ready(self, application, limit=400):
        """The first link or button inside the focused window's page reports AXPress."""

        queue, seen, read = [(self.text.read(application, 'AXFocusedWindow'), False)], 0, self.text.read
        while queue and seen < limit:
            node, web = queue.pop(0)
            seen += 1
            role = read(node, 'AXRole')
            web = web or role == 'AXWebArea'
            if web and role in {'AXLink', 'AXButton'}:
                error, actions = self.text.ax.AXUIElementCopyActionNames(node, None)
                return error == 0 and 'AXPress' in (actions or ())
            queue.extend((child, web) for child in read(node, 'AXChildren') or ())
        return False

    def enable_chromium_actions(self, application, pid):
        """Chromium can expose page labels before enabling its renderer actions."""

        enabled = self.text.read(application, 'AXEnhancedUserInterface')
        if enabled is None or native_true(enabled):
            return
        self.text.ax.AXUIElementSetAttributeValue(application, 'AXEnhancedUserInterface', True)
        # Chromium reports NotImplemented even when it accepts the flag and debounces mode changes.
        deadline = monotonic() + 0.5
        while not native_true(self.text.read(application, 'AXEnhancedUserInterface')):
            if monotonic() >= deadline:
                break
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
        else:
            # The renderer publishes labels before actions; wait until a page control offers AXPress (2.25 s cap).
            deadline = monotonic() + 2.25
            while not self._renderer_ready(application) and monotonic() < deadline:
                NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.1))
        front = self.frontmost()
        if front is None or int(front.processIdentifier()) != pid:
            raise DesktopError('The browser changed while preparing Accessibility actions. No action was sent.')

    def snapshot(self) -> DesktopState:
        """Observe native app/window facts and bounded, locally retained AX editors."""

        frontmost, front_app_check = self.checked_frontmost()
        if frontmost is None:
            raise DesktopError("No frontmost application is available.")
        active = self._app(frontmost)
        running = self.running_apps()
        ax = self.text.ax
        trusted = bool(ax.AXIsProcessTrusted())
        focused = False
        fields = ()
        diagnostics = {'front_app_check': front_app_check}
        workflow_targets, document_url, current_browser_url = (), None, None
        if trusted:
            application = self.text.application(active.pid)
            if (front_app_check == 'agreed' and active.bundle_id in CHROMIUM_CLICK_BROWSERS
                    and (self.request.named_click or self.request.field
                         or self.request.agent_bundle == active.bundle_id
                         # Without it Chromium's text bounds fall back to the page origin; scrolls are proven by them.
                         or any(command.startswith('scroll_') for command in self.request.commands))):
                self.enable_chromium_actions(application, active.pid)
            if active.bundle_id in AGENTS.values() and getattr(self, '_electron_pid', None) != active.pid:
                # Some Electron versions already expose the tree and reject this optional hint.
                result = ax.AXUIElementSetAttributeValue(application, 'AXManualAccessibility', True)
                diagnostics['manual_accessibility_ax_error'] = int(result)
                if result in (0, -25205):
                    self._electron_pid = active.pid
            error, window = ax.AXUIElementCopyAttributeValue(application, "AXFocusedWindow", None)
            diagnostics['application_resolution'] = dict(self.text.application_resolution)
            diagnostics["focused_window_ax_error"] = int(error)
            if error != 0:
                window = None
            focused = window is not None
            if focused and self.request.commands_only and active.bundle_id != 'com.apple.Notes':
                # The interaction scan below finds these commands; Notes still needs its selected note.
                document_url, current_browser_url = self._addresses(active, window)
            elif focused:
                self.text.scan_composer = self.request.agent_bundle == active.bundle_id
                self.text.scan_forms = bool(self.request.field or self.request.numbering)
                fields = self.text.scan(active.pid, active.bundle_id, application, window)
                diagnostics.update(self.text.diagnostics)
                workflow_targets = self.workflows.scan(active.pid, active.bundle_id, application, window,
                                                      web_controls=self.request.named_click,
                                                      numbering=self.request.numbering,
                                                      titles=bool(self.request.title or self.request.number))
                diagnostics.update(self.text.diagnostics)
                diagnostics['workflow_discovery'] = dict(self.workflows.diagnostics)
                document_url, current_browser_url = self._addresses(active, window)
            elif active.bundle_id in {'com.apple.finder', TEXTEDIT} and error in {0, kAXErrorNoValue}:
                # Finder and TextEdit can be frontmost with no window; their Find and New menus still exist.
                self.text.diagnostics = {}
                workflow_targets = self.workflows.scan(active.pid, active.bundle_id, application, None)
                diagnostics.update(self.text.diagnostics)
                diagnostics['workflow_discovery'] = dict(self.workflows.diagnostics)
        state = DesktopState(active, running, trusted, focused, fields, diagnostics, workflow_targets, document_url, current_browser_url)
        if trusted and focused and self.request.commands:
            interactions = self.interactions.scan(state, application, window, self.request.commands)
            diagnostics.update(self.text.diagnostics)
            diagnostics['interaction_discovery'] = dict(self.interactions.diagnostics)
            state = replace(state, interaction_targets=interactions, editor_diagnostics=dict(diagnostics))
        return state

    def _addresses(self, active, window):
        """The open document and, in a browser or agent app, the page address."""

        resolved = file_identity(self.text.read(window, "AXDocument") or self.text.read(window, "AXURL"))
        # Claude's page URL names the open chat; it proves a conversation switch.
        page = (active.bundle_id in BROWSER_BUNDLES or active.bundle_id == self.default_browser()
                or active.bundle_id in AGENTS.values())
        return resolved[0] if resolved else None, browser_url(self.text, window) if page else None

    def running_apps(self) -> tuple[AppState, ...]:
        """Refresh application identities without reading their accessibility trees."""

        return tuple(sorted(
            (self._app(app) for app in self.workspace.runningApplications() if app.bundleIdentifier()),
            key=lambda app: (app.name.casefold(), app.pid),
        ))

    def recheck(self, action: ActionCandidate, before: DesktopState) -> DesktopState:
        """Refresh the chosen action's facts while retaining scans needed to prove uniqueness."""

        if (action.kind in {"CREATE_NOTE", "SELECT_ITEM", "OPEN_ITEM", "PRESS_CONTROL"}
                or self.request.field and action.kind in {'TYPE_TEXT', 'FOCUS_FIELD'}
                or self.request.agent_bundle and action.kind in {'TYPE_TEXT', 'FOCUS_FIELD', 'KEYBOARD_ACTION'}):
            return self.snapshot()
        native_app = self.frontmost()
        if native_app is None or self._app(native_app) != before.active:
            raise DesktopError("The foreground app changed while deciding or approving.")
        active = before.active
        ax = self.text.ax
        trusted = bool(ax.AXIsProcessTrusted())
        if action.kind in {"OPEN_APP", "FOCUS_APP"} | WEB_OPERATIONS:
            if (action.parameters.get("continue_typing") or action.parameters.get("continue_workflow")) and not trusted:
                raise DesktopError("Accessibility permission changed before app preparation.")
            return replace(before, running=self.running_apps(), ax_trusted=trusted)

        if not trusted:
            raise DesktopError("Accessibility permission changed before dispatch.")
        application = self.text.application(active.pid)
        error, window = ax.AXUIElementCopyAttributeValue(application, "AXFocusedWindow", None)
        identifier = action.parameters["element_id"]
        if action.kind in {"PREPARE_SEARCH", "SEARCH"}:
            original = next((item for item in before.workflow_targets if item.id == identifier), None)
        elif action.kind in {"KEYBOARD_ACTION", "SCROLL"}:
            original = next((item for item in before.interaction_targets if item.id == identifier), None)
        else:
            original = next((item for item in before.text_fields if item.id == identifier), None)
        windowless = (action.kind == "PREPARE_SEARCH" and active.bundle_id == "com.apple.finder"
                      and original is not None and original.window is None and window is None
                      and error in {0, kAXErrorNoValue})
        if not windowless and (error != 0 or window is None or original is None or original.window is None
                               or not self.text.equal(original.window, window)):
            raise DesktopError("The focused window changed or is unreadable before dispatch.")

        fresh = before
        if action.kind in {"PREPARE_SEARCH", "SEARCH"} or active.bundle_id == "com.apple.Notes":
            # Finder controls must stay unique and Notes may reuse its body for a different note.
            fresh = replace(fresh, workflow_targets=self.workflows.scan(active.pid, active.bundle_id, application, window))
        if action.kind in {"TYPE_TEXT", "FOCUS_FIELD"}:
            if action.kind == "FOCUS_FIELD" or active.bundle_id == "com.apple.Notes":
                fields = self.text.scan(active.pid, active.bundle_id, application, window)
            else:
                current = self.text.recheck(original, application, window)
                fields = (current,) if current else ()
            return replace(fresh, text_fields=fields)
        if action.kind in {"KEYBOARD_ACTION", "SCROLL"}:
            targets = self.interactions.recheck(original, fresh, application, window, self.request.commands)
            if original.command in WINDOW_COMMANDS:
                return replace(fresh, interaction_targets=targets)
            current_url = (browser_url(self.text, window)
                           if active.bundle_id in BROWSER_BUNDLES or active.bundle_id == self.default_browser()
                           or active.bundle_id in AGENTS.values() else None)
            resolved = file_identity(self.text.read(window, "AXDocument") or self.text.read(window, "AXURL"))
            return replace(fresh, interaction_targets=targets, browser_url=current_url,
                           document_url=resolved[0] if resolved else None)
        return replace(fresh, running=self.running_apps())

    def semantic_menu(self, goal: str, state: DesktopState) -> SemanticMenu:
        """Ground installed apps and native targets, binding explicit app/workflow scope."""

        self.request.browser_click = None
        payloads = extract_payloads(goal)
        targets = {"none": {"description": "No grounded target."}}
        catalog = self.application_catalog(state)
        owners = {}
        for _, bundle, aliases in catalog:
            for alias in aliases:
                owners.setdefault(alias, set()).add(bundle)
        quoted = r'"(?:\\.|[^"\\])*"|“[^”]*”|(?<!\w)\x27[^\x27]*\x27(?!\w)'
        masked = re.sub(quoted, lambda match: " " * len(match.group()), goal)
        literal = re.search(rf"\b(?:type|write|dictate|insert|google|search\s+(?:{SITE_NAMES}|(?:the\s+)?web)(?:\s+for)?)\s+", masked, re.IGNORECASE)
        prefix = goal[:literal.start()] if literal else goal
        command = re.sub(quoted, lambda match: match.group()[1:-1], prefix).casefold()
        if literal:
            context = re.search(r"\b(?:in|using|with)\s+[\w .-]+$", masked, re.IGNORECASE)
            if context:
                command += " " + context.group().casefold()
        for alias, bundles in owners.items():
            if len(bundles) > 1 and re.search(r"\b(?:open|launch|focus|switch\s+to|in|using|with)\s+" + re.escape(alias) + r"(?=$|[.,!?]|\s+(?:app\b|and\b|then\b))", command):
                raise DesktopError(f"The app name {alias!r} is ambiguous: {', '.join(sorted(bundles))}. Specify its bundle identifier.")
        default_browser = self.default_browser()
        for name, bundle_id, aliases in catalog:
            running = any(app.bundle_id == bundle_id for app in state.running)
            active = bool(state.active and state.active.bundle_id == bundle_id)
            named = any(re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", command) for alias in (name.casefold(), *aliases))
            # Privacy: the installed-app inventory stays local; only aliased apps and apps this command could use are sent.
            if not (running or active or named or bundle_id in STOCK_APPS or bundle_id in BROWSER_BUNDLES
                    or bundle_id == default_browser):
                continue
            targets[bundle_id] = {
                "name": name, "bundle_identifier": bundle_id, "aliases": list(aliases),
                "running": running,
                "active": active,
                "process_identifiers": sorted(app.pid for app in state.running if app.bundle_id == bundle_id),
                "scope": "application",
                "is_browser": bundle_id in BROWSER_BUNDLES or bundle_id == default_browser,
                "default_browser": bundle_id == default_browser,
            }
        required = required_workflow_operations(goal)
        scoped = scoped_menu(self, goal, state, targets, payloads)
        if scoped:
            return scoped
        placements = layout_steps(goal)
        if placements:
            bundles = []
            for name, _ in placements:
                if len(placements) == 1 and name in {'this', 'it', 'this window', 'the window', 'current window'}:
                    bundles.append(state.active.bundle_id)
                    continue
                matches = [key for key, facts in targets.items() if facts.get('scope') == 'application'
                           and facts['running'] and name in {facts['name'].casefold(), *facts['aliases']}]
                if len(matches) != 1 or len(targets[matches[0]]['process_identifiers']) != 1 or matches[0] in bundles:
                    raise DesktopError('Window layout needs distinct, uniquely named running apps.')
                bundles.append(matches[0])
            index = self.request.layout_index
            bundle, command = bundles[index], placements[index][1]
            choices = {'none': targets['none']}
            if state.active.bundle_id == bundle:
                choices.update({item.id: item.provider_target() for item in state.interaction_targets
                                if item.command == command})
                if len(choices) == 1:
                    raise DesktopError('This window or display does not support the requested placement.')
            else:
                choices[bundle] = targets[bundle]
            return SemanticMenu(goal, choices, {'none': payloads['none']},
                                {'mode': 'layout', 'bundle': bundle,
                                 'operations': ['FOCUS_APP_FOR_WORKFLOW', 'KEYBOARD_ACTION', 'STOP', 'UNSUPPORTED']})
        prompt = agent_prompt(goal)
        if prompt:
            app = targets.get(prompt.bundle)
            if not app:
                raise DesktopError('The requested desktop agent is not installed.')
            if len(app['process_identifiers']) > 1 and not app['active']:
                raise DesktopError('More than one agent process is running. Focus the intended chat first.')
            choices = {'none': targets['none'], prompt.bundle: app}
            operations = ['OPEN_APP_FOR_TEXT', 'FOCUS_APP_FOR_TEXT', 'STOP', 'UNSUPPORTED']
            if app['active']:
                field = message_field(state.text_fields, self.text)
                if not field or state.editor_diagnostics.get('scan_limit_reached'):
                    raise DesktopError('No unique agent message box was found. Open a chat and try again.')
                expected = self.request.local_prompt or goal[prompt.start:prompt.end]
                if not field.focused or empty_message(field, self.text):
                    choices[field.id] = {**field.provider_target(), 'label': 'Message box'}
                    operations.extend(['FOCUS_FIELD', 'TYPE_TEXT'])
                elif (prompt.send and message_matches(field, expected, self.text)
                      and field.selection == (utf16_length(expected), 0)):
                    operations.append('KEYBOARD_ACTION')
                    for item in state.interaction_targets:
                        if item.command == 'enter' and item.field_id == field.id:
                            choices[item.id] = item.provider_target()
                else:
                    raise DesktopError('The agent message box has a draft or an unreadable caret. Clear it first.')
            name = next(alias.title() for alias, bundle in AGENTS.items() if bundle == prompt.bundle)
            return SemanticMenu(goal, choices, payloads, {'mode': 'agent', 'name': name,
                                                         'bundle': prompt.bundle, 'operations': operations})
        if required and required <= WEB_OPERATIONS:
            # A web command ending in one installed browser's name has settled the browser, and that tail isn't query text.
            endings = {bundle: match for bundle, facts in targets.items() if facts.get("is_browser")
                       for alias in (facts["name"], *facts["aliases"])
                       if (match := re.search(r"\s+(?:in|using|with)\s+" + re.escape(alias) + r"\s*[.!?]*$", masked, re.I))}
            if len(endings) == 1:
                chosen, tail = next(iter(endings.items()))
                targets = {key: facts for key, facts in targets.items() if not facts.get("is_browser") or key == chosen}
                trimmed = {key: facts for key, facts in payloads.items() if key == "none" or facts["end"] <= tail.start()}
                payloads = trimmed if len(trimmed) > 1 else payloads
            elif (state.active and targets.get(state.active.bundle_id, {}).get("is_browser") and not any(
                    re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", goal, re.I) for facts in targets.values()
                    if facts.get("is_browser") for alias in (facts["name"], *facts["aliases"]))):
                # User preference: with no browser mentioned, the browser in front beats the default.
                targets = {key: facts for key, facts in targets.items()
                           if not facts.get("is_browser") or key == state.active.bundle_id}
        site_match = re.search(rf"\b(?:search\s+|(?:in|on)\s+(?=(?:{SITE_NAMES})\s*,?\s*search\b)|^)(?P<site>{SITE_NAMES})\b", masked, re.I)
        if not site_match:
            site_match = re.search(rf"\b(?:in|on)\s+(?P<site>{SITE_NAMES})(?:\s+(?:in|using|with)\s+[^.!?]+)?[.!?]?\s*$", masked, re.I)
        sites = [site_match["site"].casefold()] if site_match and required == {"SEARCH_WEB"} else SEARCH_SITES
        for bundle, facts in list(targets.items()):
            if facts.get("is_browser"):
                for site in sites:
                    targets[f"web:{site}:{bundle}"] = {"scope": "website_search", "site": site,
                        "bundle_identifier": bundle, "browser": facts["name"], "default_browser": facts["default_browser"]}
        for item in state.text_fields:
            targets[item.id] = item.provider_target()
        controls = {}
        for kind in ("new_note", "find", "query", "open"):
            matches = [item for item in state.workflow_targets if item.kind == kind]
            menus = [item for item in matches if item.role == "AXMenuItem"]
            if kind != "query" and menus:
                matches = menus
            if len(matches) == 1:
                controls[kind] = matches[0].id
        if state.active and state.active.bundle_id in targets:
            targets[state.active.bundle_id]["workflow_controls"] = controls
        new_document = re.search(r'\bnew\s+document\b', masked, re.I)
        for item in state.workflow_targets:
            # TextEdit's File > New is offered only to commands asking for a new document.
            if item.kind == "item" or item.kind == "control" and (item.role != "AXMenuItem" or new_document):
                targets[item.id] = item.provider_target()
        if self.request.named_click:
            match = re.fullmatch(r'\s*(?:click|tap|press|choose)(?:\s+on)?\s+(?:the\s+)?(.+?)\s*[.!?]?\s*', goal, re.I)
            if match and not re.search(r'\b(?:and|then)\b', match.group(1), re.I):
                if state.active and state.active.bundle_id in CLICK_BROWSERS:
                    self.request.browser_click = match
                name = re.sub(r'\s+(?:button|link)$', '', match.group(1), flags=re.I).strip('"“”').casefold()
                controls = [item for item in state.workflow_targets if item.kind == 'control']
                name = normalized_label(name)
                exact = [item for item in controls if normalized_label(item.label) == name]
                # Whole words only: "click art" must not press "Start".
                matches = exact or [item for item in controls if name and re.search(
                    r"(?<!\w)" + re.escape(name) + r"(?!\w)", normalized_label(item.label))]
                if state.active and state.active.bundle_id in AGENTS.values():
                    # "Allow" must never accidentally press "Always Allow" or "Don't Allow".
                    matches = exact
                if len(matches) > 1 and not state.editor_diagnostics.get('workflow_discovery', {}).get('scan_limit_reached'):
                    raise DesktopError(display_numbers(self, state, matches, overlay=True))
                if len(matches) > 1 or any(item.ambiguous for item in matches):
                    raise DesktopError('More than one matching control, or the page scan is incomplete. '
                                       'Say a unique full button or link name; no click was sent.')
                # Jev still selects the operation and target; a named click cannot press another control.
                allowed = {item.id for item in matches}
                targets = {key: value for key, value in targets.items() if value.get('scope') != 'control' or key in allowed}
            elif re.search(r'\b(?:click|tap|press|choose)\b', re.sub(QUOTES, ' ', goal), re.I):
                # Privacy: other click goals send only labels sharing a spoken word, not the whole page.
                allowed = set([item.id for item in state.workflow_targets
                               if item.kind == 'control' and requested_click(goal, item.label)][:16])
                targets = {key: value for key, value in targets.items() if value.get('scope') != 'control' or key in allowed}
        for item in state.interaction_targets:
            if item.command in self.request.commands:
                targets[item.id] = item.provider_target()
        intent = self.command_intent(goal, targets, state, len(catalog))
        named = [key for key, facts in targets.items() if facts.get('scope') == 'finder_item' and re.search(
            r'(?<!\w)' + re.escape(facts['label'].casefold()) + r'(?!\w)', goal.casefold())]
        file = intent.get('file') or (named[0] if len(named) == 1 else None)
        if file:
            # A file named in the command is the only file Jev may select or open.
            targets = {key: facts for key, facts in targets.items() if facts.get('scope') != 'finder_item' or key == file}
        elif not required_workflow_operations(goal) & {'SELECT_ITEM', 'OPEN_ITEM'}:
            # Privacy: filenames leave the Mac only for commands that select or open a file.
            targets = {key: facts for key, facts in targets.items() if facts.get('scope') != 'finder_item'}
        return SemanticMenu(goal, targets, payloads, intent)

    def command_intent(self, goal, targets, state, installed):
        """Bind exact named apps and supported workflows; keep arbitrary typing unchanged."""

        required = required_workflow_operations(goal)
        masked = re.sub(QUOTES, lambda match: ' ' * len(match.group()), goal)
        direct_file = SELECT_FILE.fullmatch(goal)
        if direct_file and state.active and state.active.bundle_id == 'com.apple.finder':
            name = direct_file[1]
            if re.fullmatch(QUOTES, name):
                name = name[1:-1]
            files = [key for key, facts in targets.items() if facts.get('scope') == 'finder_item'
                     and facts['label'].casefold() == name.casefold()]
            if len(files) != 1 or targets[files[0]]['ambiguous']:
                raise DesktopError('No unique visible Finder item exactly matches the requested name.')
            return {'mode': 'workflow', 'bundle': 'com.apple.finder',
                    'operations': ['SELECT_ITEM', 'OPEN_ITEM', 'STOP', 'UNSUPPORTED'], 'file': files[0]}
        if re.search(r'\bnew\s+terminal\s+window\b', masked, re.I):
            return {'mode':'unsupported', 'bundle':None, 'operations':['STOP', 'UNSUPPORTED']}
        app = re.fullmatch(r'\s*(?:please\s+)?(?:open|launch|focus|switch\s+to|go\s+to)\s+(.+?)\s*[.!?]*', goal, re.I)
        if app and not required:
            name = app.group(1).strip(' .!?"“”\x27').casefold()
            names = [key for key, facts in targets.items() if facts.get('scope') == 'application'
                     and name in {key.casefold(), facts['name'].casefold(), *facts['aliases']}]
            if len(names) != 1:
                files = [key for key, facts in targets.items() if facts.get('scope') == 'finder_item'
                         and name in {facts['label'].casefold(), Path(facts['label']).stem.casefold()}]
                if not names and len(files) == 1 and not targets[files[0]]['ambiguous']:
                    return {'mode':'workflow', 'bundle':'com.apple.finder', 'operations':['SELECT_ITEM', 'OPEN_ITEM', 'STOP', 'UNSUPPORTED'],
                            'file': files[0]}
                if re.search(r',|\band\b|\bnot\b', name):
                    return {}
                raise DesktopError('No unique installed app exactly matches the requested name; no app was guessed.', handoff=True)
            return {'mode':'app', 'bundle':names[0], 'operations':['OPEN_APP', 'FOCUS_APP', 'STOP', 'UNSUPPORTED']}
        bundle = None
        if 'CREATE_NOTE' in required:
            bundle = 'com.apple.Notes'
        elif 'SEARCH' in required and (re.search(r'\bfinder\b', masked, re.I) or state.active and state.active.bundle_id == 'com.apple.finder'):
            bundle = 'com.apple.finder'
        elif re.search(r'\b(?:create|make|open)\s+(?:a\s+)?new\s+document\b', masked, re.I):
            bundle = 'com.apple.TextEdit'
        if bundle:
            named = re.search(r'\bin\s+(.+?)(?=\s+(?:and|then|type|write|dictate|insert)\b|[.!?]*$)', masked, re.I)
            if named:
                name = named.group(1).strip(' .!?').casefold()
                matches = [key for key, facts in targets.items() if facts.get('scope') == 'application'
                           and name in {key.casefold(), facts['name'].casefold(), *facts['aliases']}]
                if matches and matches != [bundle]:
                    return {'mode':'unsupported', 'bundle':None, 'operations':['STOP', 'UNSUPPORTED']}
        if bundle:
            operations = {'OPEN_APP', 'FOCUS_APP', 'OPEN_APP_FOR_WORKFLOW', 'FOCUS_APP_FOR_WORKFLOW',
                          'OPEN_APP_FOR_TEXT', 'FOCUS_APP_FOR_TEXT', 'FOCUS_FIELD', 'STOP', 'UNSUPPORTED'}
            if bundle == 'com.apple.Notes':
                operations.update({'CREATE_NOTE', 'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL'})
            elif bundle == 'com.apple.finder':
                operations.update({'PREPARE_SEARCH', 'SEARCH', 'SELECT_ITEM', 'OPEN_ITEM'})
            else:
                operations.update({'PRESS_CONTROL', 'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL'})
                # These do exactly what the _FOR_WORKFLOW forms do here and would only split Jev's confidence.
                operations -= {'OPEN_APP', 'FOCUS_APP', 'OPEN_APP_FOR_TEXT', 'FOCUS_APP_FOR_TEXT'}
            return {'mode':'workflow', 'bundle':bundle, 'operations':sorted(operations)}
        if {'PRESS_CONTROL', 'TYPE_TEXT'} <= required and state.active:
            return {'mode':'workflow', 'bundle':state.active.bundle_id,
                    'operations':['PRESS_CONTROL', 'FOCUS_FIELD', 'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL', 'STOP', 'UNSUPPORTED']}
        if required == {'PRESS_CONTROL'} and state.active and re.match(r'\s*(?:click|press|tap|choose)\b', goal, re.I):
            return {'mode': 'workflow', 'bundle': state.active.bundle_id,
                    'operations': ['PRESS_CONTROL', 'STOP', 'UNSUPPORTED']}
        # Narrow oversized app heads without changing established smaller-catalog typing choices.
        # Counts every installed app: privacy pruning must not widen what typing can choose from.
        if 'TYPE_TEXT' in required and state.active and installed > MAX_CHOICE_OPTIONS:
            typing = TYPING_START.search(masked)
            # "find pricing on this page" types without a typing verb; its whole command is the prefix.
            prefix, suffix = (masked[:typing.start()], masked[typing.end():]) if typing else (masked, '')
            names = [match.group(1).strip(' .!?').casefold() for match in re.finditer(
                r'\b(?:open|launch|focus|switch\s+to)\s+(.+?)(?=\s+(?:and|then)\b|[,;]|$)', prefix, re.I)]
            names.extend(match.group(1).strip(' .!?').casefold() for match in re.finditer(
                r'\b(?:in|using|with)\s+(.+?)(?=\s+(?:and|then)\b|[.!?]*$)', suffix, re.I))
            bundles = {key for key, facts in targets.items() if facts.get('scope') == 'application'
                       and set(names) & {key.casefold(), facts['name'].casefold(), *facts['aliases']}}
            if len(bundles) > 1:
                raise DesktopError('Typing names multiple apps; no editor or app was guessed.')
            return {'mode':'typing', 'bundle':next(iter(bundles), state.active.bundle_id),
                    'operations':['OPEN_APP', 'FOCUS_APP', 'OPEN_APP_FOR_TEXT', 'FOCUS_APP_FOR_TEXT',
                                  'FOCUS_FIELD', 'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL', 'STOP', 'UNSUPPORTED']}
        window_goal = re.fullmatch(r'\s*(?:please\s+)?(?:minimi[zs]e|maximi[zs]e|enter\s+full\s*screen)\s+(?:in\s+)?(.+?)\s*[.!?]*', masked, re.I)
        if window_goal and state.active:
            name = window_goal.group(1).strip(' .!?').casefold()
            if name not in {'window', 'app', 'application', 'this window', 'the window', 'current window', 'this app', 'the app', 'current app', 'it'}:
                name = re.sub(r'\s+(?:window|app|application)$', '', name)
                matches = [key for key, facts in targets.items() if facts.get('scope') == 'application'
                           and name in {key.casefold(), facts['name'].casefold(), *facts['aliases']}]
                if len(matches) != 1:
                    raise DesktopError('No unique installed app matches the requested window action; no other window was chosen.',
                                       handoff=True)
                return {'mode':'workflow', 'bundle':matches[0],
                        'operations':['FOCUS_APP_FOR_WORKFLOW', 'KEYBOARD_ACTION', 'STOP', 'UNSUPPORTED']}
        if self.request.commands and state.active and 'TYPE_TEXT' not in required:
            operations = ['KEYBOARD_ACTION', 'SCROLL', 'STOP', 'UNSUPPORTED']
            if set(self.request.commands) & TEXT_COMMANDS:
                operations.append('FOCUS_FIELD')
            return {'mode':'interaction', 'bundle':state.active.bundle_id,
                    'operations':operations}
        if re.search(r'\b(?:close|quit)\s+.+', masked, re.I):
            return {'mode':'unsupported', 'bundle':None, 'operations':['STOP', 'UNSUPPORTED']}
        return {}

    def validate_action(self, action: ActionCandidate, before: DesktopState, fresh: DesktopState) -> None:
        """Bind a typing/focus effect to exact local AX identity and current text facts."""

        if before.active != fresh.active or fresh.active is None:
            raise DesktopError("The foreground app changed while deciding or approving.")
        # The menu rebuilt after this check must look this app up again, so a removed target is never dispatched.
        getattr(self, "_installed", set()).discard(action.parameters.get("bundle_identifier"))
        number = self.request.number
        field = self.request.field
        if number or field and field['number']:
            pinned = numbered_item(self, fresh, int(number[1] if number else field['number']))
            if pinned.id != action.parameters.get('element_id'):
                raise DesktopError('The numbered target changed before execution.')
        if field and before.browser_url != fresh.browser_url:
            raise DesktopError('The page changed before field entry.')
        if self.request.agent_bundle and action.kind in {'FOCUS_FIELD', 'TYPE_TEXT', 'KEYBOARD_ACTION'}:
            field = message_field(fresh.text_fields, self.text)
            identifier = action.parameters['element_id']
            if action.kind == 'KEYBOARD_ACTION':
                identifier = next((item.field_id for item in fresh.interaction_targets if item.id == identifier), None)
            if (fresh.active.bundle_id != self.request.agent_bundle or fresh.editor_diagnostics.get('scan_limit_reached')
                    or not field or field.id != identifier):
                raise TextInputError('The agent message box changed or became ambiguous. No input was sent.')
            if action.kind == 'TYPE_TEXT' and not empty_message(field, self.text):
                raise TextInputError('The agent message box is no longer empty. No input was sent.')
        if action.kind in {'KEYBOARD_ACTION', 'SCROLL'}:
            window_command = action.parameters.get('command') in WINDOW_COMMANDS
            if not window_command and action.parameters.get('command') not in TAB_COMMANDS and before.browser_url != fresh.browser_url:
                raise TextInputError('The browser page changed before the command; no effect was sent.')
            if not window_command and fresh.active.bundle_id == 'com.apple.Notes' and selected_notes(before) != selected_notes(fresh):
                raise TextInputError('The selected note changed before the command; no effect was sent.')
            identifier = action.parameters['element_id']
            original = next((item for item in before.interaction_targets if item.id == identifier), None)
            current = next((item for item in fresh.interaction_targets if item.id == identifier), None)
            if not fresh.ax_trusted or not original or not current or not self.interactions.same_target(original, current):
                raise TextInputError('The command focus, editor, menu or scroll context changed; no effect was sent.')
            self.validated_state = fresh
        if action.kind in WEB_OPERATIONS:
            if normalize_web_url(action.parameters.get("url")) != action.parameters.get("url"):
                raise DesktopError("The browser destination is not a validated HTTP URL.")
            if self.workspace.URLForApplicationWithBundleIdentifier_(action.parameters["bundle_identifier"]) is None:
                raise DesktopError("The selected browser is no longer installed.")
            self.validated_state = fresh
        if action.kind in WORKFLOW_KINDS:
            if action.kind == 'PRESS_CONTROL' and before.browser_url != fresh.browser_url:
                raise DesktopError('The browser page changed before the click; no effect was sent.')
            identifiers = [action.parameters["element_id"]]
            if action.kind == "OPEN_ITEM":
                identifiers.append(action.parameters["open_control_id"])
            for identifier in identifiers:
                original = next((item for item in before.workflow_targets if item.id == identifier), None)
                current = next((item for item in fresh.workflow_targets if item.id == identifier), None)
                scoped = number or self.request.title or self.request.result
                if (not fresh.ax_trusted or not original or not current or current.ambiguous and not scoped
                        or not self.workflows.same_target(original, current)):
                    raise DesktopError("The app-specific control, file, selection or query changed; no effect was sent.")
            self.validated_state = fresh
        if action.kind in {"TYPE_TEXT", "FOCUS_FIELD"}:
            if fresh.active.bundle_id == "com.apple.Notes" and selected_notes(before) != selected_notes(fresh):
                raise TextInputError("The selected note changed before native input; no text or focus was sent.")
            identifier = action.parameters["element_id"]
            original = next((item for item in before.text_fields if item.id == identifier), None)
            current = next((item for item in fresh.text_fields if item.id == identifier), None)
            if not fresh.ax_trusted or not original or not current or not self.text.same_target(original, current, typing=action.kind == "TYPE_TEXT"):
                raise TextInputError("The editor, window, text, or caret changed; no text was sent.")
            self.validated_state = fresh

    cancel_event = None  # the running command's stop signal, set by run_goal
    show_step = None     # the panel's preview, set by a voice session

    def check_stop(self):
        """The last check before anything is sent, shared by every kind of step."""

        if self.cancel_event is not None and self.cancel_event.is_set():
            raise TextInputError('Stopped before the next step; it was not sent.', effect_sent=False)

    def step_node(self, action):
        """The native element a step acts on, from whichever loop chose it; None for apps, searches and keys."""

        wanted = action.parameters.get('element_id')
        state, view = getattr(self, 'validated_state', None), getattr(self, 'generic_view', None)
        items = view['elements'] if action.kind == 'GENERIC' and view else [
            *state.workflow_targets, *state.text_fields, *state.interaction_targets] if state else []
        return next((item.element for item in items if wanted is not None and item.id == wanted), None)

    def announce(self, text, node=None):
        """Show what happens next and outline where. Display only: it never delays or decides a step."""

        if self.show_step is None:
            return
        position, size = [self.interactions.geometry(node, name, getattr(self.text.ax, kind, number)) if node is not None else None
                          for name, kind, number in (('AXPosition', 'kAXValueCGPointType', 1), ('AXSize', 'kAXValueCGSizeType', 2))]
        self.show_step(text, (*position, *size) if position and size and min(size) > 0 else None)

    def execute(self, action: ActionCandidate) -> None:
        """Dispatch a native app, field focus, or insertion effect without replay."""

        self.announce(action.description, self.step_node(action))
        self.check_stop()
        if self.request.commands_only and action.kind in {'KEYBOARD_ACTION', 'SCROLL'}:
            fresh = self.validated_state  # rescanned just now; guard() still rechecks app, window and focus at dispatch
        elif action.kind in WORKFLOW_KINDS | WEB_OPERATIONS | {"TYPE_TEXT", "FOCUS_FIELD", "KEYBOARD_ACTION", "SCROLL"}:
            try:
                fresh = self.recheck(action, self.validated_state)
                self.validate_action(action, self.validated_state, fresh)
                # The last scan must still resolve the name or ordinal to the same element.
                request = (self.request.title or self.request.result
                           or self.request.field)
                if action.kind == 'PRESS_CONTROL' and action.parameters.get('bundle_identifier') in CLICK_BROWSERS:
                    request = request or self.request.browser_click
                if request and action.parameters.get('element_id') not in self.semantic_menu(request.string, fresh).targets:
                    raise DesktopError('The requested target changed before execution.')
            except (DesktopError, SemanticError) as error:
                raise TextInputError(str(error), effect_sent=False) from error
        if action.kind in {'KEYBOARD_ACTION', 'SCROLL'}:
            target = next(item for item in fresh.interaction_targets if item.id == action.parameters['element_id'])

            def guard():
                frontmost = self.frontmost()
                if frontmost is None or int(frontmost.processIdentifier()) != target.pid:
                    return False
                application = self.text.application(target.pid)
                if target.command == 'enter' and target.bundle in AGENTS.values():
                    current = self.text.recheck(target.editor, application, target.window)
                    if not current or not self.text.same_target(target.editor, current, typing=True):
                        return False
                    if self.request.agent_bundle == target.bundle and not message_field((current,), self.text):
                        return False
                return (self.text.equal(self.text.read(application, 'AXFocusedWindow'), target.window)
                        and (not target.focus_sensitive or self.text.equal(self.text.read(application, 'AXFocusedUIElement'), target.focused)))

            self.interactions.execute(target, guard)
            return
        if action.kind in WORKFLOW_KINDS:
            target = next(item for item in fresh.workflow_targets if item.id == action.parameters['element_id'])

            def guard():
                frontmost = self.frontmost()
                application = self.text.application(fresh.active.pid)
                error, window = self.text.ax.AXUIElementCopyAttributeValue(application, 'AXFocusedWindow', None)
                if frontmost is None or int(frontmost.processIdentifier()) != fresh.active.pid or not self.text.ax.AXIsProcessTrusted():
                    return False
                if target.window is None:
                    return (target.role == 'AXMenuItem' and (action.kind, target.bundle_id, target.kind) in {
                                ('PREPARE_SEARCH', 'com.apple.finder', 'find'), ('PRESS_CONTROL', TEXTEDIT, 'control')}
                            and error in {0, kAXErrorNoValue} and window is None)
                return error == 0 and window is not None and self.text.equal(window, target.window)

            self.workflows.execute(action, fresh, guard)
            return
        if action.kind in {"TYPE_TEXT", "FOCUS_FIELD"}:
            target = next(item for item in fresh.text_fields if item.id == action.parameters["element_id"])
            check_empty = self.request.agent_bundle == target.bundle_id

            def guard() -> bool:
                """Recheck PID/focus without copying existing document text per event."""

                nonlocal check_empty
                frontmost = self.frontmost()
                if frontmost is None or int(frontmost.processIdentifier()) != target.pid:
                    return False
                if action.kind == "FOCUS_FIELD":
                    return True
                application = self.text.application(target.pid)
                if check_empty:
                    current = self.text.recheck(target, application, target.window)
                    if (not current or not self.text.same_target(target, current, typing=True)
                            or not empty_message(current, self.text) or not message_field((current,), self.text)):
                        return False
                    check_empty = False
                focused = self.text.read(application, "AXFocusedUIElement")
                window = self.text.read(application, "AXFocusedWindow")
                return (focused is not None and window is not None and self.text.equal(focused, target.element)
                        and self.text.equal(window, target.window))

            if action.kind == "FOCUS_FIELD":
                self.text.focus(target, guard)
            elif (target.bundle_id in CHROMIUM_CLICK_BROWSERS and target.role == 'AXTextArea'
                    and target.value == '' and target.selection == (0, 0) and self.text.settable(target.element, 'AXValue')):
                application = self.text.application(target.pid)
                current = self.text.recheck(target, application, target.window)
                if (not current or current.value != '' or current.selection != (0, 0)
                        or not self.text.same_target(target, current, typing=True)):
                    raise TextInputError('The empty Chromium field changed before insertion.')
                self.text.insert(current, action.parameters["text"], guard, empty_value=True)
            else:
                self.text.insert(target, action.parameters["text"], guard)
            return
        if action.kind == 'GENERIC':
            generic_execute(self, action)
            return
        if action.kind not in {"OPEN_APP", "FOCUS_APP"} | WEB_OPERATIONS:
            raise DesktopError("This operation has no native executor yet.")
        self.open_with(action.parameters.get("bundle_identifier"),
                       action.parameters["url"] if action.kind in WEB_OPERATIONS else None)

    def open_with(self, bundle_id, destination=None) -> None:
        """Activate an app, or open one validated URL in it, and wait for macOS to confirm."""

        if not isinstance(bundle_id, str):
            raise DesktopError("The selected app has no valid bundle identifier.")
        url = self.workspace.URLForApplicationWithBundleIdentifier_(bundle_id)
        if url is None:
            raise DesktopError("The selected app is no longer installed.")
        configuration = NSWorkspaceOpenConfiguration.configuration()
        configuration.setActivates_(True)
        completion: list[tuple[object, object]] = []
        if destination:
            self.workspace.openURLs_withApplicationAtURL_configuration_completionHandler_(
                [NSURL.URLWithString_(destination)], url, configuration,
                lambda app, error: completion.append((app, error)))
        else:
            self.workspace.openApplicationAtURL_configuration_completionHandler_(
                url, configuration, lambda app, error: completion.append((app, error)))
        deadline = monotonic() + 5
        while not completion and monotonic() < deadline:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
        if not completion or completion[0][0] is None or completion[0][1] is not None:
            raise DesktopError("macOS did not confirm the browser URL request." if destination
                               else "macOS did not confirm the application activation request.")

    @staticmethod
    def _app(application: object) -> AppState:
        return AppState(
            name=application.localizedName() or "Unknown",
            bundle_id=application.bundleIdentifier() or "",
            pid=int(application.processIdentifier()),
        )

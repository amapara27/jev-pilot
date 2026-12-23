"""Generic observe → decide → act → check loop for commands no hand-written path recognizes.

Jev picks a verb, one observed element (or a key, site or app) and an exact transcript span from closed
sets. Native code acts through the shared safety policy. Each step is proven by its own exact check where one is
known (`proof`: the tab count, the slider's direction, the site that opened); an unfamiliar button only by an
observed change of the target, focus, window or page, which is weaker evidence.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
from time import monotonic, sleep
from urllib.parse import urlencode

from AppKit import NSApplicationActivationPolicyRegular
from typesafe_sdk import Choice

from . import followup
from .agent_control import AGENTS
from .app_catalog import APP_ALIASES
from .commands import ORDINALS, ordinal, spoken_number
from .find import Finder, ambiguous, find_request
from .decision import MAX_CHOICE_OPTIONS, JevCallError, _validate_answer
from .models import ActionCandidate, JevDecision
from .interactions import BROWSER_COMMANDS, MENU_LABELS, QUOTES
from .safety import COMMITTING_LABEL, disposition, requires_confirmation
from .semantics import extract_payloads
from .text_input import NO_ACCESS, TERMINALS, TextInputError, expected_after, native_true
from .transfer import carry, transfer_request
from .web_navigation import BROWSER_BUNDLES, CHROMIUM_CLICK_BROWSERS, browser_url, normalize_web_url, search_url, site
from .verification import Settled

MAX_STEPS = 6
NODE_LIMIT, MENU_LIMIT, SCAN_SECONDS = 4000, 800, 2.0
SETTLE_SECONDS = 1.5
# The bar below which safety asks before an unnamed action; any unsure generic step asks too.
CONFIDENT = 0.82
# A search needs a search word, a question, or a named site; "play the first video" is not a search.
SEARCHING = re.compile(r"\b(?:search|look\s*up|google|lookup|directions?|route|weather|what|what's|who|whos|who's|where|when|why|how)\b", re.I)
SETTLE_PAGE_SECONDS = 6.0
MAX_SLIDER_STEPS = 20
MAX_SCROLLABLES = 8
SCROLL_PIXELS, SCROLL_EVENTS, SCROLL_MARKS = 120, 5, 800
SCROLL_FRACTION = 0.2  # of a normalized scroll bar per scroll step
TYPING = re.compile(r"\b(?:type|write|enter|fill|put|insert|dictate|call(?:ed)?|name(?:d)?|rename)\b", re.I)
# Addresses never leave the Mac: "Settings for example.com…" is sent as "Settings for this site…".
HOSTS = re.compile(r"https?://\S*|(?:https?://)?(?:[\w-]+\.)+(?:com|org|net|io|dev|app|edu|gov|co|ai|localhost|me|tv|uk|us)\b(?::\d+)?(?:/\S*)?", re.I)
HOME = str(Path.home())  # a folder path names the user; it is sent as ~/…
# More personal data in labels: addresses, local hosts, multi-part domains (app.notion.so), long digit runs (phone, account).
# ponytail: a two-part domain with an unlisted TLD (example.ca) still goes out; file names (notes.txt) must not be mangled.
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PERSONAL = [(re.compile(r"\b(?:localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?(?:/\S*)?", re.I), 'this site'),
            (re.compile(r"\b(?:[\w-]+\.){2,}[a-z]{2,24}\b(?::\d+)?(?:/\S*)?|\b[\w-]+\.[a-z]{2,24}/\S*", re.I), 'this site'),
            (re.compile(r"\d{6,}"), '#')]
USER = re.compile(rf"\b{re.escape(Path.home().name)}\b", re.I)  # Finder's sidebar names the home folder by user name
# These list the user's own pages; they are history, not commands.
PRIVATE_MENUS = {'History', 'Bookmarks', 'Favorites'}
# Submenus that list files, profiles or accounts.
PRIVATE_SUBMENUS = {'Open Recent', 'Recent Items', 'Profiles', 'People', 'Move to', 'Copy to', 'Move To', 'Copy To'}
PRESS_ROLES = {'AXButton', 'AXLink', 'AXCheckBox', 'AXRadioButton', 'AXPopUpButton', 'AXMenuButton', 'AXMenuItem',
               'AXDisclosureTriangle', 'AXTab', 'AXComboBox'}
FIELD_ROLES = {'AXTextField', 'AXTextArea', 'AXSearchField', 'AXComboBox'}
SELECT_ROLES = {'AXRow', 'AXCell', 'AXOutlineRow'}
AREA_ROLES = {'AXToolbar', 'AXOutline', 'AXTable', 'AXList', 'AXTabGroup', 'AXSheet', 'AXSplitGroup', 'AXScrollArea'}
KEYS = {'escape': 53, 'enter': 36, 'left_arrow': 123, 'right_arrow': 124, 'down_arrow': 125, 'up_arrow': 126,
        'page_up': 116, 'page_down': 121, 'home': 115, 'end': 119}
SITES = ('google', 'youtube', 'reddit', 'wikipedia', 'github', 'amazon', 'maps', 'directions', 'mdn', 'pypi')
# Small, closed synonym set so "stop generating" names "Stop response" and "pause" names "Pause (k)".
SYNONYMS = {'stop': {'pause', 'cancel'}, 'pause': {'stop'}, 'play': {'resume', 'start'}, 'resume': {'play'},
            'settings': {'preferences'}, 'preferences': {'settings'}, 'reply': {'response'}, 'response': {'reply'},
            'check': {'tick', 'enable'}, 'uncheck': {'untick', 'disable'}, 'dismiss': {'close'},
            # Media: skipping and rewinding move the seek bar; louder and quieter move the volume.
            'skip': {'seek'}, 'rewind': {'seek'}, 'forward': {'seek'}, 'louder': {'volume'}, 'quieter': {'volume'}}
# Labels that discard state ask first even when the user named them.
DISCARDING = re.compile(r"\b(?:close\s+(?:all|other)|quit|discard|erase|reset|clear\s+(?:all|history)|don.?t\s+save|unpin)\b", re.I)
VERBS = {
    'PRESS': 'Press one observed control: button, link, checkbox, tab, pop-up, menu or menu bar item. '
             'A pop-up or menu opens; choose its item in the next step.',
    'SELECT': 'Select one observed row or cell (sets it selected).',
    'TYPE': 'Focus one observed text field and type an exact transcript span into it.',
    'CLEAR': 'Empty one observed text field.',
    'INCREMENT': 'Move one observed slider or stepper forward or up (skip ahead, louder), by the amount the request states.',
    'DECREMENT': 'Move one observed slider or stepper back or down (rewind, quieter), by the amount the request states.',
    'SCROLL_UP': 'Scroll one observed page or scroll area up (toward earlier content).',
    'SCROLL_DOWN': 'Scroll one observed page or scroll area down (toward later content).',
    'KEY': 'Press one listed key in the front app. To move by a stated amount, use INCREMENT or DECREMENT on a slider.',
    'NEW_TAB': 'Open one observed link in a new browser tab.',
    'OPEN_SEARCH': 'Open a search results page on one listed site for an exact transcript span. '
                   'Use google for questions and look-ups that name no site; directions opens Google Maps directions.',
    'OPEN_APP': 'Open or bring forward one listed app.',
    'DONE': 'The verified steps in history (or the current screen) already satisfy the request.',
    'UNSUPPORTED': 'Nothing listed can do this request safely.',
}
GUIDE = ("Choose the single next step that advances the transcribed request on this Mac. "
         "semantic_options.targets lists observed elements of the front window and its menu bar (role, label, area, state), "
         "plus keys, sites and apps. Payloads are exact spans of the transcription: choose the span to type or search, "
         "or none for verbs without text. desktop_state.history lists steps already done with their observed effects; "
         "never repeat one, and choose DONE once the request is satisfied. Prefer elements whose labels use the request's words. "
         "Never press a control the request did not ask for. The request's verb picks the control (find → a Find command, "
         "sort → Sort By, rename → Rename); the words after it are the text or object, so a control named only by them "
         "does not do the verb. Use OPEN_SEARCH for searches and look-ups; "
         "use TYPE only when the request says to type or write, names the field, or continues into the field "
         "the previous step opened (a find bar, a rename box) with the request's own words. Choose only supplied IDs. ")


@dataclass
class Element:
    """One observed actionable element. The native handle stays local; only facts() leave the Mac."""

    id: str
    role: str
    label: str
    area: str
    verbs: tuple
    pid: int
    bundle: str
    element: object = field(repr=False)
    window: object = field(repr=False)
    state: dict = field(default_factory=dict)
    url: str | None = field(default=None, repr=False)
    web: bool = False
    sig: tuple | None = field(default=None, repr=False)  # title and description when observed; rechecked before acting

    def facts(self):
        return {'scope': 'control', 'role': self.role.removeprefix('AX'), 'label': self.label, 'area': self.area, **self.state}

    @property
    def key(self):
        """Identity across rescans, so a verified step is never offered again."""

        return self.role, self.label, self.area


# Function words name nothing: "find pricing on this page" does not name "Reload this page".
FUNCTION_WORDS = {'the', 'this', 'that', 'these', 'those', 'and', 'for', 'with', 'from', 'into', 'onto', 'then', 'please',
                  'can', 'you', 'your', 'our', 'all', 'any', 'one', 'some', 'its', 'are', 'was', 'there', 'here', 'what',
                  'page', 'window', 'app', 'button', 'link', 'item', 'thing'}


def words(text):
    """Three-letter-plus words with a plural folded, the same unit `requested_click` matches on."""

    return {word.removesuffix('s') if len(word) > 3 else word for word in re.findall(r"\w{3,}", str(text).casefold())
            if word not in FUNCTION_WORDS}


def named(goal, label):
    """The user named this control: its label shares a word (or a listed synonym) with the request."""

    asked = words(_unquoted(goal))
    asked |= {other for word in asked for other in SYNONYMS.get(word, ())}
    return bool(asked & words(label))


AMOUNT = re.compile(r"\b(?:by\s+)?(\d+(?:\.\d+)?|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-][a-z]+)?|[a-z]+)"
                    r"(?:\s*(seconds?|secs?|minutes?|mins?|percent|%))?", re.I)


def amount(goal):
    """A slider move the request states: "ten seconds", "2 minutes", "by 20"; minutes count as seconds."""

    for match in AMOUNT.finditer(goal):
        if not (match[2] or match[0].casefold().startswith('by ')):
            continue
        number = float(match[1]) if match[1][0].isdigit() else spoken_number(match[1], homophones=False)
        if number:
            return number * (60 if match[2] and match[2].casefold().startswith('min') else 1)
    return None


CALLED = re.compile(r"\b(?:click|tap|press|choose)\s+(?:on\s+)?(?:the\s+)?(.+?)(?:\s+(?:button|key|link|tab|option))?[.!?]*(?=\s*(?:,|\band\b|\bthen\b)|\s*$)", re.I)


def called(goal, label):
    """A click on a control by its whole name, however short: "click 7", "press OK"."""

    match = CALLED.search(_unquoted(goal))
    if not match:
        return False
    name = match[1].strip().casefold()
    return label.strip().casefold() in {name, str(spoken_number(name, homophones=False))}


def designated(goal, element, position=0):
    """Named by a shared word, or by position among the page's result links (0: the request's own ordinal)."""

    position = ordinal(goal) if position == 0 else position
    return named(goal, element.label) or called(goal, element.label) or position is not None and element.state.get('position') == position


def _private(value):
    """Labels leave the Mac: drop addresses, hosts, paths, the user's name and long numbers."""

    value = HOSTS.sub('this site', EMAIL.sub('an address', value)).replace(HOME, '~')
    for pattern, replacement in PERSONAL:
        value = pattern.sub(replacement, value)
    return USER.sub('home', value)


def _clean(value, limit=80):
    if not isinstance(value, str):
        return ''
    value = ' '.join(value.split())
    return value[:limit]


def observe(desktop):
    """One bounded breadth-first walk of the front window plus the menu bar's enabled leaf items."""

    front = desktop.frontmost()
    if front is None:
        raise TextInputError('No frontmost application is available.')
    pid, bundle = int(front.processIdentifier()), str(front.bundleIdentifier() or '')
    text, ax = desktop.text, desktop.text.ax
    if not ax.AXIsProcessTrusted():
        raise TextInputError(NO_ACCESS)
    application = text.application(pid)
    if bundle in CHROMIUM_CLICK_BROWSERS:
        desktop.enable_chromium_actions(application, pid)
    elif bundle in AGENTS.values():
        ax.AXUIElementSetAttributeValue(application, 'AXManualAccessibility', True)
    window = text.read(application, 'AXFocusedWindow')
    browser = bundle in BROWSER_BUNDLES
    deadline = monotonic() + SCAN_SECONDS
    text.scan_deadline = deadline
    found, visited, results, pages, scrollables = [], 0, [], [], []

    def add(node, role, label, area, verbs, web, **state):
        label, area = (_private(value) for value in (label, area))
        found.append(Element(f'e{len(found)}', role, label, area, tuple(verbs), pid, bundle, node, window,
                             {key: value for key, value in state.items() if value is not None}, web=web))

    queue = deque([(window, 'window', False)] if window is not None else [])
    while queue and visited < NODE_LIMIT and monotonic() < deadline:
        node, area, web = queue.popleft()
        visited += 1
        role = text.read(node, 'AXRole')
        if not isinstance(role, str) or native_true(text.read(node, 'AXHidden')):
            continue
        subrole = text.read(node, 'AXSubrole') or ''
        if subrole == 'AXSecureTextField':
            continue
        title, description = _clean(text.read(node, 'AXTitle')), _clean(text.read(node, 'AXDescription'))
        wrapper = role == 'AXScrollArea' and any(text.read(child, 'AXRole') == 'AXWebArea'
                                                 for child in (text.read(node, 'AXChildren') or ())[:2])
        if role in {'AXWebArea', 'AXScrollArea'} and not wrapper and len(scrollables) < MAX_SCROLLABLES:
            # Pages and scroll areas scroll by wheel, which works where no scroll bar is exposed (Electron chats).
            scrollables.append((node, title or description or ('page' if role == 'AXWebArea' else 'scroll area'), area, web))
        if role == 'AXWebArea':
            area, web = 'page', True
            pages.append(node)
        elif role in AREA_ROLES or str(subrole).startswith('AXLandmark') or role == 'AXGroup' and title:
            area = title or description or role.removeprefix('AX').casefold()
        error, actions = ax.AXUIElementCopyActionNames(node, None)
        actions = set(actions or ()) if error == 0 else set()
        enabled = text.read(node, 'AXEnabled') is not False
        label = title or description or _clean(text.read(node, 'AXHelp'))
        if not label and role in {'AXLink', 'AXButton'} and web:
            label = _clean(desktop.workflows._web_label(node))
        if role in FIELD_ROLES and enabled and text.settable(node, 'AXValue') and not (browser and area == 'toolbar'):
            # A browser's address bar is navigation, which opening a site or search already covers.
            value = text.read(node, 'AXValue')
            label = label or _clean(text.read(node, 'AXPlaceholderValue')) or 'text field'
            verbs = ['TYPE'] + (['CLEAR'] if isinstance(value, str) and value else [])
            add(node, role, label, area, verbs, web, empty=not value, focused=bool(text.read(node, 'AXFocused')) or None)
        elif role in SELECT_ROLES and enabled and text.settable(node, 'AXSelected'):
            label = label or _row_label(text, node)
            if label:
                add(node, role, label, area, ['SELECT'], web, selected=bool(text.read(node, 'AXSelected')))
        elif label and enabled and ({'AXIncrement', 'AXDecrement'} & actions):
            value = text.read(node, 'AXValueDescription') or text.read(node, 'AXValue')
            add(node, role, label, area, [verb for verb in ('INCREMENT', 'DECREMENT') if 'AX' + verb.title() in actions],
                web, value=_clean(str(value), 60) if value is not None else None)
        elif label and enabled and 'AXPress' in actions and (role in PRESS_ROLES or role.endswith('Button')):
            value = text.read(node, 'AXValue')
            checked = bool(value) if role in {'AXCheckBox', 'AXRadioButton'} and isinstance(value, int) else None
            add(node, role, label, area, ['PRESS'], web, checked=checked,
                value=_clean(value, 40) if role == 'AXPopUpButton' and isinstance(value, str) else None,
                expanded=text.read(node, 'AXExpanded') if role != 'AXLink' else None)
            if role == 'AXLink':
                url = text.read(node, 'AXURL')
                found[-1].url = normalize_web_url(str(url.absoluteString())) if hasattr(url, 'absoluteString') else None
                if web and desktop.workflows.result_link(node):
                    results.append(found[-1])
        if found and found[-1].element is node:
            found[-1].sig = (title, description)
        children = text.read(node, 'AXChildren') or ()
        queue.extend((child, area, web) for child in children)
    _positions(desktop, results)
    for node, label, area, web in scrollables:
        add(node, text.read(node, 'AXRole'), _clean(label), area, ['SCROLL_UP', 'SCROLL_DOWN'], web)
    # A field editor (Finder's rename box) can live outside the window's tree; the focused field is always offered.
    focused = text.read(application, 'AXFocusedUIElement')
    if (focused is not None and text.read(focused, 'AXRole') in FIELD_ROLES and text.settable(focused, 'AXValue')
            and _safe(text, focused) and not any(text.equal(focused, e.element) for e in found if 'TYPE' in e.verbs)):
        label = _clean(text.read(focused, 'AXTitle')) or _clean(text.read(focused, 'AXDescription')) or 'text field'
        add(focused, text.read(focused, 'AXRole'), label, 'focused', ['TYPE'], False, focused=True)
    _menu_items(text, application, add, {_clean(text.read(w, 'AXTitle'), 60) for w in text.read(application, 'AXWindows') or ()})
    return {'pid': pid, 'bundle': bundle, 'name': str(front.localizedName() or ''), 'window': window, 'pages': pages,
            'elements': found, 'browser': bundle in BROWSER_BUNDLES,
            'diagnostics': {'visited_nodes': visited, 'elements': len(found), 'scan_limit_reached': bool(queue)}}


def _positions(desktop, results):
    """Number result links (heading links, as the fast path defines them) in on-screen reading order, once per address."""

    def point(element):
        found = desktop.interactions.geometry(element.element, 'AXPosition', getattr(desktop.text.ax, 'kAXValueCGPointType', 1))
        return (round(found[1]), found[0]) if found else (float('inf'), 0)

    seen = []
    for element in sorted(results, key=point):
        identity = element.url or element.label
        if identity not in seen and len(seen) < len(ORDINALS):
            seen.append(identity)
            element.state['position'] = len(seen)


def _row_label(text, row):
    """A Finder row's name lives in a child cell's text field or static text."""

    pending = deque([(row, 0)])
    while pending:
        node, depth = pending.popleft()
        if node is not row and text.read(node, 'AXRole') in {'AXTextField', 'AXStaticText'}:
            value = _clean(text.read(node, 'AXValue'))
            if value:
                return value
        if depth < 3:
            pending.extend((child, depth + 1) for child in (text.read(node, 'AXChildren') or ())[:8])
    return ''


def _menu_items(text, application, add, windows=frozenset()):
    """Enabled leaf items, labelled by their path; the Apple menu (restart, log out) is never offered."""

    menubar = text.read(application, 'AXMenuBar')
    budget = [MENU_LIMIT]

    def walk(menu, path):
        for item in text.read(menu, 'AXChildren') or ():
            budget[0] -= 1
            if budget[0] <= 0:
                return
            title = _clean(text.read(item, 'AXTitle'), 60)
            if not title or path == ['Window'] and title in windows or title in PRIVATE_SUBMENUS:
                continue  # the Window menu's window list names other pages; recent-file and account lists name the user's own
            submenus = [child for child in text.read(item, 'AXChildren') or () if text.read(child, 'AXRole') == 'AXMenu']
            if submenus:
                walk(submenus[0], path + [title])
            elif text.read(item, 'AXEnabled') is not False:
                add(item, 'AXMenuItem', ' › '.join(path + [title]), 'menu bar', ['PRESS'], False)

    for top in list(text.read(menubar, 'AXChildren') or ())[1:]:
        title = _clean(text.read(top, 'AXTitle'), 40)
        if title in PRIVATE_MENUS:
            continue
        for menu in text.read(top, 'AXChildren') or ():
            if title and text.read(menu, 'AXRole') == 'AXMenu':
                walk(menu, [title])


def spans(goal):
    """Every word-aligned span of a short request, else the shared proposals; offsets index the goal."""

    tokens = [(m.start(), m.end()) for m in re.finditer(r"\S+", goal)]
    found = []
    if len(tokens) <= 12:
        for i in range(len(tokens)):
            for j in range(i, len(tokens)):
                start, end = tokens[i][0], tokens[j][1]
                while end > start and goal[end - 1] in '.!?,;:"”\'':
                    end -= 1
                while start < end and goal[start] in '"“\'':
                    start += 1
                if start < end and (start, end) not in found:
                    found.append((start, end))
    else:
        found = [(p['start'], p['end']) for key, p in extract_payloads(goal).items() if key != 'none']
    found = found[:MAX_CHOICE_OPTIONS - 1]
    return {'none': {'description': 'No text.'},
            **{f'span_{i}': {'start': s, 'end': e, 'text': goal[s:e]} for i, (s, e) in enumerate(found)}}


DIRECTIONS = re.compile(r"\b(?:directions|route|navigate|how\s+(?:do\s+i\s+)?get)\s+(?:to|from)\b", re.I)


def site_url(site, query, goal=''):
    if site == 'directions' or site == 'maps' and DIRECTIONS.search(goal):
        query = DIRECTIONS.split(query)[-1].strip() or query
        # search_url validates the query; directions take the same bounded text as a destination.
        return search_url('google', query) and 'https://www.google.com/maps/dir/?' + urlencode({'api': 1, 'destination': query})
    return search_url(site, query)


def _apps(desktop, goal=''):
    """Regular running apps, the familiar ones, and installed apps named in full; never the whole catalog."""

    apps = {}
    for app in desktop.workspace.runningApplications():
        if app.activationPolicy() == NSApplicationActivationPolicyRegular and app.bundleIdentifier():
            apps[str(app.bundleIdentifier())] = str(app.localizedName() or '')
    for name, bundle, _ in APP_ALIASES:
        if desktop.workspace.URLForApplicationWithBundleIdentifier_(bundle) is not None:
            apps.setdefault(bundle, name)
    for name, bundle, aliases in desktop.application_catalog():
        if any(re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', goal.casefold()) for alias in aliases):
            apps.setdefault(bundle, name)
    return apps


def _named_apps(goal, apps, front):
    """Apps the request names; an app named in full ("in Claude") beats one sharing a word ("System Settings")."""

    candidates = [bundle for bundle, name in apps.items() if bundle != front and named(goal, name)]
    whole = [bundle for bundle in candidates if re.search(r'(?<!\w)' + re.escape(apps[bundle].casefold()) + r'(?!\w)', goal.casefold())]
    return whole or candidates


def _lead(goal):
    """The request's leading verb."""

    return words(re.sub(r'^\s*(?:please\s+|can\s+you\s+)?', '', goal).split(' ', 1)[0])


def _leads(goal, label):
    """The control is named by the request's verb (or its synonym): "play" names Play, not Video Viewer."""

    return bool((_lead(goal) | {other for word in _lead(goal) for other in SYNONYMS.get(word, ())}) & words(label))


def _rank(goal, elements):
    asked = words(goal)
    position = ordinal(goal)
    verb = _lead(goal)
    return sorted(elements, key=lambda e: -(len(asked & words(e.label)) * 4 + len(verb & words(e.label)) * 4 + len(asked & words(e.area))
                                            + bool(e.state.get('focused')) + 8 * (position is not None and e.state.get('position') == position)))


def _request(ask, state, questions):
    for name, question in questions.items():
        if len(question.criteria) > MAX_CHOICE_OPTIONS:
            raise JevCallError(f'Jev question {name} has {len(question.criteria)} options; no request or effect was sent.')
    response, latency = ask(state, questions)
    answers = getattr(response, 'choices', None)
    if not isinstance(answers, Mapping) or set(answers) != set(questions):
        raise JevCallError('TypeSafe response must answer exactly the supplied generic questions.')
    return response, answers, latency


def choose_area(goal, view, base_state, ask):
    """Two-stage choice for crowded windows: first the area, then an element inside it."""

    groups = {}
    for element in _rank(goal, view['elements']):
        groups.setdefault(element.area, []).append(element)
    names = list(groups)[:MAX_CHOICE_OPTIONS]
    ids = {f'area_{i}': name for i, name in enumerate(names)}
    summary = {key: {'area': name, 'elements': len(groups[name]), 'examples': [e.label for e in groups[name][:6]]}
               for key, name in ids.items()}
    state = {**base_state, 'semantic_options': {'targets': {}, 'areas': summary}}
    questions = {'area': Choice(instructions=GUIDE + 'First choose the screen area that holds the element for the next step.',
                                criteria={key: None for key in ids})}
    response, answers, latency = _request(ask, state, questions)
    choice, probabilities, confidence = _validate_answer(answers['area'], questions['area'].criteria, {})
    decision = _decision({'operation': 'GENERIC_AREA', 'target_id': choice, 'target': {'area': ids[choice], 'command': None},
                          'payload_id': 'none', 'payload': {}}, {'area': probabilities}, {'area': confidence}, response, latency)
    return groups[ids[choice]], decision


def _decision(semantic, probabilities, confidences, response, latency, action=None):
    usage = getattr(response, 'usage', None)
    return JevDecision(action, semantic, probabilities, confidences, min(confidences.values()),
                       str(getattr(response, 'model', 'unknown')), getattr(response, 'request_id', None),
                       getattr(usage, 'input_tokens', None), getattr(usage, 'output_tokens', None), latency)


def decide(goal, view, history, verified_steps, ask, apps, elements=None, withheld=frozenset(), area_confidence=None,
           dictating=False):
    """One request: verb, a target head per verb, and the payload span."""

    elements = elements if elements is not None else view['elements']
    elements = _rank(goal, elements)[:MAX_CHOICE_OPTIONS - 1]
    payloads = extract_payloads(goal) if dictating else spans(goal)  # dictation offers only the words after the verb
    targets = {e.id: e.facts() for e in elements}
    targets.update({f'key_{name}': {'scope': 'key', 'label': name.replace('_', ' ')} for name in KEYS})
    targets.update({f'site_{name}': {'scope': 'site', 'label': name} for name in SITES})
    targets.update({bundle: {'scope': 'application', 'name': name} for bundle, name in apps.items()
                    if bundle != view['bundle']})
    heads = {'PRESS': [e.id for e in elements if 'PRESS' in e.verbs],
             'SELECT': [e.id for e in elements if 'SELECT' in e.verbs],
             # Typing needs a typing verb, a named field, or the field the previous step focused.
             'TYPE': [e.id for e in elements if 'TYPE' in e.verbs and (TYPING.search(goal) or named(goal, e.label)
                                                                     or history and e.state.get('focused'))],
             'CLEAR': [e.id for e in elements if 'CLEAR' in e.verbs],
             'INCREMENT': [e.id for e in elements if 'INCREMENT' in e.verbs],
             'DECREMENT': [e.id for e in elements if 'DECREMENT' in e.verbs],
             'SCROLL_UP': [e.id for e in elements if 'SCROLL_UP' in e.verbs],
             'SCROLL_DOWN': [e.id for e in elements if 'SCROLL_DOWN' in e.verbs],
             'KEY': [f'key_{name}' for name in KEYS],
             'NEW_TAB': [e.id for e in elements if e.url and view['browser']],
             'OPEN_SEARCH': [f'site_{name}' for name in SITES] if SEARCHING.search(goal) or words(goal) & set(SITES) else [],
             # Only apps the request names, so an unrelated app is never opened.
             'OPEN_APP': _named_apps(goal, apps, view['bundle']),
             'DONE': ['none'] if verified_steps else [], 'UNSUPPORTED': ['none']}
    verbs = {verb: VERBS[verb] for verb, ids in heads.items() if ids and verb not in withheld}
    if history and set(verbs) <= {'DONE', 'UNSUPPORTED'}:
        return 'DONE', 'none', 'none', payloads, None  # every answer would complete; no request is needed
    questions = {'verb': Choice(instructions=GUIDE + 'Select the next verb.', criteria=verbs),
                 'finishes': Choice(
                     instructions='Assume the step you choose succeeds as described. Is the whole request then done?',
                     criteria={'done_after': 'Nothing the request asks for would be left after this step.',
                               'more_after': 'Some part of the request would still be left after this step.'}),
                 **({'progress': Choice(
                     instructions='Compare the request with desktop_state.history. Is anything the request asks for still not done?',
                     criteria={'done': 'Every part of the request already happened in history.',
                               'remaining': 'Some part of the request has not happened yet.'})} if history else {}),
                 'payload': Choice(instructions='Select the exact span to type or search, or none.', criteria=payloads)}
    for verb in verbs:
        questions[f'target_{verb}'] = Choice(
            instructions=f'Assume {verb} is the next verb. Select its target; full facts are in semantic_options.targets.',
            criteria={key: None for key in heads[verb]})
    used = {key for verb in verbs for key in heads[verb]}
    state = {'transcription': goal,
             'desktop_state': {'active_application': {'name': view['name'], 'bundle_identifier': view['bundle']},
                               'in_browser': view['browser'], 'verified_steps': verified_steps, 'history': history},
             'semantic_options': {'verbs': verbs, 'targets': {k: v for k, v in targets.items() if k in used},
                                  'payloads': payloads}}
    response, answers, latency = _request(ask, state, questions)
    selected, probabilities, confidences = {}, {}, {}
    verb, probabilities['operation'], confidences['operation'] = _validate_answer(answers['verb'], questions['verb'].criteria, {})
    # Kept as a probability only: it ends the loop early after a verified step, never authorizes one.
    _, probabilities['finishes'], _ = _validate_answer(answers['finishes'], questions['finishes'].criteria, {})
    if history:
        # A separate yes/no on completion; as one verb among many, DONE is chosen too rarely.
        progress, probabilities['progress'], _ = _validate_answer(answers['progress'], questions['progress'].criteria, {})
        if progress == 'done':
            verb = 'DONE'
    if verb == 'DONE':
        semantic = {'operation': 'GENERIC_DONE', 'target_id': 'none', 'target': {'command': None}, 'payload_id': 'none',
                    'payload': payloads['none']}
        confidences['operation'] = max(confidences['operation'], probabilities.get('progress', {}).get('done', 0))
        return verb, 'none', 'none', payloads, _decision(semantic, probabilities, confidences, response, latency)
    target, probabilities['target'], confidences['target'] = _validate_answer(
        answers[f'target_{verb}'], questions[f'target_{verb}'].criteria, {})
    payload, probabilities['payload'], confidence = _validate_answer(answers['payload'], payloads, {})
    if verb in {'TYPE', 'OPEN_SEARCH'}:
        if payload == 'none':
            raise JevCallError(f'Jev chose {verb} without a text span; no effect was sent.')
        confidences['payload'] = confidence
    else:
        payload = 'none'  # verbs without text ignore the span, so it can't weaken or authorize anything
    if area_confidence is not None:
        confidences['area'] = area_confidence  # an element picked from a guessed area is only as sure as that guess
    semantic = {'operation': f'GENERIC_{verb}', 'target_id': target,
                'target': {**targets.get(target, {}), 'command': None}, 'payload_id': payload, 'payload': payloads[payload]}
    return verb, target, payload, payloads, _decision(semantic, probabilities, confidences, response, latency)


KINDS = {'SCROLL_UP': 'SCROLL', 'SCROLL_DOWN': 'SCROLL', 'NEW_TAB': 'PRESS_CONTROL', 'PRESS': 'PRESS_CONTROL', 'SELECT': 'PRESS_CONTROL', 'CLEAR': 'PRESS_CONTROL', 'INCREMENT': 'PRESS_CONTROL',
         'DECREMENT': 'PRESS_CONTROL', 'TYPE': 'TYPE_TEXT', 'KEY': 'KEYBOARD_ACTION', 'OPEN_SEARCH': 'SEARCH_WEB',
         'OPEN_APP': 'OPEN_APP'}


def build_action(goal, verb, target, text, view, desktop, apps, follow_up=False):
    """Express the step as the shared safety vocabulary, so every existing rule applies unchanged."""

    parameters = {'verb': verb, 'bundle_identifier': view['bundle']}
    description = ''
    element = next((e for e in view['elements'] if e.id == target), None)
    if element:
        parameters.update(element_id=element.id, label=element.label, url=element.url, in_web=element.web,
                          requested_click=designated(goal, element), role=element.role)
        description = {'TYPE': f'Type {text!r} into {element.label!r}.', 'CLEAR': f'Clear {element.label!r}.',
                       'SELECT': f'Select {element.label!r}.'}.get(verb, f"{verb.replace('_', ' ').capitalize()} {element.label!r}.")
        if verb in {'INCREMENT', 'DECREMENT'}:
            parameters['amount'] = amount(goal)
            description += f" by {parameters['amount']:g}" if parameters['amount'] else ''
        if verb == 'TYPE':
            parameters['text'] = text
            # The user's own words, into a field they named or the one their last step focused.
            parameters['requires_confirmation'] = not (named(goal, element.label) or element.state.get('focused') and follow_up)
    elif verb == 'KEY':
        parameters['command'] = target.removeprefix('key_')
        description = f"Press {parameters['command'].replace('_', ' ')}."
    elif verb == 'OPEN_SEARCH':
        browser = view['bundle'] if view['browser'] else desktop.default_browser()
        url = site_url(target.removeprefix('site_'), text, goal)
        if not browser or not url:
            raise JevCallError('No browser or valid search address for this request; no effect was sent.')
        parameters.update(bundle_identifier=browser, url=url, query=text)
        description = f'Open {url}.'
    elif verb == 'OPEN_APP':
        parameters.update(bundle_identifier=target, name=apps.get(target, target))
        description = f'Open {apps.get(target, target)}.'
    mapped = ActionCandidate(f'GENERIC:{verb}:{target}', KINDS[verb], parameters, description)
    confirm = requires_confirmation(mapped) or bool(element and DISCARDING.search(element.label))
    confirm = confirm or verb == 'CLEAR' and element.role == 'AXTextArea'  # emptying a text area can wipe a document
    # Enter can submit a web form or a chat (Electron chat composers are web content); there it always asks.
    confirm = confirm or verb == 'KEY' and parameters['command'] == 'enter' and (
        view['browser'] or any(e.web and e.state.get('focused') for e in view['elements']))
    return ActionCandidate(f'GENERIC:{verb}:{target}', 'GENERIC', {**parameters, 'requires_confirmation': confirm}, description)


def _summary(verb, target, action):
    """What a step did, in words, for Jev's history; a search names its site and words, never its address."""

    parameters = action.parameters
    if verb == 'OPEN_SEARCH':
        return f"Searched {target.removeprefix('site_')} for {parameters.get('query', '')!r}; its results page is open and no result has been opened."
    if verb == 'OPEN_APP':
        return f"Opened {parameters.get('name')}."
    return action.description


def policy(action, confidence, *, auto_approve_basic=False):
    """The existing disposition for the equivalent action kind; discarding labels always ask."""

    mapped = replace(action, kind=KINDS[action.parameters['verb']])
    if action.parameters['bundle_identifier'] in TERMINALS and mapped.kind == 'TYPE_TEXT':
        return 'deny'  # typed text in a terminal is one key away from running
    result = disposition(mapped, confidence, auto_approve_basic=auto_approve_basic)
    return 'confirm' if result == 'allow' and action.parameters['requires_confirmation'] else result


def judge(goal, element, action, confidence, *, auto_approve_basic=False):
    """The safety verdict for one step. An unsure step asks even when named: "play" names an ad's "Play now" too."""

    verdict = policy(action, confidence, auto_approve_basic=auto_approve_basic)
    # "the first result" names exactly one link by its place, so how sure Jev is of the choice adds nothing.
    pointed = (action.parameters['verb'] == 'PRESS' and element is not None
               and element.state.get('position') is not None and element.state['position'] == ordinal(goal))
    return 'confirm' if verdict == 'allow' and confidence < CONFIDENT and not pointed else verdict


class Relabeled(TextInputError):
    """The chosen element is no longer what was chosen; nothing was sent."""


def execute(desktop, action):
    """Send one native effect; a failure after dispatch is reported as sent and never retried."""

    verb, parameters = action.parameters['verb'], action.parameters
    if verb in {'OPEN_SEARCH', 'OPEN_APP'}:
        desktop.open_with(parameters['bundle_identifier'], parameters.get('url'))
        return
    if verb == 'NEW_TAB':
        # Safari and Chromium open a requested URL in a new tab of the front window.
        desktop.open_with(parameters['bundle_identifier'], normalize_web_url(parameters['url']))
        return
    text, ax = desktop.text, desktop.text.ax
    front = desktop.frontmost()
    if front is None or int(front.processIdentifier()) != desktop.generic_view['pid']:
        raise TextInputError('The front app changed before the action; no effect was sent.')
    if verb == 'KEY':
        if parameters['command'] == 'enter' and desktop.generic_view['bundle'] in AGENTS.values():
            followup.lasting(text, "A sent message can't be taken back")
        text.key(desktop.generic_view['pid'], KEYS[parameters['command']])()
        return
    element = next(e for e in desktop.generic_view['elements'] if e.id == parameters['element_id'])
    if not _unchanged(text, element):
        # Pages re-render (YouTube rebuilds its player bar); take the one current element with the same identity.
        # A relabeled or re-pointed node is not what was approved, so it fails this and must be found by identity.
        fresh = [e for e in observe(desktop)['elements'] if e.key == element.key]
        if len(fresh) != 1:
            raise Relabeled('The chosen element changed before the action; no effect was sent.')
        element = fresh[0]
        desktop.generic_view['elements'] = [fresh[0] if e.id == parameters['element_id'] else e
                                            for e in desktop.generic_view['elements']]
    front_window = text.read(text.application(desktop.generic_view['pid']), 'AXFocusedWindow')
    if element.area != 'menu bar' and element.window is not None and not (
            front_window is not None and text.equal(front_window, element.window)):
        raise TextInputError('Another window or sheet came in front of the chosen element; no effect was sent.')
    pid = desktop.generic_view['pid']
    if verb in {'SCROLL_UP', 'SCROLL_DOWN'}:
        bar = _bar(text, element)
        if bar is not None:
            followup.record(text, followup.ScrollChange(text, bar, pid, text.read(bar, 'AXValue')))
        if not _scroll_bar(text, element, -1 if verb == 'SCROLL_UP' else 1):
            followup.record(text, followup.WheelChange(desktop, element, pid, 1 if verb == 'SCROLL_UP' else -1))
            _wheel(desktop, element, 1 if verb == 'SCROLL_UP' else -1)
        return
    if verb == 'TYPE':
        _type(desktop, element, parameters['text'])
        return
    command = _command(element) if desktop.generic_view['browser'] else None
    if command in followup.INVERSE:
        followup.record(text, followup.KeyChange(text, pid, command))
    elif verb == 'CLEAR':
        followup.text_change(text, element.element, pid)
    else:
        if COMMITTING_LABEL.search(element.label):
            followup.lasting(text, f"Pressing {element.label!r} can't be taken back")
        followup.control_change(text, element.element, pid, element.role)
    if verb == 'PRESS':
        if element.web:
            # WebKit ignores a press on a control scrolled out of view.
            ax.AXUIElementPerformAction(element.element, 'AXScrollToVisible')
        error = ax.AXUIElementPerformAction(element.element, 'AXPress')
    elif verb in {'INCREMENT', 'DECREMENT'}:
        values = [text.read(element.element, name) for name in ('AXValue', 'AXMinValue', 'AXMaxValue')]
        error = ax.AXUIElementPerformAction(element.element, 'AX' + verb.title())
        if not error and parameters.get('amount') and all(isinstance(v, (int, float)) for v in values):
            # A stated amount ("ten seconds") takes native steps until it is covered; a seek slider counts seconds.
            goal = min(max(values[0] + (parameters['amount'] if verb == 'INCREMENT' else -parameters['amount']), values[1]), values[2])
            for _ in range(MAX_SLIDER_STEPS):
                sleep(0.15)
                current = text.read(element.element, 'AXValue')
                if not isinstance(current, (int, float)) or (current >= goal if verb == 'INCREMENT' else current <= goal):
                    break
                ax.AXUIElementPerformAction(element.element, 'AX' + verb.title())
    elif verb == 'SELECT':
        error = ax.AXUIElementSetAttributeValue(element.element, 'AXSelected', True)
    else:  # CLEAR
        if not _safe(text, element.element):
            raise TextInputError('This field is secure or protected; no effect was sent.')
        error = (ax.AXUIElementSetAttributeValue(element.element, 'AXFocused', True)
                 or ax.AXUIElementSetAttributeValue(element.element, 'AXValue', ''))
    if error:
        raise TextInputError(f'The Accessibility effect failed ({int(error)}); it was not retried.', effect_sent=True)


def _unchanged(text, element):
    """The node still shows what was observed (and approved): same role, title, description and link target."""

    if text.read(element.element, 'AXRole') != element.role:
        return False
    if element.sig is not None and (_clean(text.read(element.element, 'AXTitle')),
                                    _clean(text.read(element.element, 'AXDescription'))) != element.sig:
        return False
    if element.role == 'AXLink' and element.url:
        url = text.read(element.element, 'AXURL')
        return hasattr(url, 'absoluteString') and normalize_web_url(str(url.absoluteString())) == element.url
    return True


def _safe(text, node):
    """text_input's ancestry rule: no secure, password or protected-content field or ancestor."""

    text.scan_deadline = monotonic() + 0.5
    return text.safe_ancestry(node)


def _type(desktop, element, words):
    """Type through the shared insertion path: secure-field, focus, control-character and exact-value checks apply."""

    text, pid = desktop.text, desktop.generic_view['pid']
    application = text.application(pid)

    def focused():
        current = text.read(application, 'AXFocusedUIElement')
        return current is not None and bool(text.equal(current, element.element))

    if not _safe(text, element.element):
        raise TextInputError('This field is secure or protected; no text was sent.')
    if not focused():
        text.ax.AXUIElementSetAttributeValue(element.element, 'AXFocused', True)
        deadline = monotonic() + 0.5
        while not focused() and monotonic() < deadline:
            sleep(0.03)
    text.scan_deadline = monotonic() + 0.5
    field = text.inspect(element.element, pid, element.bundle, element.window,
                         element.element if focused() else None)
    if field is None or not field.can_type:
        raise TextInputError('The field gave no readable text and caret to check typing against; no text was sent.')
    text.scan_composer = element.bundle in AGENTS.values()
    text.insert(field, words, focused)
    expected = expected_after(field, words)
    deadline = monotonic() + 1
    while text.read(element.element, 'AXValue') not in (expected, expected + '\n'):  # ProseMirror keeps a final break
        if monotonic() >= deadline:
            raise TextInputError('The typed text was not observed in the field; it was not retried.', effect_sent=True)
        sleep(0.05)


def _bar(text, element):
    """The area's own vertical scroll bar, if it has one that can be set."""

    area = element.element if text.read(element.element, 'AXRole') == 'AXScrollArea' else text.read(element.element, 'AXParent')
    bar = text.read(area, 'AXVerticalScrollBar') if area is not None else None
    return bar if bar is not None and isinstance(text.read(bar, 'AXValue'), float) and text.settable(bar, 'AXValue') else None


def _scroll_bar(text, element, direction):
    """Move the area's own vertical scroll bar (WebKit and AppKit expose one); False when there is none to set."""

    area = element.element
    if text.read(area, 'AXRole') != 'AXScrollArea':
        area = text.read(area, 'AXParent')
    bar = text.read(area, 'AXVerticalScrollBar') if area is not None else None
    value = text.read(bar, 'AXValue') if bar is not None else None
    if not isinstance(value, float) or not 0 <= value <= 1 or not text.settable(bar, 'AXValue'):
        return False
    target = min(max(value + direction * SCROLL_FRACTION, 0.0), 1.0)
    return target != value and text.ax.AXUIElementSetAttributeValue(bar, 'AXValue', target) == 0


def _wheel(desktop, element, direction, events=SCROLL_EVENTS):
    """Wheel events at the area's centre, where only the front window is; they carry the pointer along, so put it back."""

    kinds = desktop.text.ax
    origin = desktop.interactions.geometry(element.element, 'AXPosition', getattr(kinds, 'kAXValueCGPointType', 1))
    size = desktop.interactions.geometry(element.element, 'AXSize', getattr(kinds, 'kAXValueCGSizeType', 2))
    if not origin or not size or min(size) <= 0:
        raise TextInputError('The scroll area has no on-screen frame; no effect was sent.')
    q = desktop.text.quartz
    if not q.CGPreflightPostEventAccess():
        raise TextInputError('macOS denied scroll events; no effect was sent.')
    center = (origin[0] + size[0] / 2, origin[1] + size[1] / 2)
    home = q.CGEventGetLocation(q.CGEventCreate(None))
    for _ in range(events):
        event = q.CGEventCreateScrollWheelEvent(None, q.kCGScrollEventUnitPixel, 1, direction * SCROLL_PIXELS)
        q.CGEventSetLocation(event, center)
        q.CGEventPost(q.kCGHIDEventTap, event)
        sleep(0.02)
    q.CGWarpMouseCursorPosition(home)


def _text_sizes(desktop, page, count=3):
    """Sizes of the page's first few texts."""

    text = desktop.text
    sizes, pending = [], deque([(page, 0)])
    while pending and len(sizes) < count:
        node, depth = pending.popleft()
        if text.read(node, 'AXRole') == 'AXStaticText':
            sizes.append(desktop.interactions.geometry(node, 'AXSize', getattr(text.ax, 'kAXValueCGSizeType', 2)))
        elif depth < 12:
            pending.extend((child, depth + 1) for child in (text.read(node, 'AXChildren') or ())[:40])
    return tuple(sizes)


def _scroll_mark(desktop, view, element):
    """Where the area's lowest texts sit on the page; they move when it scrolls (Chromium reports no scroll bar).

    The texts are chosen once per element and re-measured, so fixed text (a sidebar in the same page) can't hide a move.
    """

    page = element.element if element.role == 'AXWebArea' else next(iter(view.get('pages', ())), None)
    if page is None:
        return None
    measure = desktop.interactions.text_top
    if not hasattr(element, 'marks'):
        found, pending = [], deque([(element.element, 0)])
        while pending and len(found) < SCROLL_MARKS:
            node, depth = pending.popleft()
            if desktop.text.read(node, 'AXRole') == 'AXStaticText':
                found.append(node)
            elif depth < 30:
                pending.extend((child, depth + 1) for child in (desktop.text.read(node, 'AXChildren') or ())[:200])
        tops = [(top, node) for node in found if (top := measure(page, node)) is not None]
        element.marks = [node for _, node in sorted(tops, key=lambda pair: pair[0])[-5:]]
    return tuple(measure(page, node) for node in element.marks)


def _style(text, node):
    """How the selected words look (font, size, colour), which is all that "make it bigger" changes. Local only."""

    raw = text.read(node, 'AXSelectedTextRange')
    valid, span = text.ax.AXValueGetValue(raw, text.ax.kAXValueCFRangeType, None) if raw is not None else (False, None)
    if not valid or not span[1]:
        return None
    part = text.ax.AXValueCreate(text.ax.kAXValueCFRangeType, (span[0], min(span[1], 200)))
    error, value = text.ax.AXUIElementCopyParameterizedAttributeValue(node, 'AXAttributedStringForRange', part, None)
    if error != 0 or value is None:
        return None
    runs = []  # the spell checker marks words a moment later; that is not how the words look
    for index in range(value.length()):
        attributes = value.attributesAtIndex_effectiveRange_(index, None)[0]
        look = re.sub(r'0x[0-9a-f]+', '', str({k: attributes[k] for k in attributes if 'Misspelled' not in k}))  # addresses differ
        if not runs or runs[-1] != look:
            runs.append(look)
    return '\n'.join(runs)


def digest(desktop, view, element=None):
    """Local before/after facts; never sent to Jev or saved in reports."""

    text = desktop.text
    front = desktop.frontmost()
    pid = int(front.processIdentifier()) if front is not None else None
    facts = {'pid': pid}
    if pid is not None:
        application = text.application(pid)
        window = text.read(application, 'AXFocusedWindow')
        focused = text.read(application, 'AXFocusedUIElement')
        facts.update(windows=len(text.read(application, 'AXWindows') or ()), title=text.read(window, 'AXTitle'),
                     full_screen=text.read(window, 'AXFullScreen'),
                     focused=(text.read(focused, 'AXRole'), text.read(focused, 'AXTitle'), text.read(focused, 'AXDescription'),
                              str(text.read(focused, 'AXValue'))[:200]) if focused is not None else None)
        if focused is not None and not view['browser']:
            facts['style'] = _style(text, focused)
        if view['browser'] or view['bundle'] in AGENTS.values():
            facts['url'] = browser_url(text, window) if window is not None else None
    # A key has no target element, so any observed control's own state (value, checked, selected) can show its effect.
    stateful = [e for e in view['elements'] if e.role != 'AXMenuItem' and set(e.state) & {'value', 'checked', 'selected', 'expanded'}]
    facts['states'] = tuple(str(text.read(e.element, name)) for e in stateful[:64]
                            for name in ('AXValue', 'AXSelected', 'AXExpanded'))
    if element is not None and 'SCROLL_UP' in element.verbs:
        facts['scroll'] = _scroll_mark(desktop, view, element)
    if view['pages']:
        facts['layout'] = _text_sizes(desktop, view['pages'][0])  # zoom changes text sizes, not the window
    if element is not None:
        node = element.element
        facts['target'] = tuple(str(text.read(node, name))[:200] for name in
                                ('AXRole', 'AXTitle', 'AXDescription', 'AXValue', 'AXSelected', 'AXExpanded', 'AXFocused',
                                 'AXMenuItemMarkChar'))
    return facts


def _tabs(text, window):
    """Which browser tabs are selected, in order, without entering the page."""

    tabs, pending, seen = [], deque([window]), 0
    while pending and seen < 200:
        node = pending.popleft()
        seen += 1
        role = text.read(node, 'AXRole')
        if role == 'AXWebArea':
            continue
        children = list(text.read(node, 'AXChildren') or ())[:64]
        if role in {'AXRadioButton', 'AXTab'} and text.read(node, 'AXSubrole') == 'AXTabButton':
            tabs.append(native_true(text.read(node, 'AXSelected')) or native_true(text.read(node, 'AXValue')))
        else:
            pending.extend(children)
    return tabs


def _command(element):
    """The known browser command a menu item stands for ("View › Zoom In" is zoom_in), or None."""

    if element is None or element.role != 'AXMenuItem':
        return None
    name = element.label.rsplit(' › ', 1)[-1].casefold()
    return next((command for command in BROWSER_COMMANDS if name in MENU_LABELS[command]), None)


def proof(desktop, view, verb, element, action):
    """A check for exactly what this step should do, or None where any observed change has to do.

    Reads its baseline now, before the step. The check answers True or False, or None once its element is gone.
    """

    text, node = desktop.text, element.element if element is not None else None

    def window():
        return text.read(text.application(view['pid']), 'AXFocusedWindow')

    def address():
        return browser_url(text, window())

    if verb == 'OPEN_APP':
        def opened():
            front = desktop.frontmost()
            return front is not None and str(front.bundleIdentifier() or '') == action.parameters['bundle_identifier']
        return opened
    if verb == 'OPEN_SEARCH':
        # Sites rewrite their own result addresses, so the site decides, never the full address.
        bundle, start = action.parameters['bundle_identifier'], address() if view['browser'] else None

        def landed():
            front = desktop.frontmost()
            if front is None or str(front.bundleIdentifier() or '') != bundle:
                return False
            current = text.read(text.application(int(front.processIdentifier())), 'AXFocusedWindow')
            url = browser_url(text, current) if current is not None else None
            return bool(url) and url != start and site(url) == site(action.parameters['url'])
        return landed
    if verb == 'SELECT':
        def selected():
            value = text.read(node, 'AXSelected')
            return None if value is None else native_true(value)
        return selected
    if verb == 'CLEAR':
        def emptied():
            value = text.read(node, 'AXValue')
            return not value if isinstance(value, str) else None
        return emptied
    if verb in {'INCREMENT', 'DECREMENT'} or verb == 'PRESS' and element.role == 'AXCheckBox':
        start = text.read(node, 'AXValue')
        if isinstance(start, (int, float)):
            def moved():
                value = text.read(node, 'AXValue')
                if not isinstance(value, (int, float)):
                    return None
                return value > start if verb == 'INCREMENT' else value < start if verb == 'DECREMENT' else value != start
            return moved
    command = _command(element) if verb == 'PRESS' and view['browser'] else None
    if command in {'new_tab', 'reopen_tab', 'close_tab', 'next_tab', 'previous_tab'}:
        tabs = _tabs(text, window())
        if not tabs:
            return None  # a lone tab shows no tab bar to count

        def switched():
            now = _tabs(text, window())
            if command in {'next_tab', 'previous_tab'}:
                if len(now) != len(tabs) or tabs.count(True) != 1 or now.count(True) != 1:
                    return False
                return now.index(True) == (tabs.index(True) + (1 if command == 'next_tab' else -1)) % len(tabs)
            return len(now) > len(tabs) if command != 'close_tab' else len(now) < len(tabs)
        return switched
    if command in {'back', 'forward'}:
        start = address()
        return lambda: bool(address()) and address() != start
    if command in {'zoom_in', 'zoom_out'} and view['pages']:
        def height():
            sizes = _text_sizes(desktop, view['pages'][0])
            return sum(size[1] for size in sizes if size)
        start = height()
        if start:
            return lambda: height() > start if command == 'zoom_in' else 0 < height() < start
    return None


def changed(desktop, view, element, before, cancel_event=None, check=None, seconds=None, settled=None):
    """Wait for the step's effect: the exact one when `check` knows it, otherwise any observed change."""

    deadline = monotonic() + (seconds or SETTLE_SECONDS)
    # A link proves itself by going somewhere; focus moving onto it is not its effect.
    relevant = {'url', 'title', 'windows', 'pid'} if element is not None and element.role == 'AXLink' else None
    while True:
        after = digest(desktop, view, element)
        what = sorted(key for key in after if after.get(key) != before.get(key) and (relevant is None or key in relevant))
        exact = check() if check is not None else None
        if exact or exact is None and what:
            return True, what or ['target']
        if exact is None and settled is not None and settled.changed():
            return True, ['contents']
        if monotonic() >= deadline and exact is None and element is not None and element.role == 'AXMenuItem' and after['target'][-1] == before['target'][-1] != 'None':
            return True, ['already_on']  # ticked before and still ticked: "sort by date" when it is sorted by date
        if monotonic() >= deadline or cancel_event is not None and cancel_event.is_set():
            return False, []
        sleep(0.1)


KEYED = re.compile(rf"\bpress\s+(?:the\s+)?(?:{'|'.join(name.replace('_', ' ') for name in KEYS)})\b", re.I)
CLICKING = re.compile(r"\b(?:click|tap|press|choose)\b", re.I)


DICTATED = re.compile(r"\b(?:type|write|dictate|insert)\s+\S.*?(?=\s+(?:in|into)\s+(?:the|this|my|a)\b|\s*[,.]?\s+(?:and|then)\b|$)", re.I)


ON = re.compile(r"\b(?:check|tick|turn\s+on|switch\s+on|enable)\b", re.I)
OFF = re.compile(r"\b(?:uncheck|untick|turn\s+off|switch\s+off|disable)\b", re.I)


def _wanted(goal):
    """True for "check it", False for "uncheck it", None when the words don't say which way."""

    words = _unquoted(goal)
    return False if OFF.search(words) else True if ON.search(words) else None


def _unquoted(goal):
    # Dictated text never names a control: "type undo that" must not press Undo.
    return DICTATED.sub(lambda m: m[0].split(None, 1)[0] + ' ', re.sub(QUOTES, ' ', goal))


def eligible(goal):
    """Explicit clicks try the old loop first; only named labels leave the Mac in both. A position names one too."""

    return not CLICKING.search(_unquoted(goal)) or ordinal(goal) is not None


def _stopping(desktop):
    """Whether the running command was told to stop; waits end early and the next step is never sent."""

    event = getattr(desktop, 'cancel_event', None)
    return event is not None and event.is_set()


def _loaded(desktop, view):
    """Wait (bounded) until every page in the window reports it finished loading; pages without the flag pass."""

    deadline = monotonic() + SETTLE_PAGE_SECONDS
    while monotonic() < deadline and not _stopping(desktop) and any(desktop.text.read(page, 'AXLoaded') is False for page in view.get('pages', ())):
        sleep(0.2)


def _settled(desktop, view, useful=lambda view: frozenset(), results=False):
    """After a page, window or app change, rescan until what the next step could use holds across two scans.

    Busy pages (YouTube, Google) keep adding nodes, so the total count rarely holds; the elements the request
    designates do. With none designated yet, the total count decides, unless the request needs `results` to point at:
    a page's placeholders hold still long before its results arrive.
    """

    deadline = monotonic() + SETTLE_PAGE_SECONDS
    count, keys = len(view['elements']), useful(view)
    while monotonic() < deadline and not _stopping(desktop):
        sleep(0.3)
        view = observe(desktop)
        latest, fresh = len(view['elements']), useful(view)
        if results and not any('position' in e.state for e in view['elements']):
            continue
        if fresh and fresh == keys or latest and latest == count:
            return view
        count, keys = latest, fresh
    return view


def _late(desktop, goal, view, clicking):
    """A page can drop a control while it redraws (YouTube's Play, after a skip). Wait briefly for one the request
    names by its verb, or by name for a click, that was not there."""

    if not view['pages'] or not clicking and not _lead(goal) & set(SYNONYMS):
        return False
    old, deadline = {e.key for e in view['elements']}, monotonic() + 1.2
    while monotonic() < deadline and not _stopping(desktop):
        sleep(0.2)
        fresh = observe(desktop)
        if fresh['pid'] != view['pid']:
            return False
        if any(e.web and e.key not in old and (designated(goal, e) if clicking else _leads(goal, e.label)) for e in fresh['elements']):
            return True
    return False


def _find(report, goal, desktop, request, cancel_event):
    """The Find step: local, so Jev is not asked and no page text leaves the Mac. Returns (match, unclear)."""

    desktop.announce(f'Look for “{request.phrase}”')
    view = observe(desktop)
    if view['window'] is None:
        raise TextInputError('No window is in front to look in.')
    _loaded(desktop, view)
    view, deadline = observe(desktop), monotonic() + SETTLE_PAGE_SECONDS
    while view['browser'] and not view['pages'] and monotonic() < deadline and not _stopping(desktop):
        sleep(0.2)  # a browser that just opened has not published its page yet
        view = observe(desktop)
    desktop.generic_view = view

    def guard():
        front = desktop.frontmost()
        window = desktop.text.read(desktop.text.application(view['pid']), 'AXFocusedWindow')
        if front is None or int(front.processIdentifier()) != view['pid'] or window is None or not desktop.text.equal(window, view['window']):
            raise TextInputError('Another app or window came forward while looking; nothing further was sent.', effect_sent=finder.sent)

    finder = Finder(desktop, view, request, wheel=lambda *turn: _wheel(desktop, *turn), guard=guard,
                    cancelled=lambda: cancel_event is not None and cancel_event.is_set())
    decision = _local_decision('FIND', 'text', request.phrase)
    step = {'index': len(report['steps']) + 1, 'decision': decision.to_dict(), 'effect_sent': False, 'verified': False, 'generic': True}
    report['steps'].append(step)
    report['decision'] = step['decision']
    match, best = finder.run()
    step.update(effect_sent=finder.sent, verified=match is not None,
                verification={'reason': 'exact_effect' if match else 'not_found', 'changed': ['visible'] if match else []})
    report['effect_sent'] = report['effect_sent'] or finder.sent
    report['verified'] = match is not None
    return match, match is not None and ambiguous(desktop.text, match, best)


def _local_decision(verb, target, label):
    """A step native code settled on its own, in the shape every report step has."""

    return JevDecision(selected_candidate=None, semantic={'operation': 'GENERIC_' + verb, 'target_id': target, 'payload_id': 'none',
                                                          'target': {'label': label}},
                       probabilities={}, factor_confidences={}, confidence=1.0, model='local', request_id=None,
                       input_tokens=None, output_tokens=None, latency_milliseconds=0)


def run(report, goal, desktop, *, ask, approve, cancel_event=None, auto_approve_basic=False, timing=None):
    """Observe, let Jev choose one step, check safety, act, and keep only observed effects. Mutates the report."""

    copying = transfer_request(goal)
    if copying and not report['steps']:
        return carry(report, desktop, copying, cancel_event=cancel_event, timing=timing)
    report.update(generic=True, outcome='failed', reason='')
    history, done, looked_again = [], set(), False
    for step in report['steps']:
        if step.get('verified'):
            # The fast path's verified steps count as done, so the loop continues instead of repeating them.
            operation = step['decision']['semantic']['operation']
            target = step['decision']['semantic'].get('target') or {}
            history.append({'verb': operation, 'target': target.get('label') or target.get('name') or step['decision']['semantic']['target_id'],
                            'changed': ['verified']})
            done |= {'OPEN_SEARCH'} if operation in {'SEARCH_WEB', 'OPEN_WEBSITE'} else {'OPEN_APP'} if 'APP' in operation else set()
    looking, match, unclear = find_request(goal), None, False
    if looking and not history:
        match, unclear = _find(report, goal, desktop, looking, cancel_event)
        if timing:
            timing('find')
        if cancel_event is not None and cancel_event.is_set():
            report.update(outcome='cancelled', reason='Stopped while looking.')
            return report
        if match is None:
            report.update(outcome='incomplete', reason=f"I couldn't find “{looking.phrase}” in this window.")
            return report
        if not looking.then:
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason=f'“{looking.phrase}” is in view.')
            return report
        history.append({'verb': 'FIND', 'target': looking.phrase, 'changed': ['visible'],
                        'did': f'Found {looking.phrase!r}; it is in view.'})
    pressing = match is not None and looking.press
    apps = _apps(desktop, goal)
    clicking = bool(CLICKING.search(_unquoted(goal)))
    position = ordinal(goal)  # designates once, on the page where it was said
    before_keys, before_focus = set(), set()  # what the screen showed before the last step (empty after a hand-off)
    # The fast path's typed span is in the field already; the first generic step may not type it again.
    typed = any(s.get('verified') and s['decision']['semantic']['operation'] == 'TYPE_TEXT' for s in report['steps'])
    app_pid = None  # the loop acts only in the app it started in, or one its own step opened

    def useful(view):
        # What the next step could be offered: designated and new since the last step (the offer filter below).
        return frozenset(e.key for e in view['elements'] if (designated(goal, e, position) or 'TYPE' in e.verbs
                                                            and e.state.get('focused')) and e.key not in before_keys)

    area_confidence = None
    for _ in range(MAX_STEPS):
        if cancel_event is not None and cancel_event.is_set():
            report.update(outcome='cancelled', reason='Stopped before the next desktop effect; completed effects remain.')
            return report
        view = observe(desktop)
        if timing:
            timing('observe')
        if any(desktop.text.read(page, 'AXLoaded') is False for page in view['pages']):
            # A page still loading has no listeners yet; presses on it do nothing.
            _loaded(desktop, view)
            view = _settled(desktop, observe(desktop), useful)
        elif history and {'url', 'title', 'windows', 'pid'} & set(history[-1]['changed']):
            view = _settled(desktop, view, useful)
        if app_pid is None:
            app_pid = view['pid']
        elif view['pid'] != app_pid:
            report.update(outcome='incomplete', reason='The front app changed; no further effect was sent.')
            return report
        view['elements'] = [e for e in view['elements'] if e.key not in done]
        desktop.generic_view = view
        if timing:
            timing('settle')
        report.setdefault('generic_observations', []).append(view['diagnostics'])
        verified_steps = [s['decision']['semantic']['operation'] for s in report['steps'] if s['verified']]
        if pressing:
            # "click it" means the link or button the found words belong to; nothing is left for Jev to choose.
            node = next((piece.press for piece in match.pieces if piece.press is not None), None)
            element = next((e for e in view['elements'] if node is not None and 'PRESS' in e.verbs
                            and desktop.text.equal(e.element, node)), None)
            if element is None:
                report.update(outcome='incomplete', verified=False,
                              reason=f'“{looking.phrase}” is in view, but it is not a link or button; nothing was clicked.')
                return report
        elements = None
        if position is not None and not history and not any(e.state.get('position') == position for e in view['elements']):
            # A request that points at a result waits for the results to load.
            view = _settled(desktop, view, useful, results=bool(view['pages']))
            desktop.generic_view = view  # element ids belong to one scan; execute() must look them up in this one
        # After a page change, what the step opened is in the page; a renamed tab button is not new.
        navigated = bool(history) and view['browser'] and 'url' in history[-1]['changed']
        pointing = position is not None and any(e.state.get('position') == position for e in view['elements'])
        if history or clicking or pointing:
            # Follow-ups continue only into what the previous step opened: new controls the request names or designates,
            # or a newly focused field. Clicks offer only what the request names. Among results sharing the request's
            # words, only the first stands for them.
            elements = [e for e in view['elements']
                        if designated(goal, e, position) and (not history or e.key not in before_keys
                                                              and (e.web or not navigated))
                        or history and 'TYPE' in e.verbs and e.state.get('focused') and e.key not in before_focus]
            first = min((e.state['position'] for e in elements if 'position' in e.state), default=None)
            if pointing:
                # "the first video" designates by position; words in the request don't widen it.
                elements = [e for e in elements if e.state.get('position') == position
                            or history and 'TYPE' in e.verbs and e.state.get('focused')]
            elif position is None:
                elements = [e for e in elements if e.state.get('position') in (None, first)]
            if clicking and not history and not pointing:
                elements = [e for e in elements if called(goal, e.label)] or elements  # its exact name beats a shared word
            elements = _rank(goal, elements)[:16] if clicking else elements
        dictating = not history and not clicking and not pressing and re.fullmatch(
            r"\s*(?:type|write|dictate|insert)\s*(?:(?:in|into)\s+.*)?[.!?]*\s*", _unquoted(goal), re.I)
        if dictating:
            # "type undo that" asks only for typing: the boxes it could go in, never a control its words happen to name.
            elements = [e for e in (view['elements'] if elements is None else elements) if 'TYPE' in e.verbs]
            if not elements:
                report.update(outcome='unsupported', reason='No text box here can take that; nothing was typed.')
                return report
        if clicking and not history and not elements and not pressing and not KEYED.search(goal):
            if not looked_again and _late(desktop, goal, view, clicking):
                looked_again = True
                continue
            report.update(outcome='unsupported',
                          reason=f"Nothing in {view['name'] or 'the app in front'} is called that; no effect was sent.")
            return report
        if not pressing and len(elements if elements is not None else view['elements']) > MAX_CHOICE_OPTIONS - 1:
            elements, area = choose_area(goal, {**view, 'elements': elements or view['elements']}, {'transcription': goal, 'desktop_state': {
                'active_application': {'name': view['name'], 'bundle_identifier': view['bundle']},
                'verified_steps': verified_steps, 'history': history}}, ask)
            report['steps'].append({'index': len(report['steps']) + 1, 'decision': area.to_dict(),
                                    'effect_sent': False, 'verified': False, 'generic': True})
            area_confidence = area.confidence
        focused = [e for e in elements or () if e.state.get('focused')] if dictating else []
        spoken = [key for key in extract_payloads(goal) if key != 'none'] if dictating else []
        if pressing:
            verb, target, payload, payloads = 'PRESS', element.id, 'none', {'none': {}}
            decision = _local_decision(verb, target, element.label)
        elif len(focused) == 1 and len(spoken) == 1 and not re.search(r"\b(?:in|into)\s", _unquoted(goal), re.I):
            # "type X" with the cursor in a box has one meaning: type there, without asking Jev (the words stay here).
            verb, target, payload, payloads = 'TYPE', focused[0].id, spoken[0], extract_payloads(goal)
            decision = _local_decision(verb, target, focused[0].label)
        else:
            verb, target, payload, payloads, decision = decide(goal, view, history, verified_steps, ask, apps, elements,
                                                               withheld=done & {'OPEN_SEARCH', 'OPEN_APP'}
                                                               | ({'KEY'} if history and history[-1]['verb'] != 'TYPE'
                                                                  or clicking and not history and not KEYED.search(goal)
                                                                  or dictating else set())
                                                               | ({'TYPE'} if typed else set()),
                                                               area_confidence=area_confidence, dictating=bool(dictating))
        typed, area_confidence = False, None
        if decision is None:
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason='Nothing further could be done after the observed effects; exact completion is not proven.')
            return report
        step = {'index': len(report['steps']) + 1, 'decision': decision.to_dict(), 'effect_sent': False,
                'verified': False, 'generic': True}
        report['steps'].append(step)
        report['decision'] = step['decision']
        if timing:
            timing('jev')
        chosen = next((e for e in view['elements'] if e.id == target), None)
        if (not history and not looked_again and not pressing and not clicking and position is None
                and (verb == 'UNSUPPORTED' or verb == 'PRESS' and chosen and chosen.role != 'AXCheckBox' and not _leads(goal, chosen.label))
                and _late(desktop, goal, view, clicking)):
            looked_again = True
            step['verification'] = {'reason': 'control_appeared', 'changed': []}
            continue
        if verb == 'UNSUPPORTED' and history:
            verb = 'DONE'  # nothing further to do after verified effects
        if verb == 'DONE':
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason='Jev judged the request done after observed effects; exact completion is not proven.')
            return report
        if verb == 'UNSUPPORTED':
            report.update(outcome='unsupported',
                          reason=f"Nothing in {view['name'] or 'the app in front'} matches this command; no further effect was sent.")
            return report
        action = build_action(goal, verb, target, payloads[payload].get('text'), view, desktop, apps, follow_up=bool(history))
        decision = replace(decision, selected_candidate=action)
        step['decision'] = report['decision'] = decision.to_dict()
        element = next((e for e in view['elements'] if e.id == target), None)
        wanted = _wanted(goal) if verb == 'PRESS' and element is not None else None
        if wanted is not None and element.state.get('checked') is wanted:
            # A press flips a checkbox, so "check it" on a ticked box would untick it.
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason=f"{element.label!r} is already {'on' if wanted else 'off'}; nothing was changed.")
            return report
        verdict = judge(goal, element, action, decision.confidence, auto_approve_basic=auto_approve_basic)
        if pressing and unclear and verdict == 'allow':
            verdict = 'confirm'  # the words match more than one control
        report['safety'] = verdict
        if verdict == 'deny':
            report.update(outcome='blocked', reason='This action is outside the local safety boundary.')
            return report
        if timing:
            timing('safety')
        if verdict == 'confirm' and not approve(action):
            report.update(outcome='incomplete' if history else 'rejected',
                          reason='Not approved; no further effect was sent.' if history else 'Not approved; no effect was sent.')
            return report
        before = digest(desktop, view, element)
        previous = before_keys, before_focus, report['effect_sent'], report['verified']
        before_keys = {e.key for e in view['elements']}
        before_focus = {e.key for e in view['elements'] if e.state.get('focused')}
        check = None if verb == 'TYPE' else proof(desktop, view, verb, element, action)
        settled = Settled(desktop.text, view['window']) if verb == 'PRESS' and check is None and element.role != 'AXLink' else None
        report['effect_sent'] = step['effect_sent'] = True
        report['verified'] = False
        if timing:
            timing('approval')
        try:
            desktop.execute(action)
        except Relabeled:
            if looked_again or pressing:
                raise
            # A page still drawing its controls renames them. Nothing was sent, so choose and check once more from the start.
            looked_again, step['effect_sent'] = True, False
            step['verification'] = {'reason': 'element_changed', 'changed': []}
            before_keys, before_focus, report['effect_sent'], report['verified'] = previous
            continue
        if timing:
            timing('execution')
        # Typing already checked the field's exact value; a step with no exact check needs some observed change.
        verified, what = (True, ['typed']) if verb == 'TYPE' else changed(
            desktop, view, element, before, cancel_event, check, SETTLE_PAGE_SECONDS if verb == 'OPEN_SEARCH' else None, settled)
        exact = verb == 'TYPE' or check is not None
        step.update(verified=verified, verification={
            'reason': ('exact_effect' if exact else 'generic_effect') if verified else 'no_change', 'changed': what})
        report['verified'] = verified
        if timing:
            timing('verify')
        if 'pid' in what and verb not in {'OPEN_APP', 'OPEN_SEARCH', 'NEW_TAB'}:
            # A link opens in its own browser; any other app coming forward is not this step's effect.
            # Another app came forward on its own (or the user switched); its change is not this step's effect.
            step.update(verified=False, verification={'reason': 'front_app_changed', 'changed': what})
            report.update(verified=False, outcome='incomplete', reason='The front app changed; no further effect was sent.')
            return report
        if 'pid' in what:
            app_pid = None  # the step opened another app on purpose; continue there
        if not verified:
            report.update(outcome='unverified', reason=f'{verb.title()} produced no observable change; it was not retried.')
            return report
        history.append({'verb': verb, 'target': (element.label if element else target), 'did': _summary(verb, target, action),
                        'changed': what})
        done.add(element.key if element else verb if verb in {'OPEN_SEARCH', 'OPEN_APP'} else target)
        if verb == 'OPEN_SEARCH' and SEARCHING.match(goal.strip()) and re.findall(r'\w+', payloads[payload]['text']) == re.findall(r'\w+', goal):
            # The question was the whole query ("what's the weather in Toronto"); "play lofi beats" still has a verb to do.
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason='The whole request was searched and its results opened; exact completion is not proven.')
            return report
        # Typed text often still needs committing (Enter in a rename box), so typing always gets the "done?" check.
        if verb != 'TYPE' and decision.probabilities.get('finishes', {}).get('done_after', 0) >= CONFIDENT:
            # Jev said this step would finish the request, and it took effect: skip the re-scan and the "done?" request.
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason='Jev expected this step to finish the request and it took effect; exact completion is not proven.')
            return report
        if pressing:
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason=f'“{looking.phrase}” was found and pressed; exact completion is not proven.')
            return report
        if element is not None and 'position' in element.state:
            # "the second one" names exactly one target; acting on it completes the request.
            report.update(outcome='completed', verified=True, completion_scope='generic_effects',
                          reason='The designated result was opened; exact completion is not proven.')
            return report
    report.update(outcome='incomplete', reason=f'The {MAX_STEPS}-step limit was reached; completed effects remain.')
    return report

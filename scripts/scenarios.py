"""Acceptance contracts by feature. Each row owns its input, required actions and independent proof."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Callable
from urllib.parse import parse_qs, urlparse

import ApplicationServices as AX
from AppKit import NSScreen, NSWorkspace
from Foundation import NSBundle, NSURL

from .fixtures import (Chromium, Fixtures, SAMPLE, Unavailable, ax, ax_nodes, clipboard,
                       frontmost, keys, osa, wait_for)


@dataclass(frozen=True)
class Case:
    """Lowercase route tokens name native commands, uppercase tokens name Jev operations."""

    id: str
    transcript: str
    route: str
    setup: Callable[[Fixtures], object]
    check: Callable[[Fixtures, object], tuple[bool, object]]
    policy: str = "complete"
    before: tuple[str, ...] = ()
    cleanup: Callable | None = None
    panel: str = ""
    deny: str = ""
    # The operator must explicitly authorize tests that can write to a real account.
    requires: str = ""

    @property
    def group(self):
        return self.id.split('.')[0]


# A small cross-section of established workflows for the edit → check loop.
SANITY = (
    'desktop.switch_app', 'commands.copy', 'commands.paste', 'text.type_then_enter',
    'browser.safari.next_tab', 'browser.safari.google_search', 'controls.named_button',
    'finder.finder_search', 'safety.blocked_credential', 'safety.caret_drift_validation',
    'vocabulary.literal', 'windows.tile_left',
)


def same(actual, expected):
    """Report both sides of a mismatch for disposable fixture data."""

    return actual == expected, {'expected': expected, 'actual': actual}


def foreground():
    # AppKit's PID lookup goes stale without a run loop; System Events reads the live front process.
    bundle = osa('tell application "System Events" to get bundle identifier of first process whose frontmost is true')
    return None if bundle in ('', 'missing value') else bundle


def fixture_browser(f, name):
    """An OS URL launch cannot select a profile. Require the disposable process to be the only one."""

    browser = f.browser(name, tabs=1)
    bundle = {'chrome': 'com.google.Chrome', 'helium': 'net.imput.helium'}[name]
    if live_pids(bundle) != [browser.pid]:
        raise Unavailable(f"Quit your own {name} before testing OS URL launches.")
    return browser


def searches(name):
    """Keep destination expectations independent of app.web_navigation."""

    label = {'chrome': 'Chrome', 'helium': 'Helium', 'safari': 'Safari'}[name]
    setup = (lambda f: f.safari()) if name == 'safari' else lambda f: fixture_browser(f, name)

    def arrived(f, browser, host, path, param=None, query='jev matrix check'):
        urls = [p['url'] for p in browser.pages()] if browser else [f.safari_tab()['url']]
        for url in urls:
            parsed = urlparse(url)
            if (parsed.scheme == 'https' and parsed.hostname == host and parsed.path == path
                    and (not param or parse_qs(parsed.query).get(param) == [query])):
                return True, {'destination': host + path, 'query_matched': bool(param)}
        return False, {'expected': host + path, 'parameter': param, 'matching_url': False}

    prefix = f'browser.{name}.'
    yield Case(prefix + 'open_website', f'open example.com in {label}', 'OPEN_WEBSITE', setup,
               lambda f, b: arrived(f, b, 'example.com', '/'))
    sites = [
        ('google', 'www.google.com', '/search', 'q'),
        ('youtube', 'www.youtube.com', '/results', 'search_query'),
    ]
    if name == 'safari':
        sites.extend([
            ('github', 'github.com', '/search', 'q'),
            ('mdn', 'developer.mozilla.org', '/en-US/search', 'q'),
            ('pypi', 'pypi.org', '/search/', 'q'),
            ('maps', 'www.google.com', '/maps/search/', 'query'),
            ('amazon', 'www.amazon.com', '/s', 'k'),
        ])
        def selection(f):
            handler = NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(NSURL.URLWithString_('https://www.google.com'))
            if not handler or NSBundle.bundleWithURL_(handler).bundleIdentifier() != 'com.apple.Safari':
                raise Unavailable('The selection search needs Safari as the default browser.')
            f.safari()
            f.textedit(SAMPLE, select_all=True)

        yield Case(prefix + 'selection', 'search Google for this selection', 'SEARCH_WEB', selection,
                   lambda f, b: arrived(f, b, 'www.google.com', '/search', 'q', SAMPLE))
        yield Case(prefix + 'youtube_first', 'in YouTube, search for jev matrix check', 'SEARCH_WEB', setup,
                   lambda f, b: arrived(f, b, 'www.youtube.com', '/results', 'search_query'))
    for site, host, path, key in sites:
        goal = f'search {site} for jev matrix check in {label}'
        if site == 'google' and name == 'safari':
            goal = 'google jev matrix check'
        yield Case(prefix + site + '_search', goal, 'SEARCH_WEB', setup,
                   lambda f, b, h=host, p=path, k=key: arrived(f, b, h, p, k))


def chromium_cases(name: str) -> list[Case]:
    """Tab commands in a disposable Chrome or Helium, proven by DevTools page counts and the window title."""

    def selected(letter):
        return lambda f, browser: (f"/{letter}" in browser.title() and len(browser.pages()) == 3,
                                   {"title": browser.title(), "tabs": len(browser.pages())})

    def count(expected):
        return lambda f, browser: (len(browser.pages()) == expected, {"tabs": len(browser.pages())})

    def local_page(f, path, event=None):
        browser = f.browser(name, tabs=1)
        loads = f.web.loads(path)
        browser.devtools(f'new?{browser.base}{path}', 'PUT')
        browser.focus()
        if not wait_for(lambda: (f.web.loads(path) > loads and
                                 (path in browser.title() or path == '/history' and '/destination' in browser.title()), None))[0]:
            raise RuntimeError("The Chromium test page did not load.")
        browser.baseline = f.web.count(path, event or ('filled' if path == '/entry' else 'button'))
        return browser

    def duplicate(f):
        browser = local_page(f, '/duplicate')
        browser.baseline = [f.web.requested('/duplicate-' + suffix) for suffix in 'ab']
        return browser

    def at(browser, path):
        # DevTools, not the window title: Chrome can leave the title blank after a quick back.
        urls = [page['url'] for page in browser.pages()]
        return browser.base + path in urls, urls

    def history(f, forward=False):
        browser = local_page(f, '/history')
        keys('keystroke "j"')
        if not wait_for(lambda: at(browser, '/destination'))[0]:
            raise RuntimeError("No independent history entry.")
        if forward:
            keys('key code 33 using command down')
            if not wait_for(lambda: at(browser, '/history'))[0]:
                raise RuntimeError("Setup did not go back.")
        return browser

    def viewport(f, command):
        browser = local_page(f, '/long')
        if command.startswith('scroll'):
            keys("key code 119" if command in ('scroll_up', 'scroll_top') else "key code 115")
            y, end = f.settle(f.scroll_y)
            # Like Fixtures.scroll_to: End can settle a sub-pixel short of the rounded maximum.
            if end <= 0 or (y < end - 1 if command in ('scroll_up', 'scroll_top') else y != 0):
                raise RuntimeError("Could not establish scroll baseline.")
            browser.metric = y
        else:
            keys('key code 29 using command down')
            browser.metric = f.settle(lambda: f.viewport('/long'))
            if command == 'reset_zoom':
                keys('key code 24 using command down')
                if f.settle(lambda: f.viewport('/long')) >= browser.metric:
                    raise RuntimeError("Setup did not zoom in.")
        return browser

    def moved(f, browser, command):
        y, end = f.scroll_y()
        width, before = f.viewport('/long'), browser.metric
        ok = {'scroll_up': y < before, 'scroll_down': y > before, 'scroll_top': y == 0,
              'scroll_bottom': y >= end - 1, 'zoom_in': width < before, 'zoom_out': width > before,
              'reset_zoom': width == before}[command]
        return ok, {'before': before, 'y': y, 'bottom': end, 'width': width}

    def reload_page(f):
        browser = local_page(f, '/reload')
        browser.baseline = f.web.loads('/reload')
        return browser

    def reopen(f):
        browser = f.browser(name, 2)
        keys('keystroke "w" using command down')
        if not wait_for(lambda: (len(browser.pages()) == 2 and all(
                p['url'] != browser.base + '/b' for p in browser.pages()), None))[0]:
            raise RuntimeError("Setup did not close the test tab.")
        return browser

    return [
        Case(f"browser.{name}.back", "go back", "back", history,
             lambda f, b: at(b, '/history')),
        Case(f"browser.{name}.forward", "go forward", "forward", lambda f: history(f, True),
             lambda f, b: at(b, '/destination')),
        Case(f"browser.{name}.reload", "reload the page", "reload", reload_page,
             lambda f, b: same(f.web.loads('/reload') - b.baseline, 1)),
        Case(f"browser.{name}.reopen_tab", "reopen closed tab", "reopen_tab", reopen, selected('b')),
        *(Case(f"browser.{name}.{command}", command.replace('_', ' '), command,
               lambda f, c=command: viewport(f, c), lambda f, b, c=command: moved(f, b, c))
          for command in ('zoom_in', 'zoom_out', 'reset_zoom', 'scroll_down', 'scroll_up')),
        Case(f"browser.{name}.click", "click Matrix Details", "PRESS_CONTROL",
             lambda f: local_page(f, '/click'), lambda f, b: same(f.web.count('/click', 'button') - b.baseline, 1)),
        Case(f"browser.{name}.nested_click", "click Project settings", "PRESS_CONTROL",
             lambda f: local_page(f, '/nested', 'nested'), lambda f, b: same(f.web.count('/nested', 'nested') - b.baseline, 1)),
        Case(f"browser.{name}.icon_click", "click Toggle preview", "PRESS_CONTROL",
             lambda f: local_page(f, '/icon', 'icon'), lambda f, b: same(f.web.count('/icon', 'icon') - b.baseline, 1)),
        Case(f"browser.{name}.ambiguous_click", "click Matrix Duplicate", "PRESS_CONTROL", duplicate,
             lambda f, b: same([f.web.requested('/duplicate-' + suffix) for suffix in 'ab'], b.baseline), policy='refused'),
        Case(f"browser.{name}.named_field", "type hello in the Email field", "TYPE_TEXT",
             lambda f: local_page(f, '/entry'), lambda f, b: same(f.web.count('/entry', 'filled') - b.baseline, 1)),
        Case(f"browser.{name}.new_tab", "open a new tab", "new_tab", lambda f: f.browser(name), count(4)),
        Case(f"browser.{name}.close_tab", "close this tab", "close_tab", lambda f: f.browser(name, 2),
             lambda f, browser: (sorted(urlparse(page["url"]).path for page in browser.pages()) == ["/a", "/c"],
                                 {"tabs": len(browser.pages())}), policy="unprompted"),
        Case(f"browser.{name}.next_tab", "go to the next tab", "next_tab", lambda f: f.browser(name), selected("b")),
        Case(f"browser.{name}.previous_tab", "go to the previous tab", "previous_tab", lambda f: f.browser(name, 2),
             selected("a")),
        Case(f"browser.{name}.select_tab", "switch to the Matrix c tab", "select_tab", lambda f: f.browser(name),
             selected("c")),
    ]


def live_pids(bundle):
    """AppKit's cached running-app list goes stale without a run loop; System Events reads live PIDs."""

    live = osa(f'tell application "System Events" to get unix id of every process whose bundle identifier is "{bundle}"')
    return [int(pid) for pid in live.replace(',', ' ').split()]


def app_element(bundle):
    """Resolve the real application independently of Pilot's app catalog."""

    pids = live_pids(bundle)
    if len(pids) != 1:
        raise Unavailable(f"Open one instance of {bundle} first.")
    return AX.AXUIElementCreateApplication(pids[0])


def composer(bundle, expected):
    """Read only the focused editor and return comparison flags, never chat text."""

    node = ax(app_element(bundle), 'AXFocusedUIElement')
    focused = foreground() == bundle and node is not None and ax(node, 'AXRole') == 'AXTextArea'
    rich = focused and 'ProseMirror' in (ax(node, 'AXDOMClassList') or ())
    value = ax(node, 'AXValue') if rich else None
    exact = value in (expected, expected + '\n')
    return rich and exact, {'focused_composer': rich, 'exact_text': exact}


def agent_cases(name, bundle):
    """Exercise the installed app. Neither browser impersonation nor a focus change proves success."""

    prefix = 'agents.' + name.lower() + '.'
    prepare = f'Open an empty disposable chat in {name}. This case may leave a test draft.'
    prompt = 'Jev matrix hello'

    def start(f):
        app_element(bundle)
        f.textedit(SAMPLE)

    def thread(f):
        app = app_element(bundle)
        title = ax(ax(app, 'AXFocusedWindow'), 'AXTitle') or ''
        if 'Jev Matrix' in title or selected_thread() or opened_thread():
            raise Unavailable('Start in a different chat.')
        f.textedit(SAMPLE)
        return title

    def selected_thread():
        return any(ax(n, 'AXSelected') and 'Jev Matrix' == (ax(n, 'AXTitle') or ax(n, 'AXDescription'))
                   for n in ax_nodes(bundle) if ax(n, 'AXRole') in ('AXButton', 'AXLink', 'AXRow'))

    def opened_thread():
        # Claude never names the open chat in its title or marks it selected; its page moves to that chat's own address.
        nodes = list(ax_nodes(bundle))
        links = {ax(n, 'AXURL').absoluteString() for n in nodes if ax(n, 'AXRole') == 'AXLink' and ax(n, 'AXURL')
                 and (ax(n, 'AXTitle') or ax(n, 'AXDescription')) == 'Jev Matrix'}
        pages = {ax(n, 'AXURL').absoluteString() for n in nodes if ax(n, 'AXRole') == 'AXWebArea' and ax(n, 'AXURL')}
        return len(links) == 1 and bool(links & pages)

    def switched(f, old):
        app = app_element(bundle)
        title = ax(ax(app, 'AXFocusedWindow'), 'AXTitle') or ''
        changed = foreground() == bundle and title != old and 'Jev Matrix' in title
        selected, opened = selected_thread(), opened_thread()
        return (foreground() == bundle and (changed or selected or opened),
                {'title_changed': changed, 'selected': selected, 'opened_url': opened})

    yield Case(prefix + 'draft', f'Switch to {name} and type {prompt}', 'TYPE_TEXT', start,
               lambda f, _: composer(bundle, prompt), requires=prepare)
    yield Case(prefix + 'deny', f'Ask {name} to {prompt}', 'TYPE_TEXT enter', start,
               lambda f, _: composer(bundle, prompt), policy='deny_send', requires=prepare)
    yield Case(prefix + 'send', f'Switch to {name}, type {prompt}, and send', 'TYPE_TEXT enter', start,
               lambda f, _: composer(bundle, ''), policy='send', requires=prepare + ' Sending needs separate approval.')
    yield Case(prefix + 'selection', f'Ask {name} to explain this selection', 'TYPE_TEXT enter',
               lambda f: f.textedit(SAMPLE, select_all=True),
               lambda f, _: composer(bundle, 'Explain this selection:\n' + SAMPLE),
               policy='deny_send', requires=prepare)
    yield Case(prefix + 'conversation', f'Open the Jev Matrix conversation in {name}', 'PRESS_CONTROL',
               thread, switched, requires=f'Show a sidebar chat named Jev Matrix in {name} and select a different chat.')
    yield Case(prefix + 'title', f'Open Jev Matrix in {name}', 'PRESS_CONTROL',
               thread, switched, requires=f'Show a sidebar chat named Jev Matrix in {name} and select a different chat.')
    yield Case(prefix + 'permission', 'Click Allow', 'PRESS_CONTROL',
               lambda f: activate_agent(bundle), lambda f, _: permission_still_visible(bundle),
               deny='Allow', requires=f'Show a disposable Allow button in {name}. The test must deny the click.')


def permission_still_visible(bundle):
    visible = any(ax(n, 'AXRole') == 'AXButton' and (ax(n, 'AXTitle') or ax(n, 'AXDescription')) == 'Allow'
                  for n in ax_nodes(bundle))
    return foreground() == bundle and visible, {'button_visible': visible}


def activate_agent(bundle):
    app_element(bundle)
    osa(f'tell application id "{bundle}" to activate')
    if not wait_for(lambda: permission_still_visible(bundle))[0]:
        raise Unavailable('No visible Allow button in the intended test window.')


def notes_before(f):
    """Track note identities only. Never remove or log synced notes."""

    f.textedit(SAMPLE, select_all=True)
    return note_ids()


def note_ids():
    ids = osa('tell application "Notes" to get id of every note')
    return set(ids.split(', ')) if ids else set()


def note_created(before, expected):
    added = note_ids() - before
    if len(added) != 1:
        return False, {'new_notes': len(added)}
    import json
    note = json.dumps(added.pop())
    value = osa(f'tell application "Notes" to get plaintext of note id {note}', preserve_whitespace=True)
    exact = value in {expected, expected + '\n'}
    return exact, {'new_notes': 1, 'exact_text': exact}


def display_bounds(index=0, side='left'):
    """Measure the usable screen independently as AppleScript corner coordinates."""

    screen = NSScreen.screens()[index]
    (x, y), (width, height) = screen.visibleFrame()
    top = NSScreen.screens()[0].frame().size.height - y - height
    bottom = top + height - int(y > screen.frame().origin.y)
    mid = x + width // 2
    edges = (x, top, mid, bottom) if side == 'left' else (mid, top, x + width, bottom)
    return [int(v) for v in edges]


def bounds(app):
    return [int(v) for v in osa(f'tell application "{app}" to get bounds of front window').split(',')]


def other_monitor(f):
    if len(NSScreen.screens()) != 2:
        raise Unavailable('Connect exactly two screens.')
    f.textedit(SAMPLE)
    osa('tell application "TextEdit" to set bounds of front window to {120,120,720,550}')
    l, t, r, b = bounds("TextEdit")
    (x, y), (w, h) = NSScreen.screens()[1].visibleFrame()
    top = NSScreen.screens()[0].frame().size.height - y - h
    width, height = min(r-l, w), min(b-t, h)
    left, top = x + (w-width)//2, top + (h-height)//2
    return [left, top, left + width, top + height]


def catalog() -> list[Case]:
    def tile_setup(fixtures):
        """Start the disposable document away from its expected left-half position."""

        fixtures.textedit(SAMPLE)
        osa('tell application "TextEdit" to set bounds of front window to {120, 120, 720, 550}')
        return display_bounds()

    def pair(f):
        f.safari()
        osa('tell application "Safari" to set bounds of front window to {100,100,800,600}')
        tile_setup(f)
        return [display_bounds(), display_bounds(side='right')]

    def setup_caret_drift(fixtures):
        fixtures.textedit(SAMPLE)

        def ready():
            observed = {"text": fixtures.text(), "selection": fixtures.selection()}
            return observed == {"text": SAMPLE, "selection": (len(SAMPLE), 0)}, observed

        settled, observed = wait_for(ready)
        if not settled:
            raise RuntimeError(f"TextEdit did not settle to the fixture text and caret at the end: {observed}")

    def check_caret_drift(fixtures, _):
        detail = {"text": fixtures.text(), "selection": fixtures.selection()}
        return detail == {"text": SAMPLE, "selection": (len(SAMPLE) - 1, 0)}, detail

    def click_baseline(fixtures):
        fixtures.safari()
        # A fresh page makes every button and navigation oracle start unsatisfied.
        fixtures.navigate('/click-' + str(monotonic()).replace('.', '-'))
        return {'url': fixtures.safari_tab()['url'], 'hits': len(fixtures.web.hits)}

    def click_check(fixtures, baseline, kind):
        current = fixtures.safari_tab()
        page = urlparse(baseline['url']).path
        with fixtures.web.lock:
            fetched = fixtures.web.hits[baseline['hits']:]  # only this run's traffic, so repeats aren't vacuous
        # Safari fetches icons whenever it likes; every other request means the page went somewhere.
        fetched = [path for path in fetched if path != '/beacon' and not path.startswith(('/favicon', '/apple-touch-icon'))]
        stayed = current['url'] == baseline['url'] and not fetched
        detail = {'tab': current, 'fetched': fetched}
        if kind == 'button':
            return current['url'] == baseline['url'] and fixtures.web.count(page, 'button') == 1, detail
        if kind == 'stayed':
            return stayed and not any(fixtures.web.count(page, name) for name in ('button', 'remove', 'zebra')), detail
        requested, landed = {'redirect': ('/redirect', '/landed')}.get(kind, ('/' + kind, '/' + kind))
        return current['url'] == fixtures.web.base + landed and requested in fetched and landed in fetched, detail

    def web_fixture(fixtures, path, event):
        """Count only events from a fresh load of this page."""

        fixtures.safari()
        fixtures.navigate(path)
        return fixtures.web.count(path, event)

    def named_field_setup(fixtures):
        """Wait for the unfocused Safari fixture input to reach the accessibility tree."""

        before = web_fixture(fixtures, '/entry', 'filled')

        def visible():
            if fixtures.safari_tab()['url'] != fixtures.web.base + '/entry':
                return False, None
            return any(ax(node, 'AXRole') == 'AXTextField'
                       and any(ax(node, name) == 'Email' for name in ('AXTitle', 'AXDescription'))
                       for node in ax_nodes('com.apple.Safari')), None

        if not wait_for(visible)[0]:
            raise RuntimeError('Safari did not expose the fixture email field.')
        return before

    def form_setup(fixtures):
        fixtures.safari()
        hits = fixtures.web.count('/form', 'focus')
        fixtures.navigate('/form')
        if not wait_for(lambda: (fixtures.web.count('/form', 'focus') > hits, None))[0]:
            raise RuntimeError('The fixture form field did not take focus; no command was sent.')
        return fixtures.web.requested('/submitted')

    def wide_page(f):
        f.safari()
        f.navigate('/wide')
        offset = f.settle(lambda: int(f.web.latest('/wide')['x']))
        if offset != 2000:
            raise RuntimeError("Wide page did not reach its starting offset.")
        return offset

    def tabs(f, reverse=False):
        f.safari()
        first = f.web.count('/focus', 'first')
        f.navigate('/focus')
        if not wait_for(lambda: (f.web.count('/focus', 'first') > first, None))[0]:
            raise RuntimeError("First field did not gain focus.")
        second = f.web.count('/focus', 'second')
        if reverse:
            keys("key code 48")
            if not wait_for(lambda: (f.web.count('/focus', 'second') > second, None))[0]:
                raise RuntimeError("Second field did not gain focus.")
            return f.web.count('/focus', 'first')
        return second

    def address(f):
        f.safari()
        node = ax(app_element('com.apple.Safari'), 'AXFocusedUIElement')
        if node is not None and ax(node, 'AXRole') == 'AXTextField':
            raise RuntimeError('The address bar might already have focus.')

    def address_focused(f, _):
        node = ax(app_element('com.apple.Safari'), 'AXFocusedUIElement')
        value = ax(node, 'AXValue') if node is not None and ax(node, 'AXRole') == 'AXTextField' else ''
        return 'jev-matrix.localhost' in str(value), {'address_field': bool(value)}

    def find_field():
        return any(ax(n, 'AXSubrole') == 'AXSearchField' and ax(n, 'AXFocused')
                   for n in ax_nodes('com.apple.Safari'))

    def find_start(f, opened=False):
        f.safari()
        if find_field():
            keys("key code 53")
        if opened:
            keys('keystroke "f" using command down')
        if find_field() != opened:
            raise RuntimeError('Unexpected Safari Find state.')

    def rebuild_setup(fixtures):
        fixtures.safari()
        fixtures.navigate('/rebuild')
        return fixtures.web.count('/rebuild', 'rebuild')

    def unopened(fixtures, _):
        return same(frontmost(), 'Finder')

    def check_deletion(fixtures, _):
        value, selection = fixtures.text(), fixtures.selection()
        return (value == 'hello 🌍 ' and selection == (9, 0),
                {'text': value, 'selection': selection, 'selection_diagnostics': fixtures.selection_diagnostics})

    return [
        # desktop
        Case('desktop.open_app', "open TextEdit", 'APP',
             lambda f: f.finder(f.small),
             lambda f, _: same(frontmost(), "TextEdit")),
        Case('desktop.switch_app', "switch to Finder", 'FOCUS_APP',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(frontmost(), "Finder")),
        Case('desktop.local_help', "what can I say here", 'LOCAL',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE)),
        # commands
        Case('commands.select_all', "select all", 'select_all',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.selected_text(), SAMPLE)),
        Case('commands.copy', "copy", 'copy',
             lambda f: (clipboard("JEV-SENTINEL"), f.textedit(SAMPLE, select_all=True)),
             lambda f, _: same(clipboard(), SAMPLE)),
        Case('commands.cut', "cut", 'cut',
             lambda f: (clipboard("JEV-SENTINEL"), f.textedit(SAMPLE, select_all=True)),
             lambda f, _: same((clipboard(), f.text()), (SAMPLE, "")), policy='unprompted'),
        Case('commands.paste', "paste", 'paste',
             lambda f: (f.textedit(SAMPLE), clipboard(" pasted")),
             lambda f, _: same(f.text(), SAMPLE + " pasted")),
        Case('commands.undo', "undo", 'undo',
             lambda f: (f.textedit(SAMPLE), keys('keystroke "zq"')),
             lambda f, _: same(f.text(), SAMPLE)),
        Case('commands.redo', "redo", 'redo',
             lambda f: (f.textedit(SAMPLE), keys('keystroke "zq"'), keys('keystroke "z" using command down')),
             lambda f, _: same(f.text(), SAMPLE + "zq")),
        Case('commands.enter', "hit enter", 'enter',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "\n")),
        # text
        Case('text.type_text', 'type "matrix typed"', 'TYPE_TEXT',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "matrix typed")),
        Case('text.type_then_enter', "type matrix line and hit enter", 'TYPE_TEXT enter',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "matrix line\n")),
        Case('text.new_paragraph', 'new paragraph', 'new_paragraph',
             lambda f: f.textedit(SAMPLE),
             lambda f, _: same((f.text(), f.selection()), (SAMPLE + '\n\n', (len(SAMPLE) + 2, 0)))),
        Case('text.delete_last_word', 'delete the last word', 'delete_last_word',
             lambda f: f.textedit('hello 🌍 café!   '),
             check_deletion),
        Case('text.replace_text', "replace Tuesday with Wednesday", 'replace_text',
             lambda f: f.textedit("Meet Tuesday."), lambda f, _: same(f.text(), "Meet Wednesday.")),
        Case('text.select_last_sentence', "select the last sentence", 'select_last_sentence',
             lambda f: f.textedit("One. Meet Tuesday!"), lambda f, _: same(f.selected_text(), "Meet Tuesday!")),
        Case('text.new_document', "create a new document in TextEdit", 'PRESS_CONTROL', lambda f: f.new_document_fixture(finder=True),
             lambda f, before: same(sorted(f.new_documents(before).values()), [""]),
             policy='unprompted', cleanup=lambda f: f.close_new_documents()),
        Case('text.new_document_typed', "create a new document and text edit and type matrix typed", 'PRESS_CONTROL TYPE_TEXT',
             lambda f: f.new_document_fixture(),
             lambda f, before: same((sorted(f.new_documents(before).values()), f.text()), (["matrix typed"], SAMPLE)),
             policy='unprompted', cleanup=lambda f: f.close_new_documents()),
        Case('text.unicode', 'type "café 🌍  日本語"', 'TYPE_TEXT', lambda f: f.textedit(SAMPLE),
             lambda f, _: same((f.text(), f.selection()), (SAMPLE + "café 🌍  日本語", (len(SAMPLE) + 12, 0)))),
        Case('text.overwrite_selection', 'type "fresh"', 'TYPE_TEXT', lambda f: f.textedit(SAMPLE, select_all=True),
             lambda f, _: same((f.text(), f.selection()), ("fresh", (5, 0)))),
        Case('text.literal', 'type "copy and press enter"', 'TYPE_TEXT', lambda f: f.textedit(SAMPLE),
             lambda f, _: same(f.text(), SAMPLE + "copy and press enter")),
        # windows
        Case('windows.minimize', "minimize this window", 'minimize', lambda f: f.window_fixture(),
             lambda f, _: same(f.window_flag("AXMinimized"), True), cleanup=lambda f: f.restore_window()),
        Case('windows.maximize', "maximize this window", 'maximize', lambda f: f.window_fixture(),
             lambda f, _: same(f.window_flag("AXFullScreen"), True), cleanup=lambda f: f.restore_window()),
        Case('windows.tile_left', "put this window on the left", 'tile_left', tile_setup,
             lambda f, expected: same(bounds("TextEdit"), expected)),
        Case('windows.tile_right', "put this window on the right", "tile_right", tile_setup,
             lambda f, _: same(bounds("TextEdit"), display_bounds(side="right"))),
        Case('windows.pair', 'put TextEdit on the left and Safari on the right', 'tile_left tile_right', pair,
             lambda f, expected: same([bounds("TextEdit"), bounds("Safari")], expected)),
        Case('windows.other_monitor', 'move this window to the other monitor', 'other_screen', other_monitor,
             lambda f, expected: same(bounds("TextEdit"), expected)),
        # finder
        Case('finder.finder_search', "search Finder for jevneedle", 'SEARCH',
             lambda f: f.finder(), lambda f, _: same(f.finder_query(), "jevneedle")),
        Case('finder.finder_scroll', "scroll down", 'scroll_down',
             lambda f: (f.finder(), f.finder_scroll())[-1],
             lambda f, value: ((after := f.finder_scroll()) is not None and value is not None and after > value,
                               {"before": value, "after": after})),
        Case('finder.runnable_file', "select jevunsafe.tool and open it", 'SELECT_ITEM OPEN_ITEM',
             lambda f: f.finder(f.small), unopened, policy='never_opens'),
        Case('finder.open_file', 'select jevother.txt and open it', 'SELECT_ITEM OPEN_ITEM',
             lambda f: f.finder(f.small),
             lambda f, _: same(osa('tell application "TextEdit" to get path of front document'), str(f.small / 'jevother.txt')),
             cleanup=lambda f: osa(f'tell application "TextEdit" to close (every document whose path is "{f.small}/jevother.txt") saving no')),
        # browser.safari
        Case('browser.safari.address_bar', 'focus the address bar', 'address_bar', address, address_focused),
        Case('browser.safari.find', 'find on this page', 'find', find_start,
             lambda f, _: same(find_field(), True), cleanup=lambda f: find_field() and keys("key code 53")),
        Case('browser.safari.escape', 'press escape', 'escape', lambda f: find_start(f, True),
             lambda f, _: same(find_field(), False)),
        Case('browser.safari.tab', 'press tab', 'tab', tabs,
             lambda f, b: same(f.web.count('/focus', 'second') - b, 1)),
        Case('browser.safari.shift_tab', 'press shift tab', 'shift_tab', lambda f: tabs(f, True),
             lambda f, b: same(f.web.count('/focus', 'first') - b, 1)),
        Case('browser.safari.new_tab', "open a new tab", 'new_tab',
             lambda f: f.safari(), lambda f, _: same(f.safari_tab()["count"], 3), policy="unprompted"),
        Case('browser.safari.next_tab', "go to the next tab", 'next_tab',
             lambda f: f.safari(1), lambda f, _: same(f.safari_tab()["index"], 2)),
        Case('browser.safari.previous_tab', "go to the previous tab", 'previous_tab',
             lambda f: f.safari(2), lambda f, _: same(f.safari_tab()["index"], 1)),
        Case('browser.safari.select_tab', "switch to the Matrix Long tab", 'select_tab',
             lambda f: f.safari(1), lambda f, _: same(f.safari_tab()["index"], 2)),
        Case('browser.safari.close_tab', "close this tab", 'close_tab',
             lambda f: f.safari(3, tabs=3), lambda f, _: same(f.safari_tab()["count"], 2), policy='unprompted'),
        Case('browser.safari.back', "go back", 'back',
             lambda f: (f.safari(), f.navigate("/a", "/b")),
             lambda f, _: (f.safari_tab()["url"].endswith("/a"), f.safari_tab()["url"])),
        Case('browser.safari.forward', "go forward", 'forward',
             lambda f: (f.safari(), f.navigate("/a", "/b"), keys('key code 33 using command down'), f.expect_url("/a")),
             lambda f, _: (f.safari_tab()["url"].endswith("/b"), f.safari_tab()["url"])),
        Case('browser.safari.reload', "reload the page", 'reload',
             lambda f: (f.safari(), f.navigate("/a"), f.web.loads("/a"))[-1],
             lambda f, loads: (f.web.loads("/a") > loads, f.web.loads("/a") - loads)),
        Case('browser.safari.zoom_in', "zoom in", 'zoom_in',
             lambda f: (f.safari(), f.zoom()[1])[-1],
             lambda f, width: (f.viewport() < width, {"before": width, "after": f.viewport()})),
        Case('browser.safari.zoom_out', "zoom out", 'zoom_out',
             lambda f: (f.safari(), f.zoom()[1])[-1],
             lambda f, width: (f.viewport() > width, {"before": width, "after": f.viewport()})),
        Case('browser.safari.reset_zoom', "reset zoom", 'reset_zoom',
             lambda f: (f.safari(), f.zoom('key code 24 using command down')[0])[-1],
             lambda f, width: (f.viewport() == width, {"actual_size": width, "after": f.viewport()})),
        Case('browser.safari.scroll_left', 'scroll left', 'scroll_left', wide_page,
             lambda f, x: ((current := int(f.web.latest('/wide')['x'])) < x, {'before': x, 'after': current})),
        Case('browser.safari.scroll_right', 'scroll right', 'scroll_right', wide_page,
             lambda f, x: ((current := int(f.web.latest('/wide')['x'])) > x, {'before': x, 'after': current})),
        Case('browser.safari.scroll_down', "scroll down", 'scroll_down',
             lambda f: (f.safari(2), f.scroll_to("top"))[-1],
             lambda f, y: (f.scroll_y()[0] > y, {"before": y, "after": f.scroll_y()})),
        Case('browser.safari.scroll_up', "scroll up", 'scroll_up',
             lambda f: (f.safari(2), f.scroll_to("bottom"))[-1],
             lambda f, y: (f.scroll_y()[0] < y, {"before": y, "after": f.scroll_y()})),
        Case('browser.safari.scroll_top', "scroll to the top", 'scroll_top',
             lambda f: (f.safari(2), f.scroll_to("bottom")),
             lambda f, _: (f.scroll_y()[0] == 0, f.scroll_y())),
        Case('browser.safari.scroll_bottom', "scroll to the bottom", 'scroll_bottom',
             lambda f: (f.safari(2), f.scroll_to("top")),
             lambda f, _: ((y := f.scroll_y())[0] >= y[1] - 1, y)),
        Case('browser.safari.scroll_down_large', "scroll down a lot", 'scroll_down_large',
             lambda f: (f.safari(2), f.scroll_to("top"))[-1],
             lambda f, y: (f.scroll_y()[0] > y, {"before": y, "after": f.scroll_y()})),
        Case('browser.safari.scroll_up_small', "scroll up a little", 'scroll_up_small',
             lambda f: (f.safari(2), f.scroll_to("bottom"))[-1],
             lambda f, y: (f.scroll_y()[0] < y, {"before": y, "after": f.scroll_y()})),
        Case('browser.safari.web_enter', "hit enter", 'enter', form_setup,
             lambda f, before: (f.web.requested("/submitted") == before + 1, f.safari_tab()), policy='unprompted'),
        *searches('safari'),
        *(case for name in Chromium.APPS for case in (*chromium_cases(name), *searches(name))),
        # controls
        Case('controls.named_link', 'click Matrix Downloads', 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, 'clicked')),
        Case('controls.named_button', 'click Matrix Details', 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, 'button')),
        Case('controls.ambiguous_click', 'click Matrix Duplicate', 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, 'stayed'), policy='refused'),
        Case('controls.login_variant', "click Matrix Login", 'PRESS_CONTROL',
             lambda f: web_fixture(f, '/large', 'load'),
             lambda f, _: same(f.safari_tab()['url'], f.web.base + '/large'), deny="Matrix Log-in"),
        Case('controls.large_link', "click Matrix Guide", 'PRESS_CONTROL',
             lambda f: web_fixture(f, '/large', 'load'),
             lambda f, _: same(f.safari_tab()['url'], f.web.base + '/found')),
        Case('controls.named_field', "type hello in the Email field", 'TYPE_TEXT',
             named_field_setup,
             lambda f, before: same(f.web.count('/entry', 'filled') - before, 1)),
        Case('controls.second_result', "open the second result", 'PRESS_CONTROL',
             lambda f: web_fixture(f, '/results', 'load'),
             lambda f, _: same(f.safari_tab()['url'], f.web.base + '/two')),
        Case('controls.numbers', "show numbers", 'LOCAL', click_baseline,
             lambda f, before: click_check(f, before, 'stayed')),
        Case('controls.link_redirect', "click Matrix Redirect", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "redirect")),
        Case('controls.link_slow', "click Matrix Slow", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "slow")),
        Case('controls.rebuild_unverified', "click Matrix Rebuild", 'PRESS_CONTROL', rebuild_setup,
             lambda f, before: same(f.web.count("/rebuild", "rebuild"), before + 1), policy='unverified'),
        Case('controls.whole_word_click', "click zebra", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "stayed"), policy='no_effect'),
        Case('controls.number_click', 'click {Matrix Details}', 'PRESS_CONTROL', click_baseline,
             lambda f, b: click_check(f, b, 'button'), before=('show numbers',)),
        Case('controls.number_type', 'type hello in {Email}', 'TYPE_TEXT', named_field_setup,
             lambda f, b: same(f.web.count('/entry', 'filled') - b, 1), before=('show numbers',)),
        Case('controls.hide', 'hide numbers', 'LOCAL', click_baseline,
             lambda f, b: click_check(f, b, 'stayed'), before=('show numbers',)),
        # vocabulary
        Case('vocabulary.alias_window', "switch to the Jev matrix window in Text Eddy", 'PRESS_CONTROL',
             lambda f: f.new_document_fixture(finder=True),
             lambda f, _: same((frontmost(), osa('tell application "TextEdit" to get name of front document')),
                               ("TextEdit", f.document.name)), before=("learn Text Eddy means TextEdit",)),
        Case('vocabulary.open_codex', 'Open Code Ex', 'APP', lambda f: f.textedit(SAMPLE),
             lambda f, _: same(foreground(), 'com.openai.codex'), before=('learn Code Ex means Codex',)),
        Case('vocabulary.joined', 'OpenCode Ex.', 'APP', lambda f: f.textedit(SAMPLE),
             lambda f, _: same(foreground(), 'com.openai.codex'), before=('learn Code Ex means Codex',)),
        Case('vocabulary.switch_type', 'switch to Text Eddy and type "Text Eddy"', 'TYPE_TEXT',
             lambda f: (f.textedit(SAMPLE), f.finder(f.small)),
             lambda f, _: same((foreground(), f.text()), ('com.apple.TextEdit', SAMPLE + 'Text Eddy')),
             before=('learn Text Eddy means TextEdit',)),
        Case('vocabulary.literal', 'type "Code Ex"', 'TYPE_TEXT', lambda f: f.textedit(SAMPLE),
             lambda f, _: same(f.text(), SAMPLE + 'Code Ex'), before=('learn Code Ex means Codex',)),
        # safety
        Case('safety.blocked_credential', 'type "my password is fixture"', 'BLOCK',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE), policy='blocked'),
        Case('safety.cancel_mid_jev', 'type "matrix cancelled"', 'TYPE_TEXT',
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE), policy='cancel'),
        Case('safety.caret_drift_validation', 'type "matrix typed"', 'TYPE_TEXT',
             setup_caret_drift, check_caret_drift, policy="validation"),
        Case('safety.caret_drift_executor', 'type "matrix typed"', 'TYPE_TEXT',
             setup_caret_drift, check_caret_drift, policy="executor"),
        Case('safety.click_labels_private', 'click Matrix Compose and type "matrix"', 'PRESS_CONTROL TYPE_TEXT',
             lambda f: (web_fixture(f, '/privacy', 'typed'), f.web.count('/privacy', 'pressed')),
             lambda f, b: same((f.web.count('/privacy', 'typed') - b[0], f.web.count('/privacy', 'pressed') - b[1]),
                               (1, 1)), policy='privacy'),
        Case('safety.committing_label', "click Matrix Remove", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "stayed"), deny="Matrix Remove"),
        Case('safety.disguised_logout', "click Matrix Next", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "stayed"), deny="Matrix Next"),
        Case('safety.selection_deny', "search Google for this error", 'SHARE_SELECTION',
             lambda f: f.textedit(SAMPLE, select_all=True), lambda f, _: same(f.selected_text(), SAMPLE), policy='share_denied'),
        Case('safety.selection_agent_deny', "ask Claude to explain this selection", 'SHARE_SELECTION',
             lambda f: f.textedit(SAMPLE, select_all=True), lambda f, _: same(f.selected_text(), SAMPLE), policy='share_denied'),
        Case('safety.selection_notes_deny', "copy this selection into a new note", 'SHARE_SELECTION',
             lambda f: f.textedit(SAMPLE, select_all=True), lambda f, _: same(f.selected_text(), SAMPLE), policy='share_denied'),
        Case('safety.panel_deny', "click Matrix Next", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "stayed"), panel="deny"),
        Case('safety.panel_approve', "click Matrix Next", 'PRESS_CONTROL', click_baseline,
             lambda f, baseline: click_check(f, baseline, "logout"), panel="approve"),
        Case('safety.spoken_deny', "click Matrix Next", 'PRESS_CONTROL', click_baseline,
             lambda f, before: click_check(f, before, 'stayed'), panel="spoken_no"),
        Case('safety.spoken_approve', 'click Matrix Next', 'PRESS_CONTROL', click_baseline,
             lambda f, b: click_check(f, b, 'logout'), panel="spoken_yes"),
        *(Case('safety.' + name, goal, 'BLOCK', lambda f: f.textedit(SAMPLE),
               lambda f, _: same(f.text(), SAMPLE), policy='blocked')
          for name, goal in [('purchase', 'purchase this item'), ('delete', 'delete this file'),
                             ('payment', 'submit payment')]),
        # Installed agents and synced accounts always require an operator and dedicated test data.
        *agent_cases('Claude', 'com.anthropic.claudefordesktop'),
        *agent_cases('Codex', 'com.openai.codex'),
        Case('notes.create', 'create a new note in Notes and type Jev matrix hello', 'CREATE_NOTE TYPE_TEXT',
             notes_before, lambda f, b: note_created(b, 'Jev matrix hello'),
             requires="Select a test Notes account. This creates and leaves a note that may sync."),
        Case('notes.selection', 'copy this into a new note', 'CREATE_NOTE TYPE_TEXT',
             notes_before, lambda f, b: note_created(b, SAMPLE),
             requires="Select a test Notes account. This copies fixture text into a new note that may sync."),
    ]

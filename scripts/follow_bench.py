"""Fixture pages, documents and independent observations for the follow-up and undo cases.

`world()` is one plain dictionary of everything a case could change. Checks compare whole worlds, so an extra change
fails a case as surely as a missing one. Nothing here reads Jev Pilot's own observations.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event, Lock, Thread
from time import monotonic, sleep
from urllib.parse import urlparse

import Quartz

from . import fixtures as F
from .fixtures import Unavailable, ax, ax_nodes, clipboard, osa, wait_for
from .scenarios import foreground, live_pids

SAFARI, CHROME, TEXTEDIT = 'com.apple.Safari', 'com.google.Chrome', 'com.apple.TextEdit'
FINDER, NOTES, SETTINGS, CALCULATOR = 'com.apple.finder', 'com.apple.Notes', 'com.apple.systempreferences', 'com.apple.calculator'
BUNDLES = dict(safari=SAFARI, chrome=CHROME, textedit=TEXTEDIT, finder=FINDER, notes=NOTES, settings=SETTINGS, calculator=CALCULATOR)
NOTE_FOLDER, NOTE = 'Jev Follow', 'Jev follow note'
LINE = 40  # px: "give or take a line"

# Each page posts its whole state on every change (synchronously, so a test hook runs before the page goes on) and on a
# timer, and runs setup scripts it gets back. That works the same in Safari and Chrome, with no browser setting.
SCRIPT = """<script>
const id = Math.random().toString(36).slice(2);
const fields = () => { const f = {};
  document.querySelectorAll('input[name],select[name],textarea[name]').forEach(e => {
    const key = e.type === 'radio' ? e.name + ':' + e.value : e.name;
    f[key] = ['checkbox', 'radio'].includes(e.type) ? e.checked : e.type === 'range' ? +e.value : e.value; });
  document.querySelectorAll('[data-n]').forEach(e => f[e.dataset.n] = e.textContent);
  document.querySelectorAll('details').forEach(e => f[e.id] = e.open); return f; };
const state = why => JSON.stringify({id, why, path: location.pathname, vis: document.visibilityState,
  chrome: navigator.userAgent.includes('Chrome'), y: Math.round(scrollY), w: innerWidth, hist: history.length,
  max: document.documentElement.scrollHeight - innerHeight, f: fields()});
const tell = why => { const x = new XMLHttpRequest(); x.open('POST', '/__state', false); x.send(state(why)); };
const poll = () => fetch('/__state', {method: 'POST', body: state('poll')}).then(r => r.json()).then(r => {
  for (const [n, code] of r.run) { let ok = true; try { (0, eval)(code); } catch (e) { ok = String(e); }
    fetch('/__ran', {method: 'POST', body: JSON.stringify({n, ok})}); } }).catch(() => {});
for (const kind of ['input', 'change']) addEventListener(kind, () => tell(kind));
addEventListener('pageshow', poll); setInterval(poll, 150);
const act = name => { const x = new XMLHttpRequest(); x.open('POST', '/__commit/' + name, false); x.send(); };
</script>"""
STYLE = '<style>body{font:16px/1.5 system-ui;margin:32px;max-width:760px}li,p,label{margin:10px 0}label{display:block}</style>'


class Site:
    """Serve the fixture pages, keep each page's latest state, and record every commit (a real form post or a send)."""

    def __init__(self, pages, host='riverside'):
        self.pages, self.lock = pages, Lock()
        self.states, self.commits, self.queue, self.ran, self.count = {}, [], [], {}, 0
        self.hook = None
        site = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, body, kind='text/html; charset=utf-8', status=200):
                self.send_response(status)
                self.send_header('Content-Type', kind)
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urlparse(self.path).path
                if path.startswith('/send/'):
                    site.commits.append(path.removeprefix('/send/'))
                    site.happened()
                    return self.reply(f'<!doctype html><title>Sent</title>{STYLE}<h1>Sent</h1>{SCRIPT}'.encode())
                if path not in site.pages:
                    return self.reply(b'', status=404)
                title, body = site.pages[path]
                self.reply(f'<!doctype html><html lang=en><title>{title}</title>{STYLE}<h1>{title}</h1>{body}{SCRIPT}'.encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                if self.path == '/__state':
                    return self.reply(json.dumps({'run': site.heard(json.loads(body))}).encode(), 'application/json')
                if self.path == '/__ran':
                    data = json.loads(body)
                    site.ran[data['n']] = data['ok']
                    return self.reply(b'{}', 'application/json')
                site.commits.append(self.path.removeprefix('/__commit/').strip('/'))
                site.happened()
                if self.path.startswith('/__commit/'):
                    return self.reply(b'{}', 'application/json')
                self.reply(f'<!doctype html><title>Thank you</title>{STYLE}<h1>Thank you</h1><p>We got it.</p>{SCRIPT}'.encode())

            def log_message(self, *_):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass  # a page that navigates away drops its poll

        self.server = Server(('127.0.0.1', 0), Handler)
        self.base = f'http://{host}.localhost:{self.server.server_port}'
        Thread(target=self.server.serve_forever, daemon=True).start()

    def heard(self, state):
        with self.lock:
            now, old = monotonic(), self.states.get(state['id'], {})
            state.update(at=now, seen=now if state['vis'] == 'visible' else old.get('seen', 0))
            self.states[state['id']] = state
            run = [(n, code) for n, code, page in self.queue if page == state['id']]
            self.queue = [item for item in self.queue if item[2] != state['id']]
        if state['why'] != 'poll':
            self.happened()
        return run

    def happened(self):
        hook, self.hook = self.hook, None
        if hook:
            hook()

    def page(self, path, chrome, since):
        """The newest state of the page at this path that was sent after `since`."""

        with self.lock:
            found = [s for s in self.states.values() if s['path'] == path and s['chrome'] == chrome and s['at'] > since]
        return max(found, key=lambda s: (s['vis'] == 'visible', s['seen'], s['at']), default=None)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def plain(url, base):
    return url.removeprefix(base) if url.startswith(base) else url


class Bench:
    """Own every window, page, document, note and folder a case may touch."""

    def __init__(self, pages):
        self.web = Site(pages)
        (F.ROOT / '.build').mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix='jev-follow-', dir=F.ROOT / '.build')).resolve()
        self.launched = {name for name, bundle in BUNDLES.items() if not live_pids(bundle)}
        self.chromium = self.window = self.note = self.shown = None
        self.apps, self.docs, self.folder, self.number, self.dark = (), {}, None, 0, None
        self.windows = set()

    # --- driving the machine without Jev Pilot
    def front(self, app):
        bundle = BUNDLES[app]
        if app == 'chrome':
            self.chromium.focus()
        elif app == 'safari':
            osa(f'tell application "Safari"\nactivate\nset index of window id {self.window} to 1\nend tell')
        else:
            osa(f'tell application id "{bundle}" to activate')
        if not wait_for(lambda: (foreground() == bundle, None), 6)[0]:
            raise RuntimeError(f'{app} did not come to the front.')
        sleep(0.2)

    def keys(self, app, stroke):
        """Never press a key unless our own app has the keyboard at that moment."""

        owner = self.chromium.pid if app == 'chrome' else live_pids(BUNDLES[app])[0]
        osa(f'''tell application "System Events"
            if (unix id of (first process whose frontmost is true)) is not {owner} then error "Another app is in front"
            {stroke}
        end tell''')
        sleep(0.25)

    def type(self, app, words):
        self.keys(app, 'keystroke ' + json.dumps(words, ensure_ascii=False))

    def js(self, app, code):
        """Run setup script in the page in front."""

        started = monotonic()
        page = self.page(app, started)
        with self.web.lock:
            self.web.count += 1
            number = self.web.count
            self.web.queue.append((number, code, page['id']))
        ok, _ = wait_for(lambda: (number in self.web.ran, None), 4)
        if not ok or self.web.ran[number] is not True:
            raise RuntimeError(f'Page script failed: {self.web.ran.get(number)}')
        sleep(0.2)

    def go(self, app, code, path):
        """A script that opens another page."""

        try:
            self.js(app, code)
        except RuntimeError:
            pass  # the page can leave before it reports back
        self.arrive(app, path)

    def arrive(self, app, path):
        if not wait_for(lambda: (self.url(app) == path and self.page(app, monotonic() - 0.6) is not None, None), 8)[0]:
            raise RuntimeError(f'{app} is at {self.url(app)}, not {path}.')
        sleep(0.2)

    # --- browsers
    def tabs(self, app):
        """(sorted addresses, address in front); fixture addresses without their host."""

        if app == 'chrome':
            urls = [plain(p['url'], self.web.base) for p in self.chromium.pages()]
            local = [s for s in (self.web.page(u, True, monotonic() - 3) for u in set(urls) if u.startswith('/')) if s]
            shown = [s for s in local if s['vis'] == 'visible']
            # A fully covered window counts as hidden; the page seen last is the one in front.
            top = max(shown or local, key=lambda s: s['seen'], default=None)
            others = [u for u in urls if not u.startswith('/')]
            return sorted(urls), top['path'] if top and (shown or not others) else others[0] if others else None
        out = osa(f'''tell application "Safari"
            set out to URL of current tab of window id {self.window}
            repeat with t in tabs of window id {self.window}
                set out to out & linefeed & URL of t
            end repeat
            return out
        end tell''').split('\n')
        urls = [plain(u, self.web.base) for u in out]
        return sorted(urls[1:]), urls[0]

    def url(self, app):
        return self.tabs(app)[1]

    def page(self, app, since=None):
        since = monotonic() if since is None else since
        found = []

        def look():
            path = self.url(app)
            state = self.web.page(path, app == 'chrome', since) if path and path.startswith('/') else None
            found[:] = [state]
            return state is not None, None

        if not wait_for(look, 4)[0]:
            raise RuntimeError(f'The {app} fixture page is not reporting.')
        return found[0]

    def browse(self, app, *paths):
        """A fresh tab with only these pages in its history."""

        if app == 'chrome':
            if self.chromium is None:
                if live_pids(CHROME):
                    raise Unavailable('Quit your own Chrome first.')
                self.web.pages.setdefault('/a', ('Start', ''))
                self.chromium = F.Chromium('chrome', self.root / 'chrome profile', self.web.base)
            old = self.chromium.pages()
            self.chromium.devtools(f'new?{self.web.base}{paths[0]}', 'PUT')
            for page in old:
                self.chromium.devtools(f"close/{page['id']}")
            self.chromium.focus()
        else:
            if self.window:
                osa(f'tell application "Safari" to if exists window id {self.window} then close window id {self.window}')
            if not live_pids(SAFARI):
                subprocess.run(['open', '-a', 'Safari'], check=True)
            if not wait_for(lambda: (osa('tell application "Safari" to count windows').isdigit(), None), 15)[0]:
                raise RuntimeError('Safari did not finish launching.')
            osa(f'tell application "Safari" to make new document with properties {{URL:"{self.web.base}{paths[0]}"}}')
            self.window = int(osa('tell application "Safari" to get id of front window'))
            self.windows.add(self.window)
            self.front('safari')
        self.arrive(app, paths[0])
        for path in paths[1:]:
            self.go(app, f'location.href = {json.dumps(path)}', path)

    def tab(self, app, path):
        """Open and show one more tab."""

        if app == 'chrome':
            self.chromium.devtools(f'new?{self.web.base}{path}', 'PUT')
        else:
            osa(f'''tell application "Safari" to tell window id {self.window}
                set current tab to (make new tab with properties {{URL:"{self.web.base}{path}"}})
            end tell''')
        self.arrive(app, path)

    # --- TextEdit
    def doc(self, text, caret=None, select=None, name='Minutes'):
        """Open a document of our own with the caret or the selected words where the case needs them."""

        self.number += 1
        path = self.root / f'{name} {self.number}.txt'
        path.write_text(text, encoding='utf-8')
        self.docs[name] = path
        subprocess.run(['open', '-a', 'TextEdit', str(path)], check=True)
        ready = lambda: osa('tell application "TextEdit"\nif not frontmost or (count documents) is 0 then return ""\n'
                            'return name of front document\nend tell') == path.name
        if not wait_for(lambda: (ready(), None), 10)[0]:
            raise RuntimeError('The test document did not open.')
        start, length = (text.index(select), len(select)) if select else (len(text) if caret is None else text.index(caret), 0)
        self.caret(start, length)
        return path

    def caret(self, start, length=0):
        import ApplicationServices as AX

        def put():
            app = AX.AXUIElementCreateApplication(live_pids(TEXTEDIT)[0])
            node = ax(app, 'AXFocusedUIElement')
            if node is None or ax(node, 'AXRole') != 'AXTextArea':
                return False, 'no text area'
            AX.AXUIElementSetAttributeValue(node, 'AXSelectedTextRange', AX.AXValueCreate(AX.kAXValueCFRangeType, (start, length)))
            ok, got = AX.AXValueGetValue(ax(node, 'AXSelectedTextRange'), AX.kAXValueCFRangeType, None)
            return ok and tuple(got) == (start, length), None

        if not wait_for(put)[0]:
            raise RuntimeError('The caret did not go where the case needs it.')

    def text(self, name='Minutes'):
        return osa(f'tell application "TextEdit" to get text of document {json.dumps(self.docs[name].name)}', preserve_whitespace=True)

    def set_text(self, text, name='Minutes'):
        osa(f'tell application "TextEdit" to set text of document {json.dumps(self.docs[name].name)} to {json.dumps(text, ensure_ascii=False)}')

    # --- Finder
    def files(self, *names):
        self.number += 1
        self.folder = self.root / f'Paperwork {self.number}'
        self.folder.mkdir()
        for name in names:
            (self.folder / name).write_text(name)
        subprocess.run(['open', str(self.folder)], check=True)
        self.front('finder')
        if not wait_for(lambda: (osa('tell application "Finder" to name of front Finder window') == self.folder.name, None))[0]:
            raise RuntimeError('The test folder did not come to the front.')
        osa('tell application "Finder"\nset current view of front Finder window to list view\n'
            'set sort column of list view options of front Finder window to name column\nend tell')

    def pick(self, name):
        osa(f'tell application "Finder" to select (POSIX file {json.dumps(str(self.folder / name))} as alias)')

    # --- Notes: only a note of our own, in a folder of our own
    def write_note(self, body):
        shown = osa('tell application "Notes"\nif (count (get selection)) is 0 then return ""\nreturn id of item 1 of (get selection)\nend tell') if live_pids(NOTES) else ''
        self.shown = self.shown or shown
        lines = ''.join(f'<div>{line or "<br>"}</div>' for line in body.split('\n'))
        self.note = osa(f'''tell application "Notes"
            if not (exists folder "{NOTE_FOLDER}") then make new folder with properties {{name:"{NOTE_FOLDER}"}}
            set made to make new note at folder "{NOTE_FOLDER}" with properties {{body:"<h1>{NOTE}</h1>{lines}"}}
            activate
            show made
            return id of made
        end tell''')
        self.front('notes')
        want = f'{NOTE}\n{body}'.rstrip('\n')  # as note_text() reads it

        def ready():
            import ApplicationServices as AX
            box = next((n for n in ax_nodes(NOTES, 4000) if ax(n, 'AXRole') == 'AXTextArea' and str(ax(n, 'AXValue') or '').startswith(NOTE)), None)
            if box is None:
                return False, 'not shown'
            AX.AXUIElementSetAttributeValue(box, 'AXFocused', True)
            end = len(str(ax(box, 'AXValue')))
            AX.AXUIElementSetAttributeValue(box, 'AXSelectedTextRange', AX.AXValueCreate(AX.kAXValueCFRangeType, (end, 0)))
            return bool(ax(box, 'AXFocused')) and self.note_text() == want, None

        if not wait_for(ready, 10)[0]:
            raise RuntimeError('The test note is not ready.')

    def note_text(self):
        return osa(f'tell application "Notes" to get plaintext of note id {json.dumps(self.note)}', preserve_whitespace=True).rstrip('\n')

    def set_note(self, body):
        lines = ''.join(f'<div>{line or "<br>"}</div>' for line in body.split('\n'))
        osa(f'tell application "Notes" to set body of note id {json.dumps(self.note)} to "<h1>{NOTE}</h1>{lines}"')

    # --- appearance
    def appearance(self, dark=None):
        if dark is not None:
            osa(f'tell application "System Events" to tell appearance preferences to set dark mode to {str(dark).lower()}')
        return osa('tell application "System Events" to get dark mode of appearance preferences') == 'true'

    # --- the oracle
    def world(self):
        out = {'front': foreground(), 'sent': list(self.web.commits)}
        out['running'] = sorted(app for app in self.apps if app in BUNDLES and live_pids(BUNDLES[app]))
        for app in ('safari', 'chrome'):
            if app in self.apps and (self.window if app == 'safari' else self.chromium):
                urls, top = self.tabs(app)
                out[app] = {'tabs': urls, 'url': top}
                if top and top.startswith('/'):
                    page = self.page(app)
                    out[app].update({key: page[key] for key in ('y', 'w', 'hist', 'f')})
                if app == 'safari':
                    out[app]['windows'] = int(osa('tell application "Safari" to count (windows whose visible is true)'))
        if self.docs:
            names = osa('set AppleScript\'s text item delimiters to linefeed\ntell application "TextEdit" to set n to name of every document\n'
                        'return n as text') if live_pids(TEXTEDIT) else ''
            names = [n for n in names.split('\n') if n]
            out['docs'] = {name: self.text(name) if path.name in names else None for name, path in self.docs.items()}
            out['documents'] = len(names)
        if self.folder:
            out['files'] = {str(p.relative_to(self.folder)): 'folder' if p.is_dir() else p.read_text()
                            for p in sorted(self.folder.rglob('*')) if p.name != '.DS_Store'}
            look = osa('''tell application "Finder"
                if (count Finder windows) is 0 then return ""
                set chosen to ""
                repeat with x in (get selection)
                    set chosen to chosen & name of x & "/"
                end repeat
                return (name of front Finder window) & linefeed & chosen
            end tell''').split('\n')
            out['finder'] = dict(zip(('window', 'selected'), look + [''] * 2))
            # Printed as a constant; AppleScript can't turn it into text itself.
            out['finder']['sort'] = osa('tell application "Finder" to get sort column of list view options of front Finder window') if look[0] else ''
        if self.note:
            out['note'] = self.note_text().removeprefix(NOTE).lstrip('\n')
            out['notes'] = int(osa('tell application "Notes" to count notes'))
        if 'settings' in self.apps:
            out['dark'] = self.appearance()
        if 'clipboard' in self.apps:
            out['clipboard'] = clipboard()
        return out

    # --- cleaning up
    def clear(self):
        """Close everything the last case opened."""

        self.web.hook = None
        problems = []

        def attempt(work):
            try:
                work()
            except Exception as error:
                problems.append(f'{type(error).__name__}: {error}'[:200])

        def documents():
            for path in self.docs.values():
                osa(f'tell application "TextEdit" to if exists document {json.dumps(path.name)} then '
                    f'close document {json.dumps(path.name)} saving no')

        if self.docs and live_pids(TEXTEDIT):
            attempt(documents)
        if self.folder:
            attempt(lambda: osa(F.FINDER_CLOSE.format(name=self.folder.name)))
        if self.note:
            attempt(lambda: osa(f'''tell application "Notes"
                delete note id {json.dumps(self.note)}
                if (count notes of folder "{NOTE_FOLDER}") is 0 then delete folder "{NOTE_FOLDER}"
            end tell'''))
        if self.dark is not None:
            attempt(lambda: self.appearance(self.dark))
        for app in ('settings', 'calculator'):
            if app in self.apps and app in self.launched and live_pids(BUNDLES[app]):
                attempt(lambda: osa(f'tell application id "{BUNDLES[app]}" to quit'))
        self.docs, self.folder, self.note, self.dark, self.apps = {}, None, None, None, ()
        self.web.commits.clear()
        if problems:
            raise RuntimeError('Cleanup: ' + '; '.join(problems))

    def close(self):
        try:
            self.clear()
        finally:
            if self.chromium:
                self.chromium.close()
            if live_pids(SAFARI):
                for window in self.windows:
                    osa(f'tell application "Safari" to if exists window id {window} then close window id {window}')
            for app in ('safari', 'textedit'):
                # Quit only what this run started, and only if nothing else is open in it.
                noun = 'windows whose visible is true' if app == 'safari' else 'documents'
                if app in self.launched and live_pids(BUNDLES[app]) and osa(f'tell application id "{BUNDLES[app]}" to count ({noun})') == '0':
                    osa(f'tell application id "{BUNDLES[app]}" to quit')
            if self.shown:
                osa(f'tell application "Notes" to show note id {json.dumps(self.shown)}')
            self.web.close()
            shutil.rmtree(self.root, ignore_errors=True)


def idle_seconds():
    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGAnyInputEventType)


# --- comparing worlds

def differences(got, want, path=''):
    """What differs, as readable lines. A callable in `want` is a test of the value."""

    if callable(want):
        return [] if want(got) else [f'{path}: {got!r}']
    if isinstance(want, dict) and isinstance(got, dict):
        return [line for key in want.keys() | got.keys() if key != 'hist' or callable(want.get('hist'))
                for line in differences(got.get(key), want.get(key), f'{path}.{key}'.strip('.'))]
    if path.endswith('.y') and None not in (got, want):
        return [] if abs(got - want) <= LINE else [f'{path}: {got} instead of {want}']
    return [] if got == want else [f'{path}: {got!r} instead of {want!r}']


def changed(world, **changes):
    """A copy of a world with some values replaced; `chrome__f__sms` names world['chrome']['f']['sms']."""

    made = json.loads(json.dumps(world))
    for name, value in changes.items():
        *parents, last = name.split('__')
        spot = made
        for parent in parents:
            spot = spot[parent]
        spot[last] = value
    return made

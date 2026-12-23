"""Disposable Mac fixtures and independent observations for the transcript matrix."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event, Lock, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Callable
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import ApplicationServices as AX
import Quartz
from AppKit import NSRunningApplication, NSScreen, NSWindow, NSPasteboard, NSPasteboardItem

from app.cli import _confirm_action
from app.voice_status import VoiceStatus


class Unavailable(RuntimeError):
    """Missing real-world prerequisites must never count as a pass."""


@contextmanager
def preserve_clipboard():
    """Keep rich clipboard data in memory and abort if a representation cannot be saved."""

    board = NSPasteboard.generalPasteboard()
    version = board.changeCount()
    saved = []
    for item in board.pasteboardItems() or ():
        clone = NSPasteboardItem.alloc().init()
        for kind in item.types():
            data = item.dataForType_(kind)
            if data is None or not clone.setData_forType_(data, kind):
                raise Unavailable("Could not save a clipboard format.")
        saved.append(clone)
    if board.changeCount() != version:
        raise Unavailable("Clipboard changed before setup.")
    try:
        yield
    finally:
        if board.changeCount() != version:
            board.clearContents()
            if saved and not board.writeObjects_(saved):
                raise RuntimeError("Could not restore clipboard.")


SAMPLE = "Jev matrix sample text"
ROOT = Path(__file__).resolve().parents[1]
# The page reports its own load, scroll and viewport facts, so web checks never rely on Jev Pilot's observations.
PAGE = """<!doctype html><title>Jev matrix {path}</title>
<body style="margin:0;height:{height}px;background:linear-gradient(#fff,#ccd)"><h1>{path}</h1>
<a href="/clicked">Matrix Downloads</a>
<a href="/redirect">Matrix Redirect</a><a href="/logout">Matrix Next</a><a href="/slow">Matrix Slow</a>
<a href="/private">Private Inbox Statement</a>
<button onclick="send('remove')">Matrix Remove</button>
<button aria-expanded="false" onclick="this.setAttribute('aria-expanded','true');send('zebra')">Zebrafish</button>
{extra}
<a href="/duplicate-a">Matrix Duplicate</a><a href="/duplicate-b">Matrix Duplicate</a>
<button aria-expanded="false" onclick="this.setAttribute('aria-expanded','true');send('button')">Matrix Details</button><script>
const id = Math.random().toString(36).slice(2);
const send = kind => fetch(`/beacon?kind=${{kind}}&page={path}&load=${{id}}&y=${{Math.round(scrollY)}}&x=${{Math.round(scrollX)}}`
  + `&max=${{document.documentElement.scrollHeight - innerHeight}}&w=${{innerWidth}}&dpr=${{devicePixelRatio}}`);
let timer; addEventListener('scroll', () => {{ clearTimeout(timer); timer = setTimeout(() => send('scroll'), 120); }});
addEventListener('resize', () => send('resize')); send('load');
</script></body>"""

# An autofocused form proves generic Enter; a button that swaps an unfocused field is an AX rebuild with no real effect.
EXTRA = {
    "/nested": """<button aria-expanded="false" onclick="this.setAttribute('aria-expanded','true');send('nested')">
<span><strong>Project</strong> settings</span></button>""",
    "/icon": """<button aria-label="Toggle preview" aria-expanded="false"
onclick="this.setAttribute('aria-expanded','true');send('icon')"><svg aria-hidden="true" width="20" height="20">
<circle cx="10" cy="10" r="6"/></svg></button>""",
    # Chromium skips Back over entries that redirected without user activation, so a key press triggers it.
    "/history": """<script>addEventListener('keydown', () => { if (!sessionStorage.visited) { sessionStorage.visited=1;
location.assign('/destination'); } });</script>""",
    # WebKit ignores a zero-height box's overflow, so the spacer needs a height.
    "/wide": '<div style="width:8000px;height:1px"></div><script>scrollTo(2000,0)</script>',
    "/large": '<span>item</span> ' * 290 + '<a href="/found">Matrix Guide</a><a href="/login">Matrix Log-in</a>',
    "/results": '<h2><a href="/one">First</a></h2><h2><a href="/two">Second</a></h2>',
    "/privacy": """<button onclick="this.setAttribute('aria-expanded','true');send('pressed');document.getElementById('draft').focus()"
aria-expanded="false">Matrix Compose</button><input id="draft" aria-label="Draft"
oninput="if(this.value === 'matrix') send('typed')">""",
    # Generic-loop controls with no hand-written command: each reports its own change.
    "/generic": """<a href="/pricing">Pricing</a><label><input type="checkbox"
onchange="send(this.checked ? 'remember' : 'forget')"> Remember me</label><label>Country <select
onchange="send('country-' + this.value)"><option>United States</option><option>Canada</option><option>Mexico</option>
</select></label><input type="search" aria-label="Search" value="old query" oninput="if (!this.value) send('cleared')">""",
    "/entry": """<input aria-label="Email" oninput="if(this.value === 'hello') send('filled')">""",
    "/focus": """<input aria-label="First" autofocus onfocus="setTimeout(() => send('first'), 50)">
<input aria-label="Second" onfocus="send('second')">""",
    "/form": """<form action="/submitted"><input name="q" value="matrix" aria-label="Matrix field" autofocus
onfocus="setTimeout(() => send('focus'), 50)"></form>""",
    "/rebuild": """<input id="field" aria-label="Matrix field" value="same"><button onclick="let old = document.getElementById('field');
old.replaceWith(old.cloneNode(true)); send('rebuild')">Matrix Rebuild</button>""",
}

# Complete pages an opt-in case set adds for itself, served exactly as written.
SITE: dict[str, str] = {}

# Finder rejects `close every … whose`, so close the uniquely named fixture window(s) one at a time, bounded.
FINDER_CLOSE = """tell application "Finder"
    repeat 5 times
        if exists Finder window "{name}" then close Finder window "{name}"
    end repeat
end tell"""

def osa(script: str, *, preserve_whitespace=False) -> str:
    """Run AppleScript for fixture setup and oracle reads; never for the command under test."""

    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(f"AppleScript failed: {result.stderr.strip()}")
    return result.stdout.removesuffix('\n') if preserve_whitespace else result.stdout.strip()


def keys(stroke: str) -> None:
    """Send a setup keystroke to the frontmost fixture app, e.g. 'keystroke "a" using command down'."""

    osa(f'tell application "System Events" to {stroke}')
    sleep(0.3)


def frontmost() -> str:
    return osa('tell application "System Events" to name of first process whose frontmost is true')


def clipboard(text: str | None = None) -> str:
    if text is not None:
        subprocess.run(["pbcopy"], input=text, text=True, check=True)
    return subprocess.run(["pbpaste"], capture_output=True, text=True, check=True).stdout


def wait_for(check: Callable[[], tuple[bool, object]], seconds: float = 4) -> tuple[bool, object]:
    """Poll an oracle until it passes or times out; effects and page beacons arrive asynchronously."""

    deadline = monotonic() + seconds
    while True:
        try:
            ok, detail = check()
        except Exception as error:
            if monotonic() >= deadline:
                raise
            ok, detail = False, type(error).__name__
        if ok or monotonic() >= deadline:
            return ok, detail
        sleep(0.2)


class Beacons:
    """Serve fixture pages and keep every event they report."""

    def __init__(self):
        self.events, self.hits, self.lock = [], [], Lock()
        beacons = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                with beacons.lock:
                    beacons.hits.append(url.path)
                if url.path == "/slow":
                    sleep(4)  # longer than the old 3 s link limit, inside the new 6 s one
                if url.path == "/beacon":
                    with beacons.lock:
                        beacons.events.append({key: values[0] for key, values in parse_qs(url.query).items()})
                    body = b""
                elif url.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/landed")
                    self.end_headers()
                    return
                elif url.path in SITE:
                    body = SITE[url.path].encode()
                else:
                    body = PAGE.format(path=url.path, height=6000 if url.path == "/long" else 1200,
                                       extra=EXTRA.get(url.path, "")).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Jev Pilot only observes dotted web hostnames, never IP literals; .localhost is loopback (RFC 6761).
        self.base = f"http://jev-matrix.localhost:{self.server.server_port}"
        Thread(target=self.server.serve_forever, daemon=True).start()

    def latest(self, page: str, kind: str | None = None) -> dict | None:
        with self.lock:
            return next((event for event in reversed(self.events)
                         if event["page"] == page and (kind is None or event["kind"] == kind)), None)

    def requested(self, page: str) -> int:
        """Server-side count: proves a page was (or was never) fetched even if its script didn't run."""

        with self.lock:
            return self.hits.count(page)

    def count(self, page: str, kind: str) -> int:
        with self.lock:
            return sum(event["page"] == page and event["kind"] == kind for event in self.events)

    def loads(self, page: str) -> int:
        with self.lock:
            return sum(event["page"] == page and event["kind"] == "load" for event in self.events)


def ax_nodes(bundle: str, limit: int = 4000):
    """Walk the app's focused window independently of app/text_input.py and app/interactions.py."""

    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle)
    if not apps:
        return
    app = AX.AXUIElementCreateApplication(apps[0].processIdentifier())
    error, window = AX.AXUIElementCopyAttributeValue(app, "AXFocusedWindow", None)
    queue = [window] if not error and window is not None else []
    while queue and limit:
        node, limit = queue.pop(0), limit - 1
        yield node
        error, children = AX.AXUIElementCopyAttributeValue(node, "AXChildren", None)
        queue.extend(children or [])


def ax(node, attribute):
    error, value = AX.AXUIElementCopyAttributeValue(node, attribute, None)
    return None if error else value


def ax_area(node) -> float:
    ok, size = AX.AXValueGetValue(ax(node, "AXSize"), AX.kAXValueCGSizeType, None)
    return size.width * size.height if ok else 0


class Chromium:
    """A Chrome or Helium process on its own profile; DevTools supplies an oracle independent of Accessibility."""

    APPS = {"chrome": "Google Chrome", "helium": "Helium"}

    def __init__(self, name: str, profile: Path, base: str):
        self.profile, self.base = profile, base
        subprocess.run(["open", "-na", self.APPS[name], "--args", f"--user-data-dir={profile}", "--remote-debugging-port=0",
                        "--no-first-run", "--no-default-browser-check", "--disable-search-engine-choice-screen",
                        "--use-mock-keychain", f"{base}/a"], check=True)
        port = profile / "DevToolsActivePort"
        if not wait_for(lambda: (port.exists() and bool(self.pages()), None), 30)[0]:
            raise RuntimeError(f"{self.APPS[name]} did not start on its temporary profile; no command was sent.")
        found = subprocess.run(["pgrep", "-f", f"MacOS/{self.APPS[name]} --user-data-dir={profile}"], capture_output=True, text=True)
        self.pid = int(found.stdout.split()[0])

    def devtools(self, path: str, method: str = "GET"):
        port = (self.profile / "DevToolsActivePort").read_text().split()[0]
        with urlopen(Request(f"http://127.0.0.1:{port}/json/{path}", method=method), timeout=5) as response:
            return response.read().decode()

    def pages(self) -> list[dict]:
        return [page for page in json.loads(self.devtools("list")) if page["type"] == "page" and not page.get("parentId")]

    def title(self) -> str:
        return osa(f'tell application "System Events" to get name of front window of (first process whose unix id is {self.pid})')

    def focus(self) -> None:
        osa(f'tell application "System Events" to set frontmost of (first process whose unix id is {self.pid}) to true')
        if not wait_for(lambda: (int(front_pid()) == self.pid, None))[0]:
            raise RuntimeError("The disposable browser did not come to the front; no command was sent.")

    def reset(self, tab: int, tabs: int) -> None:
        """Rebuild tabs /a, /b, /c in order, then select one by its DevTools identity."""

        old = self.pages()
        expected = [self.base + '/' + letter for letter in 'abc'[:tabs]]
        if sorted(page["url"] for page in old) == expected and len(old) == tabs:
            # Preserve order only when the identities match our last reset.
            if getattr(self, 'tab_ids', None) == {p["url"]: p["id"] for p in old}:
                self.devtools(f"activate/{self.tab_ids[expected[tab - 1]]}")
                self.focus()
                if wait_for(lambda: (f"/{'abc'[tab - 1]}" in self.title(), None))[0]:
                    return
        made = [json.loads(self.devtools(f"new?{self.base}/{letter}", "PUT"))["id"] for letter in "abc"[:tabs]]
        for page in old:
            self.devtools(f"close/{page['id']}")
        ready = lambda: (sorted(urlparse(page["url"]).path for page in self.pages()) == [f"/{letter}" for letter in "abc"[:tabs]], None)
        if not wait_for(ready, 8)[0]:
            raise RuntimeError("The disposable browser tabs did not reset; no command was sent.")
        self.tab_ids = dict(zip(expected, made))
        self.devtools(f"activate/{made[tab - 1]}")
        self.focus()
        if not wait_for(lambda: (f"/{'abc'[tab - 1]}" in self.title(), None))[0]:
            raise RuntimeError("The disposable browser did not select its tab; no command was sent.")

    def close(self) -> None:
        subprocess.run(["kill", str(self.pid)], capture_output=True)
        wait_for(lambda: (subprocess.run(["kill", "-0", str(self.pid)], capture_output=True).returncode != 0, None), 8)


def front_pid() -> int:
    return int(osa('tell application "System Events" to unix id of first process whose frontmost is true'))


class Fixtures:
    """Own every document/window/folder the commands may touch, and remove them afterwards."""

    def __init__(self):
        (ROOT / ".build").mkdir(exist_ok=True)
        self.used = set()
        self.directory = Path(tempfile.mkdtemp(prefix="jev-matrix-", dir=ROOT / ".build")).resolve()
        self.document = self.directory / f"Jev matrix {self.directory.name}.txt"
        self.document.write_text("", encoding="utf-8")
        self.folder = self.directory / f"{self.directory.name} finder"
        self.folder.mkdir()
        (self.folder / "jevneedle.txt").touch()
        # Empty files: one runnable name that must never open, and two neighbours that must not be offered.
        self.small = self.directory / f"{self.directory.name} small"
        self.small.mkdir()
        for name in ("jevunsafe.tool", "jevother.txt", "jevthird.txt"):
            (self.small / name).touch()
        self.web = Beacons()
        self.safari_ready = False
        self.safari_id = None
        self.chromium: dict[str, Chromium] = {}

    def browser(self, name: str, tab: int = 1, *, tabs: int = 3) -> "Chromium":
        """Start (once) and reset a Chromium browser on a disposable profile."""

        if name not in self.chromium:
            self.chromium[name] = Chromium(name, self.directory / f"{name} profile", self.web.base)
        self.chromium[name].reset(tab, tabs)
        return self.chromium[name]

    # TextEdit
    def textedit(self, text: str, *, caret_end=True, select_all=False) -> None:
        self.used.add("textedit")
        subprocess.run(["open", "-a", "TextEdit", str(self.document)], check=True)
        osa('tell application "TextEdit" to activate')
        focused = ('tell application "TextEdit"\n'
                   'if not frontmost or (count of documents) is 0 then return false\n'
                   f'return name of front document is {json.dumps(self.document.name)}\nend tell')
        if not wait_for(lambda: (osa(focused) == "true", None))[0]:
            raise RuntimeError("The disposable TextEdit document did not gain focus.")
        osa(f'tell application "TextEdit" to set text of document "{self.document.name}" to {json.dumps(text, ensure_ascii=False)}')
        if select_all:
            keys('keystroke "a" using command down')
        elif caret_end:
            keys("key code 125 using command down")
        length = len(text.encode("utf-16-le")) // 2
        expected = (0, length) if select_all else (length, 0) if caret_end else None
        if expected is not None:
            ready, observed = wait_for(lambda: ((value := self.selection()) == expected, value))
            if not ready:
                raise RuntimeError(f"The TextEdit fixture selection was {observed}, expected {expected}; {self.selection_diagnostics}")

    def text(self) -> str | None:
        return osa(f'tell application "TextEdit" to get text of document "{self.document.name}"', preserve_whitespace=True)

    def selected_text(self) -> str | None:
        return next((ax(node, "AXSelectedText") for node in ax_nodes("com.apple.TextEdit")
                     if ax(node, "AXRole") == "AXTextArea"), None)

    def selection(self):
        """Read the fixture's native selection range independently of Jev Pilot."""

        # Resolve the live PID independently: AppKit's cached running-app list can be empty after dispatch.
        pid = int(osa('tell application "System Events" to get unix id of process "TextEdit"'))
        self.selection_diagnostics = {'pid': pid}
        application = AX.AXUIElementCreateApplication(pid)
        AX.AXUIElementSetMessagingTimeout(application, 0.5)
        role_error, _ = AX.AXUIElementCopyAttributeValue(application, "AXRole", None)
        error, node = AX.AXUIElementCopyAttributeValue(application, "AXFocusedUIElement", None)
        self.selection_diagnostics.update(application_error=role_error, focus_error=error,
                                          focused_role=ax(node, "AXRole") if node is not None else None)
        if error or node is None or self.selection_diagnostics["focused_role"] != "AXTextArea":
            return None
        error, value = AX.AXUIElementCopyAttributeValue(node, "AXSelectedTextRange", None)
        self.selection_diagnostics["range_error"] = error
        if error == 0 and value is not None:
            valid, bounds = AX.AXValueGetValue(value, AX.kAXValueCFRangeType, None)
            if valid:
                return (int(bounds[0]), int(bounds[1]))
        return None

    def move_fixture_caret(self):
        """Introduce drift only while the expected disposable document has focus."""

        name = json.dumps(self.document.name)
        osa(f'tell application "TextEdit"\n'
            f'if not frontmost or name of front document is not {name} then error "Fixture lost focus"\n'
            'end tell\n'
            'tell application "System Events"\n'
            'tell process "TextEdit"\n'
            'if not frontmost then error "Fixture lost focus"\n'
            'key code 123\nend tell\nend tell')
        moved, selection = wait_for(lambda: ((value := self.selection()) == (len(SAMPLE) - 1, 0), value))
        if not moved:
            raise RuntimeError(f"The fixture caret did not move: {selection}")

    def window_flag(self, attribute: str, value: bool | None = None):
        """Read or restore the fixture window's minimized/full-screen state through System Events."""

        target = (f'attribute "{attribute}" of (first window of process "TextEdit" whose name contains '
                  f'"{self.document.stem}")')
        if value is not None:
            osa(f'tell application "System Events" to set value of {target} to {str(value).lower()}')
        return osa(f'tell application "System Events" to get value of {target}') == "true"

    def restore_window(self) -> None:
        def restored():
            # The window briefly leaves the accessibility tree during the full-screen animation; wait_for retries.
            for attribute in ("AXFullScreen", "AXMinimized"):
                if self.window_flag(attribute):
                    self.window_flag(attribute, False)
                    return False, attribute
            return True, None

        sleep(1)
        if not wait_for(restored, 15)[0]:
            raise RuntimeError("The TextEdit fixture window did not return to normal.")
        sleep(1)

    def window_fixture(self) -> None:
        self.textedit(SAMPLE)
        if self.window_flag("AXMinimized") or self.window_flag("AXFullScreen"):
            raise RuntimeError("The TextEdit fixture window was already minimized or full screen.")

    # Safari: tab 1 is /a, tab 2 is /long, in a window only the harness opened.
    def safari(self, tab: int = 1, *, tabs: int = 2) -> None:
        a, long = f"{self.web.base}/a", f"{self.web.base}/long"
        if not self.safari_ready:
            # A cold Safari rejects Apple Events until it has finished launching.
            subprocess.run(["open", "-a", "Safari"], check=True)
            if not wait_for(lambda: (osa('tell application "Safari" to count windows').isdigit(), None), 15)[0]:
                raise RuntimeError("Safari did not finish launching; no command was sent.")
            osa(f'tell application "Safari" to make new document with properties {{URL:"{a}"}}')
            osa(f'tell application "Safari" to tell front window to make new tab with properties {{URL:"{long}"}}')
            self.safari_id = int(osa('tell application "Safari" to get id of front window'))
            self.safari_ready = True
        script = f"""tell application "Safari"
            activate
            set fixture to window id {self.safari_id}
            set index of fixture to 1
            repeat while (count of tabs of fixture) > 2
                close last tab of fixture
            end repeat
            repeat while (count of tabs of fixture) < {tabs}
                tell fixture to make new tab with properties {{URL:"{self.web.base}/c"}}
            end repeat
            -- Earlier cases navigate these tabs, so restore the pages each case's oracle reads.
            if URL of tab 1 of fixture is not "{a}" then set URL of tab 1 of fixture to "{a}"
            if URL of tab 2 of fixture is not "{long}" then set URL of tab 2 of fixture to "{long}"
            set current tab of fixture to tab {tab} of fixture
        end tell"""
        osa(script)
        urls = lambda: osa('tell application "Safari" to tell front window to return {URL of tab 1, URL of tab 2}')
        if not wait_for(lambda: (urls() == f"{a}, {long}" and self.web.latest("/long") and self.web.latest("/a"), None))[0]:
            raise RuntimeError("The Safari fixture tabs did not return to /a and /long; no command was sent.")
        if not wait_for(lambda: (self.safari_tab()['index'] == tab, None))[0]:
            raise RuntimeError("Safari did not activate the requested tab.")

    def safari_tab(self) -> dict:
        index, count, url = osa('tell application "Safari" to tell front window to return '
                                '{index of current tab, count of tabs, URL of current tab}').split(", ", 2)
        return {"index": int(index), "count": int(count), "url": url}

    def navigate(self, *paths: str) -> None:
        for path in paths:
            initial = self.web.loads(path)
            osa(f'tell application "Safari" to set URL of current tab of front window to "{self.web.base}{path}"')
            if not wait_for(lambda: (self.safari_tab()["url"] == self.web.base + path and self.web.loads(path) > initial, None))[0]:
                raise RuntimeError("Safari setup did not reach the requested page.")

    def viewport(self, page="/a") -> int:
        event = self.web.latest(page)
        return int(event["w"])

    def scroll_y(self) -> tuple[int, int]:
        event = self.web.latest("/long")
        return int(event["y"]), int(event["max"])

    def settle(self, read: Callable[[], object], seconds: float = 0.6, timeout: float = 5):
        """Wait until an async page fact stops changing, so setup baselines are never read mid-transition."""

        last, since, deadline = read(), monotonic(), monotonic() + timeout
        while monotonic() < deadline:
            sleep(0.1)
            if (now := read()) != last:
                last, since = now, monotonic()
            elif monotonic() - since >= seconds:
                return now
        raise RuntimeError("The fixture page kept changing; no command was sent.")

    def zoom(self, *strokes: str) -> tuple[int, int]:
        """Reset Safari zoom, apply setup strokes, and return (actual-size width, settled width)."""

        keys('key code 29 using command down')
        actual = self.settle(self.viewport)
        for stroke in strokes:
            keys(stroke)
        width = self.settle(self.viewport) if strokes else actual
        if strokes and width == actual:
            raise RuntimeError("The setup zoom did not take effect; no command was sent.")
        return actual, width

    def scroll_to(self, edge: str) -> int:
        """Move /long to its top or bottom with Home/End and return the settled offset."""

        keys("key code 115" if edge == "top" else "key code 119")
        y, most = self.settle(self.scroll_y)
        if y != 0 if edge == "top" else y < most - 1:
            raise RuntimeError(f"The setup could not reach the page {edge}; no command was sent.")
        return y

    def expect_url(self, path: str) -> None:
        if not wait_for(lambda: (self.safari_tab()["url"].endswith(path), None))[0]:
            raise RuntimeError(f"The setup did not reach {path}; no command was sent.")

    # Finder: a window showing only the uniquely named harness folder; the user's windows are never touched.
    def finder(self, folder: Path | None = None) -> None:
        self.used.add("finder")
        folder = folder or self.folder
        if folder == self.folder and not (folder / "jev matrix item 299.txt").exists():
            for index in range(300):
                (folder / f"jev matrix item {index:03}.txt").touch()
        # A fresh window starts at the top of the list with no search, whatever earlier cases left behind.
        self.close_finder()
        subprocess.run(["open", str(folder)], check=True)
        osa('tell application "Finder" to activate')
        front = lambda: osa('tell application "Finder" to name of front Finder window')
        # `open` returns before activation lands, so wait for Finder itself to be the frontmost app too.
        if not wait_for(lambda: (frontmost() == "Finder" and front() == folder.name, None))[0]:
            raise RuntimeError("The fixture Finder window did not come to the front; no command was sent.")
        osa(f'tell application "Finder" to set current view of Finder window "{folder.name}" to list view')
        if folder == self.small:
            return  # three rows never scroll
        # Finder restores each folder's scroll position, so put the file pane back at the top.
        if not wait_for(lambda: (self.finder_bar() is not None, None))[0]:
            raise RuntimeError("Finder did not expose the file list.")
        if (bar := self.finder_bar()) is not None:
            AX.AXUIElementSetAttributeValue(bar, "AXValue", 0.0)
        if not wait_for(lambda: (self.finder_scroll() == 0, None))[0]:
            raise RuntimeError("The fixture Finder list did not return to the top; no command was sent.")

    def close_finder(self) -> None:
        # A Finder search renames the window, so close both forms of the unique name.
        for name in (self.folder.name, f"Searching “{self.folder.name}”", self.small.name):
            osa(FINDER_CLOSE.format(name=name))

    def finder_query(self) -> str | None:
        return next((ax(node, "AXValue") for node in ax_nodes("com.apple.finder")
                     if ax(node, "AXSubrole") == "AXSearchField"), None)

    def finder_bar(self):
        # The file pane is the largest scroll area; the sidebar is the smaller one.
        areas = [node for node in ax_nodes("com.apple.finder") if ax(node, "AXRole") == "AXScrollArea"]
        return ax(max(areas, key=ax_area), "AXVerticalScrollBar") if areas else None

    def finder_scroll(self) -> float | None:
        bar = self.finder_bar()
        return None if bar is None else float(ax(bar, "AXValue"))

    def documents(self) -> set[str]:
        """Names of open TextEdit documents, so a new one can be told apart and only it is closed."""

        return set(filter(None, osa('set AppleScript\'s text item delimiters to linefeed\n'
                                    'tell application "TextEdit" to set found to name of every document\nreturn found as text').split("\n")))

    def new_documents(self, before: set[str]) -> dict[str, str]:
        return {name: osa(f'tell application "TextEdit" to get text of document {json.dumps(name, ensure_ascii=False)}',
                          preserve_whitespace=True) for name in self.documents() - before}

    def close_new_documents(self) -> None:
        new = self.new_documents(self.known_documents)
        if len(new) > 1 or any(value not in {"", "matrix typed"} for value in new.values()):
            raise RuntimeError("Unexpected TextEdit documents left open for review.")
        for name in new:
            osa(f'tell application "TextEdit" to close document {json.dumps(name, ensure_ascii=False)} saving no')

    def new_document_fixture(self, *, finder=False) -> set[str]:
        self.textedit(SAMPLE)
        self.known_documents = self.documents()
        if finder:
            self.finder()
        return self.known_documents

    def close(self) -> None:
        try:
            for browser in self.chromium.values():
                browser.close()
            if 'textedit' in self.used:
                osa(f'tell application "TextEdit" to close (every document whose name is "{self.document.name}") saving no')
            if self.safari_id:
                osa(f'tell application "Safari" to close window id {self.safari_id}')
            if 'finder' in self.used:
                self.close_finder()
        finally:
            self.web.server.shutdown()
            self.web.server.server_close()
            shutil.rmtree(self.directory)


def answer_panel(choice: str, action, desktop, evidence: dict) -> bool:
    """Approve or deny through the real panel with one real mouse click, then put the pointer back."""

    status, started, gave_up = VoiceStatus(), monotonic(), Event()
    evidence.update(app_before=frontmost(), clicked=False)
    pointer = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))

    def pump():
        status.pump()
        if not evidence["clicked"] and monotonic() - started > 0.7:
            if choice.startswith('spoken_'):
                # Exercise the decoded answer at the real panel, without recording or authorizing anything.
                evidence["spoken"] = status.spoken_answer(choice.split('_')[1], monotonic())
                return
            button = status.buttons[0 if choice == "deny" else 1]
            frame = status.panel.convertRectToScreen_(button.convertRect_toView_(button.bounds(), None))
            x, y = frame.origin.x + frame.size.width / 2, frame.origin.y + frame.size.height / 2
            # Never click unless our own panel is what the pointer would hit.
            if NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_((x, y), 0) != status.panel.windowNumber():
                raise RuntimeError("Another window covers the approval panel; no click was sent.")
            point = (x, NSScreen.screens()[0].frame().size.height - y)
            evidence["clicked"] = True
            for kind in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateMouseEvent(None, kind, point, Quartz.kCGMouseButtonLeft))
                sleep(0.05)
        if monotonic() - started > 8:
            gave_up.set()

    def answered():
        answer = status.approval()
        if answer is not None:
            evidence["answer"] = answer
        return answer

    try:
        status.update("approval", action.description)
        return _confirm_action(desktop, "", cancel_event=gave_up, status=SimpleNamespace(pump=pump, approval=answered))
    finally:
        Quartz.CGWarpMouseCursorPosition(pointer)
        status.close()
        evidence["app_after"] = frontmost()

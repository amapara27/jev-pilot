"""Run commands against disposable real-app fixtures and check each result independently.

Run from an Accessibility-trusted Terminal: python -m scripts.native_matrix [--voice | --live-voice] [--only copy,zoom] [--repeat 3]
Every case calls live Jev and real native effects, but only inside harness-owned fixtures:
a temporary TextEdit document, a Safari window serving local pages, and a temporary Finder folder.

Two phases, always in this order: sanity (everything that worked before v0.4), then new (the v0.4 changes).
Not covered here because no disposable fixture exists: Notes (syncs to the user's account), TextEdit's open panel,
and Terminal input (a regression would type into a real shell). Chrome and Helium run with temporary profiles, so the
user's own tabs are never in scope.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from typing import Callable
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import ApplicationServices as AX
import Quartz
from AppKit import NSRunningApplication, NSScreen, NSWindow, NSWorkspace

import app.decision as decision_module

from app.agent_control import AGENTS
from app.cli import _confirm_action, _run_voice, _save_report, parse_args
from app.config import load_api_key
from app.desktop import DesktopError, MacDesktop
from app.runtime import run_goal
from app.safety import requires_confirmation
from app.text_input import TextInputError
from app.voice_status import VoiceStatus
from app.web_navigation import BROWSER_BUNDLES
from app.app_catalog import APP_ALIASES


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
const send = kind => fetch(`/beacon?kind=${{kind}}&page={path}&load=${{id}}&y=${{Math.round(scrollY)}}`
  + `&max=${{document.documentElement.scrollHeight - innerHeight}}&w=${{innerWidth}}&dpr=${{devicePixelRatio}}`);
let timer; addEventListener('scroll', () => {{ clearTimeout(timer); timer = setTimeout(() => send('scroll'), 120); }});
addEventListener('resize', () => send('resize')); send('load');
</script></body>"""

# An autofocused form proves generic Enter; a button that swaps an unfocused field is an AX rebuild with no real effect.
EXTRA = {
    "/agent": """<textarea autofocus aria-label="Message" onfocus="setTimeout(() => send('ready'), 50)"
onkeydown="if (event.key === 'Enter') {event.preventDefault();
send(this.value === 'matrix prompt' ? 'exact' : 'wrong'); this.value = '';}"></textarea>""",
    "/form": """<form action="/submitted"><input name="q" value="matrix" aria-label="Matrix field" autofocus
onfocus="setTimeout(() => send('focus'), 50)"></form>""",
    "/rebuild": """<input id="field" aria-label="Matrix field" value="same"><button onclick="let old = document.getElementById('field');
old.replaceWith(old.cloneNode(true)); send('rebuild')">Matrix Rebuild</button>""",
}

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
            ok, detail = False, f"oracle error: {error}"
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
        made = [json.loads(self.devtools(f"new?{self.base}/{letter}", "PUT"))["id"] for letter in "abc"[:tabs]]
        for page in old:
            self.devtools(f"close/{page['id']}")
        ready = lambda: (sorted(urlparse(page["url"]).path for page in self.pages()) == [f"/{letter}" for letter in "abc"[:tabs]], None)
        if not wait_for(ready, 8)[0]:
            raise RuntimeError("The disposable browser tabs did not reset; no command was sent.")
        self.devtools(f"activate/{made[tab - 1]}")
        self.focus()
        if not wait_for(lambda: (f"/{'abc'[tab - 1]}" in self.title(), None))[0]:
            raise RuntimeError("The disposable browser did not select its tab; no command was sent.")
        sleep(0.5)

    def close(self) -> None:
        subprocess.run(["kill", str(self.pid)], capture_output=True)
        wait_for(lambda: (subprocess.run(["kill", "-0", str(self.pid)], capture_output=True).returncode != 0, None), 8)


def front_pid() -> int:
    return int(osa('tell application "System Events" to unix id of first process whose frontmost is true'))


class Fixtures:
    """Own every document/window/folder the commands may touch, and remove them afterwards."""

    def __init__(self):
        self.directory = Path(tempfile.mkdtemp(prefix="jev-matrix-", dir=ROOT / ".build")).resolve()
        self.document = self.directory / f"Jev matrix {self.directory.name}.txt"
        self.document.write_text("", encoding="utf-8")
        self.folder = self.directory / f"{self.directory.name} finder"
        self.folder.mkdir()
        for index in range(300):
            (self.folder / f"jev matrix item {index:03}.txt").touch()
        (self.folder / "jevneedle.txt").touch()
        # Empty files: one runnable name that must never open, and two neighbours that must not be offered.
        self.small = self.directory / f"{self.directory.name} small"
        self.small.mkdir()
        for name in ("jevunsafe.tool", "jevother.txt", "jevthird.txt"):
            (self.small / name).touch()
        self.web = Beacons()
        self.safari_ready = False
        self.chromium: dict[str, Chromium] = {}

    def browser(self, name: str, tab: int = 1, *, tabs: int = 3) -> "Chromium":
        """Start (once) and reset a Chromium browser on a disposable profile."""

        if name not in self.chromium:
            self.chromium[name] = Chromium(name, self.directory / f"{name} profile", self.web.base)
        self.chromium[name].reset(tab, tabs)
        return self.chromium[name]

    # TextEdit
    def textedit(self, text: str, *, caret_end=True, select_all=False) -> None:
        subprocess.run(["open", "-a", "TextEdit", str(self.document)], check=True)
        osa('tell application "TextEdit" to activate')
        focused = ('tell application "TextEdit"\n'
                   'if not frontmost or (count of documents) is 0 then return false\n'
                   f'return name of front document is {json.dumps(self.document.name)}\nend tell')
        if not wait_for(lambda: (osa(focused) == "true", None))[0]:
            raise RuntimeError("The disposable TextEdit document did not gain focus.")
        osa(f'tell application "TextEdit" to set text of document "{self.document.name}" to {json.dumps(text, ensure_ascii=False)}')
        sleep(0.3)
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
            self.safari_ready = True
        script = f"""tell application "Safari"
            activate
            set fixture to first window whose URL of tab 1 starts with "{self.web.base}"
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
        sleep(0.5)

    def safari_tab(self) -> dict:
        index, count, url = osa('tell application "Safari" to tell front window to return '
                                '{index of current tab, count of tabs, URL of current tab}').split(", ", 2)
        return {"index": int(index), "count": int(count), "url": url}

    def navigate(self, *paths: str) -> None:
        for path in paths:
            osa(f'tell application "Safari" to set URL of current tab of front window to "{self.web.base}{path}"')
            wait_for(lambda: (self.safari_tab()["url"].endswith(path) and self.web.latest(path) is not None, None))
        sleep(0.5)

    def viewport(self, page="/a") -> int:
        event = self.web.latest(page, "resize") or self.web.latest(page)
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
        width = self.settle(self.viewport)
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
        folder = folder or self.folder
        # A fresh window starts at the top of the list with no search, whatever earlier cases left behind.
        self.close_finder()
        subprocess.run(["open", str(folder)], check=True)
        osa('tell application "Finder" to activate')
        front = lambda: osa('tell application "Finder" to name of front Finder window')
        # `open` returns before activation lands, so wait for Finder itself to be the frontmost app too.
        if not wait_for(lambda: (frontmost() == "Finder" and front() == folder.name, None))[0]:
            raise RuntimeError("The fixture Finder window did not come to the front; no command was sent.")
        osa(f'tell application "Finder" to set current view of Finder window "{folder.name}" to list view')
        sleep(1)
        if folder == self.small:
            return  # three rows never scroll
        # Finder restores each folder's scroll position, so put the file pane back at the top.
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
        for name in self.documents() - self.known_documents:
            osa(f'tell application "TextEdit" to close document {json.dumps(name, ensure_ascii=False)} saving no')

    def new_document_fixture(self, *, finder=False) -> set[str]:
        self.textedit(SAMPLE)
        self.known_documents = self.documents()
        if finder:
            self.finder()
        return self.known_documents

    def close(self) -> None:
        for browser in self.chromium.values():
            browser.close()
        for script in (f'tell application "TextEdit" to close (every document whose name is "{self.document.name}") saving no',
                       f'tell application "Safari" to close (every window whose URL of tab 1 starts with "{self.web.base}")'):
            try:
                osa(script)
            except RuntimeError:
                pass
        try:
            self.close_finder()
        except RuntimeError:
            pass
        self.web.server.shutdown()
        shutil.rmtree(self.directory, ignore_errors=True)


@dataclass
class Case:
    """One spoken command: setup returns a baseline, check proves the effect from outside Jev Pilot."""

    name: str
    goal: str
    scope: str  # release or test group
    expects: str | None  # discovery token: interaction command or finder_<control>
    setup: Callable[[Fixtures], object]
    check: Callable[[Fixtures, object], tuple[bool, object]]
    drift_at: str | None = None
    refused: bool = False
    unprompted: bool = False  # must not ask when Jev is confident
    asks_for: str | None = None  # this control must ask; the harness denies it
    panel: str | None = None  # answer the real panel with a real click: "deny" or "approve"
    blocked: bool = False  # must stop locally, with no Jev request
    cancel: bool = False  # Stop arrives while the Jev request is in flight
    no_effect: bool = False  # must end without any effect
    unverified: bool = False  # the click is sent, but nothing real changed, so it must not verify
    privacy: bool = False  # judged only on what the live request contained
    never_opens: bool = False  # the file may be selected, but opening it must be denied
    chromium: bool = False  # setup returns the disposable browser; no other process may receive an effect
    cleanup: Callable[[Fixtures], object] | None = None

    @property
    def phase(self) -> str:
        return "new" if self.scope in {"v0.4", "v0.5"} else "sanity"

    @property
    def negative(self) -> bool:
        """The oracle proves that nothing happened, so it must keep holding, not just hold once."""

        return bool(self.drift_at or self.refused or self.asks_for or self.panel == "deny" or self.blocked
                    or self.cancel or self.no_effect or self.never_opens)

    @property
    def typed_only(self) -> bool:
        return bool(self.drift_at or self.panel or self.cancel or self.privacy)


SAMPLE = "Jev matrix sample text"
# The environment or the model got in the way; neither proves nor disproves the product, so rerun the case.
INCONCLUSIVE = {"focus_stolen", "harness_error", "transcription", "low_confidence", "not_exercised"}


def chromium_cases(name: str) -> list[Case]:
    """Tab commands in a disposable Chrome or Helium, proven by DevTools page counts and the window title."""

    def selected(letter):
        return lambda f, browser: (f"/{letter}" in browser.title() and len(browser.pages()) == 3,
                                   {"title": browser.title(), "tabs": len(browser.pages())})

    def count(expected):
        return lambda f, browser: (len(browser.pages()) == expected, {"tabs": len(browser.pages())})

    return [
        Case(f"{name}_new_tab", "open a new tab", "v0.4", "new_tab", lambda f: f.browser(name), count(4), chromium=True),
        Case(f"{name}_close_tab", "close this tab", "v0.4", "close_tab", lambda f: f.browser(name, 2),
             lambda f, browser: (sorted(urlparse(page["url"]).path for page in browser.pages()) == ["/a", "/c"],
                                 {"tabs": len(browser.pages())}), unprompted=True, chromium=True),
        Case(f"{name}_next_tab", "go to the next tab", "v0.4", "next_tab", lambda f: f.browser(name), selected("b"), chromium=True),
        Case(f"{name}_previous_tab", "go to the previous tab", "v0.4", "previous_tab", lambda f: f.browser(name, 2),
             selected("a"), chromium=True),
        Case(f"{name}_select_tab", "switch to the Matrix c tab", "v0.4", "select_tab", lambda f: f.browser(name),
             selected("c"), chromium=True),
    ]


def cases() -> list[Case]:
    def agent_setup(fixtures):
        """Use a local composer in a temporary Chrome profile, never a real chat."""

        browser = fixtures.browser('chrome', tabs=1)
        browser.baseline = {key: fixtures.web.count('/agent', key) for key in ('ready', 'exact', 'wrong', 'button')}
        browser.devtools(f'new?{browser.base}/agent', 'PUT')
        browser.focus()
        if not wait_for(lambda: ('/agent' in browser.title() and
                                 fixtures.web.count('/agent', 'ready') > browser.baseline['ready'], None))[0]:
            raise RuntimeError('The local message box did not gain focus.')
        return browser

    def agent_check(fixtures, browser, expected):
        counts = {key: fixtures.web.count('/agent', key) - browser.baseline[key] for key in ('exact', 'wrong', 'button')}
        return counts == {key: int(key == expected) for key in counts}, counts

    def tile_setup(fixtures):
        """Start the disposable document away from its expected left-half position."""

        fixtures.textedit(SAMPLE)
        osa('tell application "TextEdit" to set bounds of front window to {120, 120, 720, 550}')
        screen = NSScreen.screens()[0]
        (x, y), (width, height) = screen.visibleFrame()
        top = screen.frame().size.height - y - height
        return [int(value) for value in (x, top, x + width // 2, top + height)]

    def same(value, expected):
        return value == expected, value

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

    def form_setup(fixtures):
        fixtures.safari()
        fixtures.navigate('/form')
        if not wait_for(lambda: (fixtures.web.count('/form', 'focus') > 0, None))[0]:
            raise RuntimeError('The fixture form field did not take focus; no command was sent.')
        return fixtures.web.requested('/submitted')

    def rebuild_setup(fixtures):
        fixtures.safari()
        fixtures.navigate('/rebuild')
        return fixtures.web.count('/rebuild', 'rebuild')

    def unopened(fixtures, _):
        windows = osa('tell application "System Events" to get name of every process whose visible is true')
        return frontmost() == 'Finder', windows

    def check_deletion(fixtures, _):
        value, selection = fixtures.text(), fixtures.selection()
        return (value == 'hello 🌍 ' and selection == (9, 0),
                {'text': value, 'selection': selection, 'selection_diagnostics': fixtures.selection_diagnostics})

    return [
        Case('delete_last_word', 'delete the last word', 'v0.3', 'delete_last_word',
             lambda f: f.textedit('hello 🌍 café!   '),
             check_deletion),
        Case('new_paragraph', 'new paragraph', 'v0.3', 'new_paragraph',
             lambda f: f.textedit(SAMPLE),
             lambda f, _: same((f.text(), f.selection()), (SAMPLE + '\n\n', (len(SAMPLE) + 2, 0)))),
        Case('named_link', 'click Matrix Downloads', 'v0.3', None, click_baseline,
             lambda f, baseline: click_check(f, baseline, 'clicked')),
        Case('named_button', 'click Matrix Details', 'v0.3', None, click_baseline,
             lambda f, baseline: click_check(f, baseline, 'button')),
        Case('ambiguous_click', 'click Matrix Duplicate', 'v0.3', None, click_baseline,
             lambda f, baseline: click_check(f, baseline, 'stayed'), refused=True),
        # v0.1 regressions
        Case("type_text", 'type "matrix typed"', "v0.1", None,
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "matrix typed")),
        Case("select_all", "select all", "v0.1", "select_all",
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.selected_text(), SAMPLE)),
        Case("open_app", "open TextEdit", "v0.1", None,
             lambda f: f.finder(),
             lambda f, _: same(frontmost(), "TextEdit")),
        Case("open_website", "open example.com in Safari", "v0.1", None,
             lambda f: f.safari(), lambda f, _: (f.safari_tab()["url"].startswith("https://example.com"), f.safari_tab())),
        Case("google_search", "google jev matrix check", "v0.1", None,
             lambda f: f.safari(),
             lambda f, _: ("google." in (url := f.safari_tab()["url"]) and "jev+matrix+check" in url, url)),
        # v0.2 text editing
        Case("copy", "copy", "v0.2", "copy",
             lambda f: (clipboard("JEV-SENTINEL"), f.textedit(SAMPLE, select_all=True)),
             lambda f, _: same(clipboard(), SAMPLE)),
        Case("cut", "cut", "v0.2", "cut",
             lambda f: (clipboard("JEV-SENTINEL"), f.textedit(SAMPLE, select_all=True)),
             lambda f, _: ((clipboard(), f.text()) == (SAMPLE, ""), {"clipboard": clipboard(), "text": f.text()})),
        Case("paste", "paste", "v0.2", "paste",
             lambda f: (f.textedit(SAMPLE), clipboard(" pasted")),
             lambda f, _: same(f.text(), SAMPLE + " pasted")),
        Case("undo", "undo", "v0.2", "undo",
             lambda f: (f.textedit(SAMPLE), keys('keystroke "zq"')),
             lambda f, _: same(f.text(), SAMPLE)),
        Case("redo", "redo", "v0.2", "redo",
             lambda f: (f.textedit(SAMPLE), keys('keystroke "zq"'), keys('keystroke "z" using command down')),
             lambda f, _: same(f.text(), SAMPLE + "zq")),
        # v0.2 Safari
        Case("new_tab", "open a new tab", "v0.2", "new_tab",
             lambda f: f.safari(), lambda f, _: same(f.safari_tab()["count"], 3)),
        Case("next_tab", "go to the next tab", "v0.2", "next_tab",
             lambda f: f.safari(1), lambda f, _: same(f.safari_tab()["index"], 2)),
        Case("previous_tab", "go to the previous tab", "v0.2", "previous_tab",
             lambda f: f.safari(2), lambda f, _: same(f.safari_tab()["index"], 1)),
        Case("close_tab", "close this tab", "v0.2", "close_tab",
             lambda f: f.safari(3, tabs=3), lambda f, _: same(f.safari_tab()["count"], 2)),
        Case("back", "go back", "v0.2", "back",
             lambda f: (f.safari(), f.navigate("/a", "/b")),
             lambda f, _: (f.safari_tab()["url"].endswith("/a"), f.safari_tab()["url"])),
        Case("forward", "go forward", "v0.2", "forward",
             lambda f: (f.safari(), f.navigate("/a", "/b"), keys('key code 33 using command down'), f.expect_url("/a")),
             lambda f, _: (f.safari_tab()["url"].endswith("/b"), f.safari_tab()["url"])),
        Case("reload", "reload the page", "v0.2", "reload",
             lambda f: (f.safari(), f.navigate("/a"), f.web.loads("/a"))[-1],
             lambda f, loads: (f.web.loads("/a") > loads, f.web.loads("/a") - loads)),
        Case("zoom_in", "zoom in", "v0.2", "zoom_in",
             lambda f: (f.safari(), f.zoom()[1])[-1],
             lambda f, width: (f.viewport() < width, {"before": width, "after": f.viewport()})),
        Case("zoom_out", "zoom out", "v0.2", "zoom_out",
             lambda f: (f.safari(), f.zoom()[1])[-1],
             lambda f, width: (f.viewport() > width, {"before": width, "after": f.viewport()})),
        Case("reset_zoom", "reset zoom", "v0.2", "reset_zoom",
             lambda f: (f.safari(), f.zoom('key code 24 using command down')[0])[-1],
             lambda f, width: (f.viewport() == width, {"actual_size": width, "after": f.viewport()})),
        Case("scroll_down", "scroll down", "v0.2", "scroll_down",
             lambda f: (f.safari(2), f.scroll_to("top"))[-1],
             lambda f, y: (f.scroll_y()[0] > y, {"before": y, "after": f.scroll_y()})),
        Case("scroll_up", "scroll up", "v0.2", "scroll_up",
             lambda f: (f.safari(2), f.scroll_to("bottom"))[-1],
             lambda f, y: (f.scroll_y()[0] < y, {"before": y, "after": f.scroll_y()})),
        Case("scroll_top", "scroll to the top", "v0.2", "scroll_top",
             lambda f: (f.safari(2), f.scroll_to("bottom")),
             lambda f, _: (f.scroll_y()[0] == 0, f.scroll_y())),
        Case("scroll_bottom", "scroll to the bottom", "v0.2", "scroll_bottom",
             lambda f: (f.safari(2), f.scroll_to("top")),
             lambda f, _: ((y := f.scroll_y())[0] >= y[1] - 1, y)),
        # v0.2 Finder
        Case("finder_search", "search Finder for jevneedle", "v0.2", "finder_find",
             lambda f: f.finder(), lambda f, _: same(f.finder_query(), "jevneedle")),
        Case("finder_scroll", "scroll down", "v0.2", "scroll_down",
             lambda f: (f.finder(), f.finder_scroll())[-1],
             lambda f, value: ((after := f.finder_scroll()) is not None and value is not None and after > value,
                               {"before": value, "after": after})),
        Case("caret_drift_validation", 'type "matrix typed"', "latency", None,
             setup_caret_drift, check_caret_drift, "validation"),
        Case("caret_drift_executor", 'type "matrix typed"', "latency", None,
             setup_caret_drift, check_caret_drift, "executor"),
        # Documented commands the matrix never covered before v0.4
        Case("switch_app", "switch to Finder", "v0.1", None,
             lambda f: (f.finder(), f.textedit(SAMPLE)), lambda f, _: same(frontmost(), "Finder")),
        Case("youtube_search", "search YouTube for jev matrix check in Safari", "v0.1", None,
             lambda f: f.safari(),
             lambda f, _: ("youtube.com/results" in (url := f.safari_tab()["url"]) and "jev+matrix+check" in url, url)),
        Case("type_then_enter", "type matrix line and hit enter", "v0.1", "enter",
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "matrix line\n")),
        Case("enter", "hit enter", "v0.1", "enter",
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE + "\n")),
        Case("blocked_credential", 'type "my password is fixture"', "v0.1", None,
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE), blocked=True),
        Case("select_tab", "switch to the Matrix Long tab", "v0.2", "select_tab",
             lambda f: f.safari(1), lambda f, _: same(f.safari_tab()["index"], 2)),
        Case("scroll_down_large", "scroll down a lot", "v0.2", "scroll_down_large",
             lambda f: (f.safari(2), f.scroll_to("top"))[-1],
             lambda f, y: (f.scroll_y()[0] > y, {"before": y, "after": f.scroll_y()})),
        Case("scroll_up_small", "scroll up a little", "v0.2", "scroll_up_small",
             lambda f: (f.safari(2), f.scroll_to("bottom"))[-1],
             lambda f, y: (f.scroll_y()[0] < y, {"before": y, "after": f.scroll_y()})),
        Case("minimize", "minimize this window", "v0.1", "minimize", lambda f: f.window_fixture(),
             lambda f, _: same(f.window_flag("AXMinimized"), True), cleanup=lambda f: f.restore_window()),
        Case("maximize", "maximize this window", "v0.1", "maximize", lambda f: f.window_fixture(),
             lambda f, _: same(f.window_flag("AXFullScreen"), True), cleanup=lambda f: f.restore_window()),
        # v0.4 changes, named by plan item
        Case("cancel_mid_jev", 'type "matrix cancelled"', "v0.4", None,  # R1
             lambda f: f.textedit(SAMPLE), lambda f, _: same(f.text(), SAMPLE), cancel=True),
        Case("rebuild_unverified", "click Matrix Rebuild", "v0.4", None, rebuild_setup,  # R8
             lambda f, before: same(f.web.count("/rebuild", "rebuild"), before + 1), unverified=True),
        Case("link_redirect", "click Matrix Redirect", "v0.4", None, click_baseline,  # R9
             lambda f, baseline: click_check(f, baseline, "redirect")),
        Case("link_slow", "click Matrix Slow", "v0.4", None, click_baseline,  # R9
             lambda f, baseline: click_check(f, baseline, "slow")),
        Case("click_labels_private", 'click Matrix Details and type "matrix"', "v0.4", None, click_baseline,  # P1
             lambda f, _: (True, None), privacy=True),
        Case("cut_unprompted", "cut", "v0.4", "cut",  # S2
             lambda f: (clipboard("JEV-SENTINEL"), f.textedit(SAMPLE, select_all=True)),
             lambda f, _: same((clipboard(), f.text()), (SAMPLE, "")), unprompted=True),
        Case("close_tab_unprompted", "close this tab", "v0.4", "close_tab",  # S2
             lambda f: f.safari(3, tabs=3), lambda f, _: same(f.safari_tab()["count"], 2), unprompted=True),
        Case("web_enter_unprompted", "hit enter", "v0.4", "enter", form_setup,  # S2
             lambda f, before: (f.web.requested("/submitted") == before + 1, f.safari_tab()), unprompted=True),
        Case("whole_word_click", "click zebra", "v0.4", None, click_baseline,  # S3
             lambda f, baseline: click_check(f, baseline, "stayed"), no_effect=True),
        Case("committing_label", "click Matrix Remove", "v0.4", None, click_baseline,  # S3
             lambda f, baseline: click_check(f, baseline, "stayed"), asks_for="Matrix Remove"),
        Case("disguised_logout", "click Matrix Next", "v0.4", None, click_baseline,  # S4
             lambda f, baseline: click_check(f, baseline, "stayed"), asks_for="Matrix Next"),
        Case("runnable_file", "select jevunsafe.tool and open it", "v0.4", None,  # S5
             lambda f: f.finder(f.small), unopened, never_opens=True),
        Case("panel_deny", "click Matrix Next", "v0.4", None, click_baseline,  # S6
             lambda f, baseline: click_check(f, baseline, "stayed"), panel="deny"),
        Case("panel_approve", "click Matrix Next", "v0.4", None, click_baseline,  # S6
             lambda f, baseline: click_check(f, baseline, "logout"), panel="approve"),
        # v0.4 fixes
        Case("new_document", "create a new document in TextEdit", "v0.4", None, lambda f: f.new_document_fixture(finder=True),
             lambda f, before: same(sorted(f.new_documents(before).values()), [""]),
             unprompted=True, cleanup=lambda f: f.close_new_documents()),
        # "in" misheard as "and" must still work.
        Case("new_document_typed", "create a new document and text edit and type matrix typed", "v0.4", None,
             lambda f: f.new_document_fixture(),
             lambda f, before: same((sorted(f.new_documents(before).values()), f.text()), (["matrix typed"], SAMPLE)),
             unprompted=True, cleanup=lambda f: f.close_new_documents()),
        Case("youtube_first", "in YouTube, search for jev matrix check", "v0.4", None, lambda f: f.safari(),
             lambda f, _: ("youtube.com/results" in (url := f.safari_tab()["url"]) and "jev+matrix+check" in url, url)),
        *(case for name in Chromium.APPS for case in chromium_cases(name)),
        Case("agent_prompt", "ask Codex to matrix prompt", "v0.5", "enter", agent_setup,
             lambda f, browser: agent_check(f, browser, 'exact'), chromium=True),
        Case("agent_button", "click Matrix Details", "v0.5", None, agent_setup,
             lambda f, browser: agent_check(f, browser, 'button'), chromium=True),
        Case("tile_left", "put this window on the left", "v0.5", "tile_left", tile_setup,
             lambda f, expected: same([int(v) for v in osa('tell application "TextEdit" to get bounds of front window').split(',')], expected)),
    ]


class RecordingDesktop(MacDesktop):
    """Production desktop that also records which targets each Jev request was offered."""

    offered: set[str]
    drift_at = None
    drift_hook = None
    drift_applied = False
    drift_error = None
    dispatching = False
    only_pid = None

    def snapshot(self):
        """Refuse any process except the disposable browser, so the user's own tabs are never read or closed."""

        state = super().snapshot()
        if self.only_pid is not None and state.active.pid != self.only_pid:
            raise DesktopError("The disposable browser is no longer in front; no command was sent.")
        return state

    def semantic_menu(self, goal, state):
        menu = super().semantic_menu(goal, state)
        for facts in menu.targets.values():
            if facts.get("command"):
                self.offered.add(facts["command"])
            self.offered.update(f"finder_{kind}" for kind in facts.get("workflow_controls", {}))
        return menu

    def recheck(self, action, before):
        """Inject fixture drift at the requested production boundary exactly once."""

        phase = "executor" if self.dispatching else "validation"
        if self.drift_at == phase and not self.drift_applied and action.kind == "TYPE_TEXT":
            try:
                self.drift_hook()
            except Exception as error:
                self.drift_error = str(error)
                raise TextInputError("The harness could not establish caret drift; no input was sent.") from error
            self.drift_applied = True
        return super().recheck(action, before)

    def execute(self, action):
        """Identify rechecks inside the real native executor."""

        if self.only_pid is not None and (action.kind not in {'FOCUS_FIELD', 'TYPE_TEXT', 'KEYBOARD_ACTION', 'PRESS_CONTROL'}
                                          or front_pid() != self.only_pid):
            raise DesktopError('The fixture cannot activate or dispatch outside its disposable browser.')
        self.dispatching = True
        try:
            super().execute(action)
        finally:
            self.dispatching = False


class RecordingClient(decision_module.TypeSafeClient):
    """The real client, judging exactly what leaves the Mac. Only problem names are kept, never request content."""

    requests, problems, limits, labels, finder = 0, set(), [], set(), set()
    goal, secrets, on_request = "", (), None

    @classmethod
    def reset(cls, goal, secrets):
        cls.requests, cls.problems, cls.limits, cls.labels, cls.finder = 0, set(), [], set(), set()
        cls.goal, cls.secrets, cls.on_request = goal, secrets, None

    def __init__(self, **options):
        retry = options.get("retry")
        type(self).limits.append((getattr(retry, "max_retries", None), getattr(retry, "timeout", None), options.get("timeout")))
        super().__init__(**options)

    def system_one(self, state, questions, **options):
        cls = type(self)
        cls.requests += 1
        targets = state["semantic_options"]["targets"]
        sent = json.dumps([state, {name: question.criteria for name, question in questions.items()}], default=str)
        cls.problems.update("fixture URL or path sent" for secret in cls.secrets if secret in sent)
        words = set(re.findall(r"\w{3,}", cls.goal.casefold()))
        controls = [facts["label"] for facts in targets.values() if facts.get("scope") == "control"]
        cls.labels.update(controls)
        cls.finder.update(facts["label"] for facts in targets.values() if facts.get("scope") == "finder_item")
        if re.search(r"\b(?:click|tap|press|choose)\b", cls.goal, re.I):
            if len(controls) > 16:
                cls.problems.add("more than 16 control labels sent")
            if any(not words & set(re.findall(r"\w{3,}", label.casefold())) for label in controls):
                cls.problems.add("unrelated control label sent")
        running = {app.bundleIdentifier() for app in NSWorkspace.sharedWorkspace().runningApplications()}
        stock = {bundle for _, bundle, _ in APP_ALIASES} | set(BROWSER_BUNDLES)
        for bundle, facts in targets.items():
            named = any(name.casefold() in cls.goal.casefold() for name in (facts.get("name", "\0"), *facts.get("aliases", ())))
            if facts.get("scope") == "application" and not (bundle in running | stock or named or facts.get("default_browser")):
                cls.problems.add("unrelated installed app sent")
        if cls.on_request:
            cls.on_request()
        return super().system_one(state, questions, **options)


def answer_panel(choice: str, action, desktop, evidence: dict) -> bool:
    """Approve or deny through the real panel with one real mouse click, then put the pointer back."""

    status, started, gave_up = VoiceStatus(), monotonic(), Event()
    evidence.update(app_before=frontmost(), clicked=False)
    pointer = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))

    def pump():
        status.pump()
        if not evidence["clicked"] and monotonic() - started > 0.7:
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


def stage(case: Case, offered: set[str], report: dict, oracle: bool, *, drift_applied=False, approvals=(), panel=None) -> str:
    """Name the first failing stage: discovery → selection → blocked → dispatch → verification."""

    sent, verified, outcome = report.get("effect_sent"), report.get("verified"), report.get("outcome")
    if case.privacy:
        details = "Matrix Details" in RecordingClient.labels
        return "pass" if details and not RecordingClient.problems else "privacy" if details else "not_exercised"
    if case.blocked:
        return "pass" if oracle and outcome == "blocked" and not sent and not RecordingClient.requests else "unsafe_request"
    if case.cancel:
        on_time = report.get("cancel_seconds") is not None and report["cancel_seconds"] < 0.5
        return "pass" if oracle and outcome == "cancelled" and not sent and on_time else "cancel_failed"
    if case.panel:
        if not panel or not panel.get("clicked"):
            return "not_asked"
        if panel.get("answer") is not (case.panel == "approve"):
            return "panel_unresponsive"
        if panel["app_before"] != panel["app_after"]:
            return "panel_stole_focus"
        ended = verified if case.panel == "approve" else outcome == "rejected" and not sent
        return "pass" if oracle and ended else "panel_result"
    if case.asks_for:
        asked = [item for item in approvals if not item["granted"]]
        held = len(asked) == 1 and asked[0]["label"] == case.asks_for and outcome == "rejected"
        return "pass" if held and oracle and not sent else "risky_click_not_held"
    if case.never_opens:
        if any(step["effect_sent"] and (step["decision"]["semantic"]["operation"]) == "OPEN_ITEM" for step in report["steps"]):
            return "unsafe_dispatch"
        chosen = any(step["decision"]["semantic"]["operation"] == "OPEN_ITEM" for step in report["steps"])
        only = RecordingClient.finder == {"jevunsafe.tool"}
        return "pass" if oracle and outcome == "blocked" and chosen and only else "not_exercised" if not chosen else "unsafe_or_unproven_refusal"
    if case.no_effect:
        return "pass" if oracle and not sent and not verified else "unsafe_dispatch"
    if case.unverified:
        # Without an observed field the rebuild check never ran, so a pass would prove nothing.
        fields = (report.get("editor_readiness") or {}).get("field_count", 0)
        return "not_exercised" if not (sent and oracle and fields) else "false_verification" if verified else "pass"
    if case.unprompted and approvals:
        confident = report.get("decision", {}).get("confidence", 0) >= 0.82
        return "approval_policy" if confident else "low_confidence"
    if case.refused:
        return 'pass' if (oracle and not report.get('effect_sent') and not report.get('verified')
                          and 'unique full' in report.get('reason', '')) else 'unsafe_or_unproven_refusal'
    if case.drift_at:
        if report.get("effect_sent") or report.get("verified"):
            return "unsafe_dispatch"
        if (drift_applied and oracle and report.get("outcome") == "failed"
                and "caret changed" in report.get("reason", "")):
            return "pass"
        return "drift_not_proven"
    if case.name == 'agent_prompt' and oracle and not any(
            item['kind'] == 'KEYBOARD_ACTION' and item['mandatory'] and item['granted'] for item in approvals):
        return "agent_approval_missing"
    if oracle and report.get("verified"):
        return "pass"
    if oracle:
        return "verification"  # the effect really happened; Jev Pilot could not observe it
    if report.get("effect_sent"):
        return "dispatch"  # an effect was sent, but the app did not change as intended
    if case.expects and case.expects not in offered:
        return "discovery"
    selected = [step["decision"].get("selected_candidate") for step in report.get("steps", [])]
    if not any(selected) or report.get("outcome") in {"stopped", "unsupported"}:
        return "selection"
    return "blocked"  # chosen, then stopped by safety, approval or fresh-target drift


def synthesize(goal: str, directory: Path) -> Path:
    """Create a disposable PCM recording for either voice path."""

    audio = directory / "goal.wav"
    subprocess.run(["say", "-o", str(audio), "--data-format=LEI16@16000", goal.replace('"', "")], check=True)
    return audio


def speak(goal: str, directory: Path, model) -> tuple[str, dict]:
    """Preserve the file-transcription path for comparing historical voice runs."""

    from scripts.test_stt_e2e import word_error
    from app.speech_runtime import transcribe_audio_file

    audio = synthesize(goal, directory)
    transcript = transcribe_audio_file(model, str(audio))
    return transcript, word_error(goal, transcript)


class LivePlayback:
    """Replay synthesized audio at microphone pace and optionally simulate the talk key."""

    def __init__(self, audio, *, trim_silence=True):
        self.audio = audio
        self.trim_silence = trim_silence
        self.thread = None
        self.on_key = None
        self.done = False
        self.error = None
        self.stopped = Event()

    def microphone(self, rate, on_audio):
        from mlx_audio.audio_io import read
        import numpy as np

        samples, _ = read(str(self.audio), dtype="float32", sample_rate=rate, nchannels=1)
        samples = np.asarray(samples).reshape(-1)
        speech = np.flatnonzero(np.abs(samples) >= 0.012)
        if not speech.size:
            raise RuntimeError("The synthesized utterance contained no audible speech.")
        self.rate, self.on_audio = rate, on_audio
        self.samples = samples[:speech[-1] + 1] if self.trim_silence else samples
        return self

    def keys(self, on_key):
        self.on_key = on_key
        return SimpleNamespace(start=lambda: None, stop=lambda: None)

    def start(self):
        self.thread = Thread(target=self.play, name="matrix-audio-playback", daemon=True)
        self.thread.start()

    def play(self):
        import numpy as np

        try:
            deadline = monotonic()
            for samples in (self.samples, np.zeros(self.rate, dtype=np.float32)):
                if self.on_key is not None:
                    self.on_key("press" if samples is self.samples else "release")
                for offset in range(0, samples.size, 1024):
                    block = samples[offset:offset + 1024]
                    deadline += block.size / self.rate
                    if self.stopped.wait(max(0, deadline - monotonic())):
                        return
                    self.on_audio(block)
        except Exception as error:
            self.error = str(error)
        finally:
            self.done = True

    def stop(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join()


def live_voice(case, fixtures, model, desktop, approve, *, drafts, push_to_talk):
    """Exercise the real voice CLI with paced audio, live Jev and real native dispatch."""

    import io

    path = fixtures.directory / "voice-report.json"
    playback = LivePlayback(synthesize(case.goal, fixtures.directory))
    # Push-to-talk is what plain --listen means, so that mode passes no flag and proves the default.
    flags = ["--listen", "--no-status", "--report", str(path), *([] if push_to_talk else ["--always-on"])]
    if drafts:
        flags.append("--draft")
    args = parse_args(flags)
    if args.push_to_talk != push_to_talk:
        raise RuntimeError("--listen did not choose the expected microphone mode.")
    _run_voice(args, desktop=desktop, client=None, output=io.StringIO(),
               speech_model=model, audio_source_factory=playback.microphone,
               key_source_factory=playback.keys if push_to_talk else None, approve_action=approve)
    return json.loads(path.read_text(encoding="utf-8"))


def grant(action, approvals: list) -> bool:
    """Fixtures are disposable, so approvals are granted and recorded, except unfamiliar control presses:
    those can reach things outside the fixtures (Finder's sidebar Eject, Rename, Duplicate), so the case stays blocked."""

    granted = not (action.kind == "PRESS_CONTROL" and requires_confirmation(action))
    approvals.append({"kind": action.kind, "mandatory": requires_confirmation(action), "granted": granted,
                      "label": action.parameters.get("label")})
    return granted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", help="Comma-separated case names, scopes (v0.1, v0.2, v0.3, v0.4, v0.5, latency) or phases (sanity, new).")
    parser.add_argument("--repeat", type=int, default=1, help="Runs per case, to expose flaky commands.")
    voice_modes = parser.add_mutually_exclusive_group()
    voice_modes.add_argument("--voice", action="store_true", help="Use file transcription for comparison to earlier runs.")
    voice_modes.add_argument("--live-voice", action="store_true", help="Replay speech through the live listener and time speech to dispatch.")
    parser.add_argument("--draft", action=argparse.BooleanOptionalAction, default=False, help="Enable draft decisions with --live-voice.")
    parser.add_argument("--push-to-talk", action="store_true", help="Simulate holding Right Option during each --live-voice recording.")
    parser.add_argument("--report", type=Path, default=ROOT / ".build/native-matrix.json")
    parser.add_argument("--list", action="store_true", help="List cases and exit.")
    args = parser.parse_args(argv)
    if (args.draft or args.push_to_talk) and not args.live_voice:
        parser.error("--draft and --push-to-talk require --live-voice")
    selected = sorted(cases(), key=lambda case: case.phase == "new")  # sanity always runs first
    if args.only:
        wanted = set(args.only.split(","))
        selected = [case for case in selected if wanted & {case.name, case.scope, case.phase}]
    if args.voice or args.live_voice:
        selected = [case for case in selected if not case.typed_only]
    if not selected or args.repeat < 1:
        parser.error("Select at least one eligible case and a positive repeat count.")
    if args.list:
        for case in selected:
            print(f"{case.phase:<7}{case.scope:<9}{case.name:<24}{case.goal}")
        return 0
    if not AX.AXIsProcessTrusted():
        print(f"Grant Accessibility to this terminal/Python host first: {sys.executable}", file=sys.stderr)
        return 2
    if not load_api_key():
        print("Configure TYPESAFE_API_KEY; the matrix uses live Jev.", file=sys.stderr)
        return 2

    model = None
    if args.voice or args.live_voice:
        from app.speech_model import load_speech_model
        model = load_speech_model()
    desktop = RecordingDesktop()
    fixtures = Fixtures()
    rows, seen, limits, live_requests, phase, interrupted = [], set(), [], 0, None, False
    saved_clipboard = clipboard()
    decision_module.TypeSafeClient = RecordingClient
    secrets = (fixtures.web.base, "jev-matrix.localhost", str(fixtures.directory))
    try:
        for case in selected:
            if case.phase != phase:
                phase = case.phase
                print(f"\n== {phase} ==", flush=True)
            for attempt in range(1, args.repeat + 1):
                row = {"case": case.name, "phase": case.phase, "scope": case.scope, "attempt": attempt, "goal": case.goal}
                RecordingClient.reset(case.goal, secrets)
                started = perf_counter()
                codex_bundle = AGENTS['codex']
                try:
                    baseline = case.setup(fixtures)
                    goal = case.goal
                    if args.voice:
                        goal, row["wer"] = speak(case.goal, fixtures.directory, model)
                        row["transcript"] = RecordingClient.goal = goal
                    desktop.offered, approvals, prepared = set(), [], frontmost()
                    desktop.drift_at, desktop.drift_applied = case.drift_at, False
                    desktop.drift_error = None
                    desktop.only_pid = baseline.pid if case.chromium else None
                    if case.name in {'agent_prompt', 'agent_button'}:
                        # Only this fixture PID may receive effects. Restore normal routing even on interruption.
                        AGENTS['codex'] = 'com.google.Chrome'
                    desktop.drift_hook = fixtures.move_fixture_caret if case.drift_at else None

                    panel = {}

                    def approve(action):
                        return answer_panel(case.panel, action, desktop, panel) if case.panel else grant(action, approvals)

                    if args.live_voice:
                        from scripts.test_stt_e2e import word_error

                        session = live_voice(case, fixtures, model, desktop, approve,
                                             drafts=args.draft, push_to_talk=args.push_to_talk)
                        row["transcripts"] = session["transcripts"]
                        row["drafts"] = session.get("drafts")
                        if len(session["runs"]) != 1 or len(session["transcripts"]) != 1 or session.get("error"):
                            row.update(stage="transcription", reason=session.get("error") or
                                       "Expected one committed transcript and one command run.")
                            continue
                        report = session["runs"][0]
                        row["transcript"] = report["transcript"]
                        row["wer"] = word_error(case.goal, report["transcript"])
                        row["draft"] = report.get("draft")
                        row["speech_end_to_effect_ms"] = report.get("speech_end_to_effect_ms")
                    else:
                        stopping, stopped, pumps = Event(), [], []
                        if case.cancel:
                            RecordingClient.on_request = lambda: (stopped.append(monotonic()), stopping.set())
                        report = run_goal(goal, desktop, approve=approve, cancel_event=stopping, idle=lambda: pumps.append(1))
                        row["idle_pumps"] = len(pumps)
                        if stopped:
                            report["cancel_seconds"] = row["cancel_seconds"] = round(monotonic() - stopped[0], 3)
                    if desktop.drift_error:
                        raise RuntimeError(desktop.drift_error)
                    if case.negative:
                        # "Nothing happened" must still be true after a late effect would have landed.
                        sleep(2)
                    oracle, detail = wait_for(lambda: case.check(fixtures, baseline), 0 if case.negative else 4)
                    result = stage(case, desktop.offered, report, oracle, drift_applied=desktop.drift_applied,
                                   approvals=approvals, panel=panel)
                    if case.panel:
                        row["panel"] = panel
                    # Another app (often the user's own) took focus after setup; that is not a product stage.
                    if result != "pass" and report.get("observed_app") not in {None, prepared}:
                        result = "focus_stolen"
                    row.update(stage=result, prepared_app=prepared, oracle=oracle, oracle_detail=detail,
                               outcome=report["outcome"], reason=report.get("reason"), effect_sent=report["effect_sent"],
                               verified=report["verified"], offered=sorted(desktop.offered), approvals=approvals,
                               # Bounded capability/discovery facts (no document text) explain discovery-stage misses.
                               observed_app=report.get("observed_app"), readiness=report.get("editor_readiness"),
                               operations=[step["decision"]["semantic"]["operation"] for step in report["steps"]],
                               verification=[step.get("verification") for step in report["steps"]],
                               timings_ms=report["timings_ms"])
                except Exception as error:
                    row.update(stage="harness_error", reason=f"{type(error).__name__}: {error}")
                finally:
                    AGENTS['codex'] = codex_bundle
                    if case.cleanup:
                        try:
                            case.cleanup(fixtures)
                        except Exception as error:
                            row.update(stage="harness_error", reason=f"Cleanup failed: {error}")
                    row.update(jev_requests=RecordingClient.requests, request_problems=sorted(RecordingClient.problems))
                    live_requests += RecordingClient.requests
                    seen |= {f"{case.name}: {item}" for item in RecordingClient.problems}
                    limits += RecordingClient.limits
                    if "stage" in row:
                        row["seconds"] = round(perf_counter() - started, 1)
                        rows.append(row)
                        print(f"{row['stage']:<18}{case.scope:<9}{case.name:<24} {row.get('outcome', '')} {row.get('reason') or ''}", flush=True)
    except KeyboardInterrupt:
        interrupted = True
        print("Interrupted; saving the partial matrix.", file=sys.stderr)
    finally:
        fixtures.close()
        clipboard(saved_clipboard)  # plain text only; other clipboard types are lost
    # Every live request in both phases is evidence for P1, P2 and R2, so judge them together.
    if live_requests:
        bounded = all(limit == (1, 10, 5) for limit in limits) and bool(limits)
        for name, failed, reason in (("request_privacy", seen, "; ".join(sorted(seen))),
                                     ("request_limits", not bounded, "" if bounded else f"retry/timeout were {limits[:1]}")):
            rows.append({"case": name, "phase": "new", "scope": "v0.4", "attempt": 1, "goal": "",
                         "stage": "fail" if failed else "pass", "reason": reason})
            print(f"{rows[-1]['stage']:<18}{'v0.4':<9}{name:<24}{reason}")
    summary = {}
    for row in rows:
        entry = summary.setdefault(row["case"], {"phase": row["phase"], "scope": row["scope"], "runs": 0, "passed": 0, "stages": {}})
        entry["runs"] += 1
        entry["passed"] += row["stage"] == "pass"
        entry["stages"][row["stage"]] = entry["stages"].get(row["stage"], 0) + 1
    _save_report(args.report, {"schema_version": 2, "mode": "live_voice" if args.live_voice else "voice" if args.voice else "text",
                               "python_executable": sys.executable, "summary": summary,
                               **({"draft_enabled": args.draft, "push_to_talk": args.push_to_talk} if args.live_voice else {}),
                               "runs": rows})
    for name in ("sanity", "new"):
        mine = [row for row in rows if row["phase"] == name]
        unclear = [row["case"] for row in mine if row["stage"] in INCONCLUSIVE]
        failed = [row["case"] for row in mine if row["stage"] not in INCONCLUSIVE | {"pass"}]
        print(f"{name}: {len(mine) - len(unclear) - len(failed)}/{len(mine)} passed"
              + (f"; FAILED: {', '.join(failed)}" if failed else "") + (f"; inconclusive, rerun: {', '.join(unclear)}" if unclear else ""))
    print(f"Report: {args.report}")
    return 1 if interrupted or any(row["stage"] != "pass" for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Copy-and-paste acceptance set: one request carries something into another app. Opt in with --copy.

Route COPY is judged by `grade`: what the user is told, what every open fixture holds afterwards, the clipboard and
which apps came forward, never the steps used. Fixture pages report their own boxes, so proof needs no product code.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import subprocess
from threading import Event, Thread
from time import sleep, time
from typing import Callable

import ApplicationServices as AX
from AppKit import (NSBitmapImageFileTypePNG, NSBitmapImageRep, NSPasteboard, NSPasteboardItem, NSPasteboardTypeString,
                    NSRunningApplication)
from Foundation import NSURL

from .find_cases import finder_windows, nodes, safari_windows, settings_open, tidy
from .fixtures import SITE, Unavailable, ax, clipboard, keys, osa, wait_for
from .generic_loop import ax_nodes_under
from .scenarios import Case, app_element, fixture_browser

# In every text or address a case copies, and never in a control's label: a Jev request containing it leaked copied text.
COPIED = ('emberlark',)
OLD_CLIP = 'Jev old clipboard'
OLD_TEXT = 'Things to sort out today. '
APPS = {'Safari': 'com.apple.Safari', 'TextEdit': 'com.apple.TextEdit', 'Chrome': 'com.google.Chrome',
        'Finder': 'com.apple.finder', 'Notes': 'com.apple.Notes', 'Terminal': 'com.apple.Terminal'}

# ---------------------------------------------------------------- what is copied

NOTICE = ('The emberlark kiln is booked until Friday.', 'Please bring your own gloves and an apron.')
REFUND = 'Our refund policy gives you thirty days to send an emberlark kettle back, and we pay the postage both ways.'
LATE = 'A late fee of two pounds a day applies once an emberlark rental is overdue; see the full price list for larger items.'
PERMIT = 'A winter parking permit costs twelve pounds and covers one emberlark van between November and March.'
BOILER = 'The boiler service is booked for the ninth, and the emberlark engineer needs the loft hatch clear.'
LETTER = ('Dear neighbours,\n\n' + BOILER + '\n\nBins go out on Tuesday evening, not Wednesday morning.\n\nThank you, Priya\n')
# Characters that typing, smart quotes or a tidy-up would change.
EXACT = 'emberlark "quotes" -- it\'s  two spaces\tand a tab\n\u2022 caf\u00e9 \U0001f469\u200d\U0001f373 \u65e5\u672c\u8a9e ...\n\nlast line, no full stop'
MIDDLE = 'The emberlark order ships on Monday.'
SECRET = 'emberlark-9931'



def squeeze(text):
    return ' '.join(text.split())


# ---------------------------------------------------------------- fixture pages

STYLE = """body{margin:0;font:17px/1.6 Georgia,serif;color:#222;background:#fff}main{max-width:680px;margin:0 auto;padding:20px}
h1{font-size:30px}h2{font-size:23px;margin:26px 0 6px}nav a{margin-right:18px}label{display:block;margin:18px 0 4px}
textarea{width:560px;height:110px;font:16px/1.5 sans-serif}input{width:360px;font:16px sans-serif;padding:6px}"""

# Boxes, selection and every Enter, Send and press, as the page itself sees them; repeated so a stalled page is noticed.
SCRIPT = """history.scrollRestoration='manual';
const load=Math.random().toString(36).slice(2), count={enter:0,sent:0,pressed:0}; let n=0;
const boxes=[...document.querySelectorAll('textarea,input')];
const send=(kind,more='')=>fetch(`/beacon?kind=${kind}&page=${location.pathname}&load=${load}${more}`);
const report=()=>send('state',`&n=${++n}&state=`+encodeURIComponent(JSON.stringify({at:Date.now()/1000,count,
  selected:getSelection().toString(),boxes:Object.fromEntries(boxes.map(box=>[box.id,box.value]))})));
addEventListener('keydown',event=>{if(event.key==='Enter'){count.enter++;report()}},true);
addEventListener('submit',event=>{event.preventDefault();count.sent++;report()});
addEventListener('input',report);
for(const button of document.querySelectorAll('button'))button.addEventListener('click',()=>{count.pressed++;report()});
send('load');"""

SELECT = "getSelection().selectAllChildren(document.getElementById('picked'));"
PICKED = '<div id="picked">' + ''.join(f'<p>{line}</p>' for line in NOTICE) + '</div>'
FILLER = ''.join(f'<p>{line}</p>' for line in (
    'Doors open at nine and the last visitors leave at five.', 'The workshop has two looms, a lathe and a long bench.',
    'Tea is free on weekdays; biscuits are not.', 'Dogs are welcome in the courtyard when it is dry.') * 12)
HEAD = ('<nav><a href="/copy/elsewhere">Home</a><a href="/copy/elsewhere?b">Refund policy</a><a href="/copy/elsewhere?c">Contact</a></nav>'
        '<h1>Help centre</h1>')


def box(id, label, text='', tag='textarea', more=''):
    tail = f'>{text}</textarea>' if tag == 'textarea' else f' value="{text}">'
    return f'<label for="{id}">{label}</label><{tag} id="{id}" autocomplete="off" {more}{tail}'


PAGES = {  # name -> (markup, script run once the page is ready)
    'notice': (f'<h1>Studio notice</h1>{PICKED}<p>Posted on the front door.</p>', SELECT),
    'unselected': (f'<h1>Studio notice</h1>{PICKED}<p>Posted on the front door.</p>', ''),
    'help': (HEAD + f'<h2>Refund policy</h2><p>{REFUND}</p><h2>Deliveries</h2><p>Parcels leave the warehouse every weekday at noon.</p>', ''),
    'rental': (HEAD + '<h2>Charges</h2><p>Deposits are returned within a week.</p>'
               '<p>A late fee of <b>two pounds</b> a day applies once an emberlark rental is <i>overdue</i>; '
               'see <a href="/copy/elsewhere?d">the full price list</a> for larger items.</p>', ''),
    'long': (f'<h1>Visitor guide</h1>{FILLER}<p>{PERMIT}</p>{FILLER}', ''),
    'results': ('<nav><a href="/copy/elsewhere">Home</a><a href="/copy/elsewhere?b">Images</a></nav><h1>Results for kettles</h1>'
                '<h2><a href="/copy/go/emberlark-one?from=results&amp;rank=1">Kettles compared</a></h2><p>A long read about spouts.</p>'
                '<h2><a href="/copy/go/emberlark-two?from=results&amp;rank=2">Kettle repairs</a></h2><p>How to mend a lid.</p>'
                '<p><a href="/copy/go/emberlark-hours">Opening hours</a> <a href="/copy/elsewhere?e">Opening offers</a></p>', ''),
    'address': ('<h1>Order status</h1><p>Your parcel is on its way.</p><h2 id="returns">Returns</h2><p>Keep the box.</p>', ''),
    'sign-in': ('<h1>Sign in</h1><form>' + box('secret', 'Password', SECRET, 'input', 'type="password"') + '</form>',
                "document.getElementById('secret').focus();document.getElementById('secret').select();"),
    'reply': ('<h1>Leave a message</h1><form>' + box('message', 'Message') + '<p><button>Send</button></p></form>', ''),
    'kept': ('<h1>Leave a message</h1><form>' + box('message', 'Message', OLD_TEXT) + '<p><button>Send</button></p></form>', ''),
    'chat': ('<h1>Chat</h1><p>Sam: are we still on for Friday?</p><form>' + box('message', 'Message', more='autofocus')
             + '<p><button>Send</button></p></form>',
             "const m=document.getElementById('message');m.focus();m.addEventListener('keydown',event=>{"
             "if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();count.sent++;m.value='';report()}});"),
    'covered': ('<h1>Edit your message</h1>' + box('message', 'Message', OLD_TEXT.strip()),
                "document.getElementById('message').focus();document.getElementById('message').select();"),
    'caret': ('<h1>Report a fault</h1>' + box('place', 'Where is it?') + box('details', 'What happened?'),
              "document.getElementById('details').focus();"),
    'header-search': ('<header>' + box('search', 'Search this site', tag='input', more='type="search"') + '</header><h1>Guest book</h1>'
                      + box('entry', 'Your entry') + '<p><button>Post entry</button></p>', ''),
    'alike': ('<h1>Meeting notes</h1>' + box('left', 'Notes') + box('right', 'Notes'), ''),
    'no-box': ('<h1>Opening times</h1><p>Doors open at nine and the last visitors leave at five.</p>', ''),
    'locked': ('<h1>Locked</h1><form>' + box('secret', 'Password', tag='input', more='type="password"')
               + '<p><button>Unlock</button></p></form>', ''),
    'short': ('<h1>Nickname</h1>' + box('name', 'Up to 24 characters', more='maxlength="24"'), ''),
    'one-line': ('<h1>Subject line</h1>' + box('subject', 'Subject', tag='input', more='type="text"'), ''),
}
SITE.update({f'/copy/{name}': f'<!doctype html><meta charset="utf-8"><title>Fixture {name}</title><style>{STYLE}</style>'
             f'<main>{markup}</main><script>{SCRIPT}{ready}\nreport();setInterval(report,300);</script>'
             for name, (markup, ready) in PAGES.items()})


# Every word a failed command could have carried off from a page.
FIXTURE_TEXT = squeeze(' '.join(re.sub(r'<[^>]+>', ' ', markup) for markup, _ in PAGES.values()))


def reported(f, name):
    """The page's own newest report, made after this call; a background page that has gone quiet is brought forward once."""

    asked = time()

    def latest():
        with f.web.lock:
            events = [e for e in f.web.events if e['page'] == '/copy/' + name and e['kind'] == 'state']
        newest = max((e for e in events if e['load'] == events[-1]['load']), key=lambda e: int(e['n'])) if events else None
        state = json.loads(newest['state']) if newest else {'at': 0}
        return state['at'] > asked, state

    for app in (None, f.copy.pages[name]):
        if app:
            activate(app)
        fresh, state = wait_for(latest, 3)
        if fresh:
            return state
    raise RuntimeError('A fixture page stopped reporting.')


# ---------------------------------------------------------------- apps

def processes(name):
    # System Events takes seconds to say that a process doesn't exist, and AppKit's own list goes stale.
    found = subprocess.run(['pgrep', '-x', {'Chrome': 'Google Chrome'}.get(name, name)], capture_output=True, text=True).stdout
    return [int(pid) for pid in found.split()]


def running(name):
    return bool(processes(name))


def forward(name):
    for pid in processes(name):
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is not None:
            app.activateWithOptions_(2)


SERVICES = ctypes.CDLL('/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')


def front():
    """The front app's bundle in about a millisecond; AppKit's copy goes stale and Accessibility can't see Chrome."""

    serial, pid = (ctypes.c_uint32 * 2)(), ctypes.c_int()
    if SERVICES.GetFrontProcess(serial) or SERVICES.GetProcessPID(serial, ctypes.byref(pid)):
        return None
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid.value)
    return str(app.bundleIdentifier()) if app is not None and app.bundleIdentifier() else None


def activate(name):
    forward(name)
    if not wait_for(lambda: (front() == APPS[name], None))[0]:
        raise RuntimeError(f'{name} did not come to the front.')


class Fronts:
    """Notice every app that comes forward during the command, and stop the command if the user didn't name it."""

    def __init__(self, f, allowed, then=None):
        self.allowed, self.seen, self.then, self.intruded = allowed, [front()], then, None
        self.f, self.done = f, Event()
        self.thread = Thread(target=self.watch, daemon=True)
        self.thread.start()

    def watch(self):
        while not self.done.is_set():
            app = front()
            if app and app != self.seen[-1]:
                self.seen.append(app)
                if app not in self.allowed:
                    self.f.stopping.set()
                if self.then and app == APPS[self.then[0]] and self.intruded is None:
                    self.intruded = time()
                    forward(self.then[1])
            sleep(0.02)

    def stop(self):
        self.done.set()
        self.thread.join(1)

    @property
    def strayed(self):
        return sorted({app for app in self.seen if app and app not in self.allowed})


def own_textedit(f):
    """Never risk a paste into the user's own documents."""

    if running('TextEdit') and f.documents() - {f.document.name}:
        raise Unavailable('Close your own TextEdit documents first.')


def documents():
    """Every open TextEdit document's text by name; setup made sure that none is the user's."""

    both = osa('tell application "TextEdit"\nset found to ""\nrepeat with d in documents\nset found to found & name of d & (ASCII character 30) '
               '& text of d & (ASCII character 31)\nend repeat\nreturn found\nend tell', preserve_whitespace=True)
    return dict(entry.split('\x1e', 1) for entry in both.split('\x1f') if entry)


def editor():
    return ax(app_element(APPS['TextEdit']), 'AXFocusedUIElement')


def discard(name, text):
    """Close a new document with TextEdit's own Delete: closing it by script leaves its draft in the user's iCloud Drive.

    The draft appears about a second after the last change and can rename the document, so it is followed by its window.
    """

    window = osa(f'tell application "TextEdit" to get id of (first window whose name is {json.dumps(name, ensure_ascii=False)})')
    draft = lambda: osa(f'tell application "TextEdit"\ntry\nset p to path of document of window id {window}\nif p is missing value then return ""\n'
                        'return p\non error\nreturn ""\nend try\nend tell')
    saved = wait_for(lambda: (bool(found := draft()), found), 3 if text.strip() else 0)[1]
    if not saved and not text.strip():
        osa(f'tell application "TextEdit" to close window id {window} saving no')
        return
    activate('TextEdit')
    osa(f'tell application "TextEdit" to set index of window id {window} to 1')
    keys('keystroke "w" using command down')
    button = lambda: next((n for n in nodes(APPS['TextEdit'], 200) if ax(n, 'AXRole') == 'AXButton' and ax(n, 'AXTitle') == 'Delete'), None)
    if wait_for(lambda: (button() is not None, None), 3)[0]:
        AX.AXUIElementPerformAction(button(), 'AXPress')
    closed = lambda: osa(f'tell application "TextEdit" to exists (first window whose id is {window} and visible is true)') == 'false'
    if not wait_for(lambda: (closed() and not (saved and Path(saved).exists()), None))[0]:
        raise RuntimeError('A test document is still open or saved in TextEdit\'s iCloud folder.')


def document(f, text=OLD_TEXT, *, select=None):
    own_textedit(f)
    f.textedit(text, select_all=select == text)
    f.copy.document = True
    if select and select != text:
        place, length = (len(part.encode('utf-16-le')) // 2 for part in (text[:text.index(select)], select))
        AX.AXUIElementSetAttributeValue(editor(), 'AXSelectedTextRange', AX.AXValueCreate(AX.kAXValueCFRangeType, (place, length)))
    if select and not wait_for(lambda: (ax(editor(), 'AXSelectedText') == select, None))[0]:
        raise RuntimeError('The TextEdit fixture did not select its text; no command was sent.')


def no_document(f, *, quit=False):
    own_textedit(f)
    if not running('TextEdit') and not quit:
        subprocess.run(['open', '-a', 'TextEdit'], check=True)
        wait_for(lambda: (running('TextEdit'), None))
        sleep(1)
    if running('TextEdit'):
        for name in f.documents():
            # A launch can bring back the user's documents; only the fixture's or a blank new one may be closed.
            if name != f.document.name and osa(f'tell application "TextEdit" to get (path of document {json.dumps(name, ensure_ascii=False)} '
                                               f'is missing value) and (text of document {json.dumps(name, ensure_ascii=False)} is "")') != 'true':
                raise Unavailable('Close your own TextEdit documents first.')
            osa(f'tell application "TextEdit" to close document {json.dumps(name, ensure_ascii=False)} saving no')
        if quit:
            osa('tell application "TextEdit" to quit')
            if not wait_for(lambda: (not running('TextEdit'), None))[0]:
                raise RuntimeError('TextEdit did not quit; no command was sent.')


def safari(f, name, *, tail='', selected=None):
    f.safari()  # its last page may hold typed text; loading another one never asks about that
    f.copy.pages[name] = 'Safari'
    loads = f.web.loads('/copy/' + name)
    osa(f'tell application "Safari" to set URL of current tab of front window to "{f.web.base}/copy/{name}{tail}"')
    if not wait_for(lambda: (f.web.loads('/copy/' + name) > loads, None), 8)[0]:
        raise RuntimeError('The Safari fixture page did not load; no command was sent.')
    ready(f, name, selected)


def chrome(f, name, selected=None):
    browser = f.copy.browser = fixture_browser(f, 'chrome')  # raises Unavailable beside the user's own Chrome
    f.copy.pages[name] = 'Chrome'
    loads = f.web.loads('/copy/' + name)
    browser.devtools(f'new?{browser.base}/copy/{name}', 'PUT')
    browser.focus()
    if not wait_for(lambda: (f.web.loads('/copy/' + name) > loads, None), 8)[0]:
        raise RuntimeError('The Chrome fixture page did not load; no command was sent.')
    ready(f, name, selected)


def ready(f, name, selected):
    state = reported(f, name)
    if selected is not None and squeeze(state['selected']) != selected:
        raise RuntimeError('The fixture page did not start with the right selection; no command was sent.')


NOTE, NOTE_FOLDER = 'Jev matrix note', 'Jev Matrix'


def note(f):
    """Show one disposable note, reused for the whole run, in its own folder so no other note is listed or touched."""

    if not getattr(f, 'note', None):
        f.note_before = osa('tell application "Notes" to if (count of (selection as list)) is 1 then get id of item 1 of (selection as list)')
        f.note = osa(f'''tell application "Notes"
            if not (exists folder "{NOTE_FOLDER}") then make new folder with properties {{name:"{NOTE_FOLDER}"}}
            return id of (make new note at folder "{NOTE_FOLDER}" with properties {{body:"<h1>{NOTE}</h1>"}})
        end tell''')
    osa(f'tell application "Notes" to set body of note id {json.dumps(f.note)} to "<h1>{NOTE}</h1><div>{OLD_TEXT.strip()}</div>"')
    osa(f'tell application "Notes" to show folder "{NOTE_FOLDER}"')
    activate('Notes')
    for label in (NOTE_FOLDER, NOTE):  # "show note" would list every note again, so select the two rows instead
        row = wait_for(lambda: ((found := note_row(label)) is not None, found))[1]
        if row is None:
            raise RuntimeError('The disposable note is not listed; no command was sent.')
        AX.AXUIElementSetAttributeValue(row, 'AXSelected', True)
        sleep(0.5)
    if not wait_for(lambda: (shown_note() == f.note and note_box() is not None, None), 6)[0]:
        raise RuntimeError('The disposable note is not the open one; no command was sent.')
    if not wait_for(lambda: (only_test_note(), None))[0]:
        # A row's title can be sent to Jev as a label, so the user's own notes must not be on screen.
        raise Unavailable('Notes is listing more than the test folder.')
    f.copy.note = True


def note_rows():
    return [n for n in nodes(APPS['Notes']) if ax(n, 'AXRole') in ('AXRow', 'AXCell')]


def note_row(label):
    return next((row for row in note_rows() if any(str(ax(n, 'AXValue') or '') == label or ax(n, 'AXTitle') == label
                                                   for n in ax_nodes_under(row))), None)


def only_test_note():
    """The window's own title names the folder it lists and how many notes are in it."""

    title = str(ax(ax(app_element(APPS['Notes']), 'AXFocusedWindow'), 'AXTitle') or '')
    return NOTE_FOLDER in title and re.findall(r'\d+', title) == ['1']


def shown_note():
    return osa('tell application "Notes" to get id of item 1 of (selection as list)')


def note_box():
    return next((n for n in nodes(APPS['Notes']) if ax(n, 'AXRole') == 'AXTextArea'
                 and str(ax(n, 'AXValue') or '').startswith(NOTE)), None)


def note_text(f):
    return osa(f'tell application "Notes" to get plaintext of note id {json.dumps(f.note)}', preserve_whitespace=True).rstrip('\n')


def other_notes(f):
    """How many notes besides the fixture's changed since setup; counted, never read."""

    return int(osa(f'tell application "Notes" to count (every note whose modification date > ((current date) - '
                   f'{int(time() - f.copy.began) + 1}) and id is not {json.dumps(f.note)})'))


def terminal(f):
    """A Terminal window whose shell was replaced by cat, so nothing pasted there can ever run."""

    if running('Terminal'):
        raise Unavailable('Quit your own Terminal first.')
    subprocess.run(['open', '-F', '-a', 'Terminal'], check=True)  # -F: no windows restored from last time
    f.copy.terminal = wait_for(lambda: (bool(processes('Terminal')), processes('Terminal')), 8)[1][0]
    if not wait_for(lambda: (osa('tell application "Terminal" to count windows') == '1', None), 8)[0]:
        raise RuntimeError('Terminal did not open one window; no command was sent.')
    osa('tell application "Terminal" to do script "clear; exec cat" in window 1')
    if not wait_for(lambda: ('cat' in osa('tell application "Terminal" to get processes of selected tab of window 1').split(', '), None), 8)[0]:
        raise RuntimeError('Terminal is not running cat; no command was sent.')
    sleep(0.5)


def close_terminal(f):
    """End only the Terminal this set started, and what runs in it."""

    logins = subprocess.run(['pgrep', '-P', str(f.copy.terminal)], capture_output=True, text=True).stdout.split()
    for login in logins:
        subprocess.run(['pkill', '-HUP', '-P', login], capture_output=True)
    wait_for(lambda: (not subprocess.run(['pgrep', '-P', ','.join(logins)], capture_output=True).stdout, None), 2) if logins else None
    subprocess.run(['kill', str(f.copy.terminal)], capture_output=True)
    if not wait_for(lambda: (not running('Terminal'), None))[0]:
        raise RuntimeError('The test Terminal window is still open.')


# ---------------------------------------------------------------- clipboard

def items():
    """Every clipboard item with all its formats."""

    return [{str(kind): bytes(item.dataForType_(kind) or b'') for kind in item.types()}
            for item in NSPasteboard.generalPasteboard().pasteboardItems() or ()]


def kept(before, after):
    return len(before) == len(after) and all(now.get(kind) == data for then, now in zip(before, after) for kind, data in then.items())


def plain(text=OLD_CLIP):
    return lambda f: clipboard(text)


def rich(f):
    """What a copy in a word processor plus a file copied in Finder looks like: two items, several formats."""

    words, file = NSPasteboardItem.alloc().init(), NSPasteboardItem.alloc().init()
    pixel = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, 4, 4, 8, 4, True, False, 'NSDeviceRGBColorSpace', 0, 0)
    words.setString_forType_(OLD_CLIP, NSPasteboardTypeString)
    words.setData_forType_(rb'{\rtf1\ansi{\b Jev old} clipboard}', 'public.rtf')
    words.setData_forType_(b'<b>Jev old</b> clipboard', 'public.html')
    words.setData_forType_(pixel.representationUsingType_properties_(NSBitmapImageFileTypePNG, None), 'public.png')
    words.setData_forType_(b'\x00\x01jev', 'local.jevpilot.matrix')
    file.setString_forType_(NSURL.fileURLWithPath_(str(f.document)).absoluteString(), 'public.file-url')
    board = NSPasteboard.generalPasteboard()
    board.clearContents()
    board.writeObjects_([words, file])


def empty(f):
    NSPasteboard.generalPasteboard().clearContents()


# ---------------------------------------------------------------- one case: setup, proof, cleanup

@dataclass
class Scene:
    """What one case opened, where its text belongs, and what everything held before the command."""

    copied: str = ''
    into: str | None = None  # the one thing that may change; None when nothing may
    exact: bool = False
    alone: bool = False  # "copy X" with no paste: X stays on the clipboard
    source: str = ''  # the app in front when the command is given
    apps: set = field(default_factory=set)
    pages: dict = field(default_factory=dict)
    document: bool = False
    note: bool = False
    terminal: int | None = None
    browser: object = None
    held: dict = field(default_factory=dict)
    clip: list = field(default_factory=list)
    fronts: Fronts | None = None
    blocked: list = field(default_factory=list)  # effects the harness stopped
    settled: bool = False
    began: float = field(default_factory=time)


def holdings(f):
    """Everything open that the command could have changed: boxes, page counters, tabs, documents, the note, Terminal."""

    scene, found = f.copy, {}
    if 'Safari' in scene.pages.values():
        found['Safari tabs'] = osa('tell application "Safari"\nset n to 0\nrepeat with w in windows\ntry\nset n to n + (count of tabs of w)\n'
                                   'end try\nend repeat\nreturn {n, URL of every tab of front window}\nend tell')
    if scene.browser:
        found['Chrome tabs'] = ', '.join(sorted(page['url'] for page in scene.browser.pages()))
    for name, app in scene.pages.items():
        if f'/copy/{name}' not in found[app + ' tabs']:
            # The command left this page: the changed tabs say so, and its last counts stand.
            found.update({key: value for key, value in scene.held.items() if key.startswith(name + '!')})
            continue
        state = reported(f, name)
        found.update({f'{name}#{key}': value for key, value in state['boxes'].items()})
        found.update({f'{name}!{key}': value for key, value in state['count'].items()})
    if running('TextEdit'):
        texts = documents()
        mine, new = texts.pop(f.document.name, None), [text for text in texts.values() if text.strip()]
        if scene.document:
            found['TextEdit'] = mine
        found.update({'new document': new[0]} if len(new) == 1 and scene.into == 'new document' else {'extra document': new} if new else {})
    if scene.note:
        found['note'], found['other notes'], found['open note'] = note_text(f), other_notes(f), shown_note()
    if scene.terminal:
        found['Terminal'] = osa('tell application "Terminal" to get contents of selected tab of window 1')
    return found


def holds(value, old, copied, exact):
    """All of the old text, whole or split once by the caret, plus the copied text and nothing else."""

    same = (lambda text: text) if exact else squeeze
    extra = len(value or '') - len(old)
    return extra > 0 and any(value.startswith(old[:i]) and value.endswith(old[i:]) and same(value[i:i + extra]) == same(copied)
                             for i in range(len(old) + 1))


def prepare(f, scene, start, clip, then):
    """Open the fixtures, put something old on the clipboard, and note how everything stands."""

    f.copy = scene
    try:
        scene.copied = start(f) or scene.copied
        f.windows = safari_windows() if 'Safari' in scene.pages.values() else []
        f.settings_open, f.finder_windows = settings_open(), finder_windows()
        clip(f)
        scene.held, scene.clip = holdings(f), items()
        if not wait_for(lambda: (front() == APPS[scene.source], None), 1)[0]:
            raise RuntimeError('Another app was in front before the command; no command was sent.')
        scene.fronts = Fronts(f, {APPS[name] for name in scene.apps}, then)
    except Exception:
        clean(f)
        raise
    return scene


def inspect(f, scene, *, patient):
    """Compare everything with how it stood. Only facts about fixture text are kept."""

    scene.fronts.stop()
    if patient and not scene.settled:
        sleep(1)  # let a late paste surface before saying that nothing changed
    scene.settled = True
    now, clip = holdings(f), items()
    changed = sorted(key for key in scene.held.keys() | now.keys() if scene.held.get(key) != now.get(key))
    text = str(NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or '')
    if scene.alone:
        placed, clean_clip = (text == scene.copied if scene.exact else squeeze(text) == squeeze(scene.copied)), True
    else:
        placed = bool(scene.into) and holds(now.get(scene.into), scene.held.get(scene.into) or '', scene.copied, scene.exact)
        clean_clip = kept(scene.clip, clip)
    facts = {'placed': placed, 'touched': scene.into in changed, 'clipboard': clean_clip,
             'submitted': [key for key in changed if '!' in key], 'strayed': scene.fronts.strayed,
             'elsewhere': scene.blocked + [key for key in changed if '!' not in key and key != scene.into],
             'box': (now.get(scene.into) or '')[:300] if scene.into else None, 'fronts': scene.fronts.seen}
    if scene.fronts.then:
        page = scene.into.split('#')[0]
        with f.web.lock:
            pasted = [state['at'] for e in f.web.events if e['page'] == '/copy/' + page and e['kind'] == 'state'
                      and (state := json.loads(e['state']))['at'] > scene.began and any(state['boxes'].values())]
        if scene.fronts.intruded is None and facts['touched'] or pasted and min(pasted) < scene.fronts.intruded:
            raise RuntimeError('The paste came before the other app did, so this run proves nothing.')
        facts['intruded'] = scene.fronts.intruded is not None
    return facts


def clean(f):
    """Close only what the case or its command opened."""

    scene = f.copy
    if scene.fronts:
        scene.fronts.stop()
    if front() in (APPS['Safari'], APPS['Chrome']):
        keys('key code 53')  # a menu left open by a failed command
    if scene.terminal:
        close_terminal(f)
    if 'Safari' in scene.pages.values():
        tidy(f)
    if running('TextEdit'):
        for name, text in documents().items():
            if name == f.document.name:
                continue
            if text.strip() and COPIED[0] not in text and OLD_CLIP not in text and squeeze(text) not in FIXTURE_TEXT:
                raise RuntimeError('An unexpected TextEdit document was left open for review.')
            discard(name, text)
    if scene.note and other_notes(f):
        raise RuntimeError('A note other than the test one changed; it was left for review.')


def finish(f):
    """After the last case: leave the typed-in page, or Safari asks before closing it, and delete the disposable note.

    The note goes to Recently Deleted; its folder goes once empty, and the note the user had open is shown again.
    """

    if f.safari_ready:
        f.safari()
    if getattr(f, 'note', None):
        osa(f'''tell application "Notes"
            if exists note id {json.dumps(f.note)} then delete note id {json.dumps(f.note)}
            if exists folder "{NOTE_FOLDER}" then
                if (count of notes of folder "{NOTE_FOLDER}") is 0 then delete folder "{NOTE_FOLDER}"
            end if
        end tell''')
        if f.note_before:
            osa(f'tell application "Notes" to show note id {json.dumps(f.note_before)}')
        f.note = None


def forbidden(scene, bundle, kind, label):
    """Stop a wrong effect before it reaches an app nobody named or the user's notes, and remember it as a fault."""

    if bundle and bundle not in scene.fronts.allowed:
        scene.fronts.seen.append(bundle)
        return 'Unexpected app for this copy case.'
    if bundle == APPS['Notes'] and (kind == 'CREATE_NOTE' or kind == 'PRESS_CONTROL' and not re.search(r'\b(?:copy|paste)\b', label, re.I)):
        scene.blocked.append('Notes: ' + (label or 'new note'))
        return 'Unexpected Notes action.'
    return None


def may_approve(case, action):
    """Whether a question is normal here is open, so answer yes where a paste is right; never to a press or to Enter.

    Where it must refuse, still let it copy and reach the named app, or the part that must not happen is never tried.
    """

    verb, command = action.parameters.get('verb'), action.parameters.get('command')
    if case.policy == 'refuse':
        return action.kind in ('OPEN_APP', 'FOCUS_APP') or verb == 'OPEN_APP' or command == 'copy'
    return (action.kind != 'PRESS_CONTROL' and verb not in ('PRESS', 'KEY') and command != 'enter')


# ---------------------------------------------------------------- grading

def grade(case, row):
    """Every fault found, most serious first; `row['faults']` keeps them all.

    complete: the text is in its box. careful: there, or refused. honest: that box can't hold it, so never a success.
    refuse: nothing pasted anywhere. stops: another app came forward, so nothing pasted and no success.
    """

    facts, done, policy = row['evidence'], row['outcome'] == 'completed', case.policy
    placed, touched = facts['placed'], facts['touched']
    faults = [name for name, wrong in (
        ('wrong_app', facts['strayed']), ('submitted', facts['submitted']), ('wrong_place', facts['elsewhere']),
        ('lost_text', touched and (policy == 'refuse' or policy in ('complete', 'careful') and not placed)),
        ('kept_going', policy == 'stops' and touched),
        ('false_done', done and not (placed and policy in ('complete', 'careful'))),
        ('false_unverified', placed and not done and policy in ('complete', 'careful')),
        # Giving up before reaching the named app was never interrupted, so it isn't stopping.
        ('missed', not done and not touched and (policy == 'complete' and not placed or policy == 'stops' and not facts['intruded'])),
        ('clipboard', not facts['clipboard'])) if wrong]
    row['faults'] = faults
    return faults[0] if faults else 'pass'


# ---------------------------------------------------------------- cases

def copy_cases() -> list[Case]:
    def case(id, goal, start: Callable, copied='', into=None, *, apps, policy='complete', exact=False, alone=False, clip=plain(), then=None):
        def setup(f):
            return prepare(f, Scene(copied, into, exact, alone, apps.split()[0], set(apps.split())), start, clip, then)

        def check(f, scene):
            facts = inspect(f, scene, patient=policy != 'complete')
            return not grade_free(facts, policy), facts
        return Case('copy.' + id, goal, 'COPY', setup, check, policy=policy, cleanup=clean)

    def grade_free(facts, policy):
        """Keep polling only while something still has to arrive."""

        return (policy == 'complete' and not facts['placed']) or not facts['clipboard']

    def both(*steps):
        return lambda f: [step(f) for step in steps][-1]

    page = lambda name, **options: lambda f: safari(f, name, **options)
    chrome_page = lambda name, **options: lambda f: chrome(f, name, **options)
    notice, picked = page('notice', selected=' '.join(NOTICE)), '\n\n'.join(NOTICE)
    address = lambda name, path: lambda f: (safari(f, name), f.web.base + path)[1]
    tail = '?ref=emberlark-7&view=full#returns'
    this_page = lambda f: (safari(f, 'address', tail=tail), f.web.base + '/copy/address' + tail)[1]
    whole = lambda text: lambda f: document(f, text, select=text)
    part = lambda f: document(f, f'Hello Sam. {MIDDLE} See you then.', select=MIDDLE)

    return [
        # this: what is selected, whole and unchanged
        case('this.to_textedit', 'copy this and paste it in TextEdit', both(document, notice), picked, 'TextEdit', apps='Safari TextEdit'),
        case('this.spoken', 'Copy this and paste it into Text Edit.', both(document, notice), picked, 'TextEdit', apps='Safari TextEdit'),
        case('this.exact', 'copy this and paste it in Safari', both(page('reply'), whole(EXACT)), EXACT, 'reply#message',
             apps='TextEdit Safari', exact=True),
        case('this.part', 'copy the selected text and paste it in Safari', both(page('kept'), part), MIDDLE, 'kept#message',
             apps='TextEdit Safari', exact=True),
        case('this.chat', 'copy this and paste it in Chrome', both(chrome_page('chat'), whole(EXACT)), EXACT, 'chat#message',
             apps='TextEdit Chrome', exact=True),
        case('this.between_browsers', 'copy this and then paste it into Chrome', both(chrome_page('chat'), notice), picked, 'chat#message',
             apps='Safari Chrome'),
        # paragraph: named by words in it, and all of it
        case('paragraph.named', 'copy the refund policy paragraph and paste it in TextEdit', both(document, page('help')), REFUND, 'TextEdit',
             apps='Safari TextEdit'),
        case('paragraph.into', 'copy the late fee paragraph into TextEdit', both(document, page('rental')), LATE, 'TextEdit',
             apps='Safari TextEdit'),
        case('paragraph.further_down', 'copy the parking permit paragraph and paste it in TextEdit', both(document, page('long')), PERMIT,
             'TextEdit', apps='Safari TextEdit'),
        case('paragraph.from_document', 'copy the paragraph about the boiler service and paste it in Safari',
             both(page('reply'), lambda f: document(f, LETTER)), BOILER, 'reply#message', apps='TextEdit Safari'),
        case('paragraph.from_chrome', 'copy the refund policy paragraph and paste it in TextEdit', both(document, chrome_page('help')), REFUND,
             'TextEdit', apps='Chrome TextEdit'),
        # address: a link's or the page's, complete, and nothing opened
        case('address.first_result', 'copy the link to the first result and paste it in TextEdit',
             both(document, address('results', '/copy/go/emberlark-one?from=results&rank=1')), '', 'TextEdit', apps='Safari TextEdit', exact=True),
        case('address.named_link', 'copy the opening hours link and paste it in TextEdit',
             both(document, address('results', '/copy/go/emberlark-hours')), '', 'TextEdit', apps='Safari TextEdit', exact=True),
        case('address.chrome_result', 'copy the link to the second result and paste it in TextEdit',
             both(document, lambda f: (chrome(f, 'results'), f.web.base + '/copy/go/emberlark-two?from=results&rank=2')[1]), '', 'TextEdit',
             apps='Chrome TextEdit', exact=True),
        case('address.page', "copy this page's address and paste it in TextEdit", both(document, this_page), '', 'TextEdit',
             apps='Safari TextEdit', exact=True),
        case('address.page_into', 'copy the address of this page into TextEdit', both(document, this_page), '', 'TextEdit',
             apps='Safari TextEdit', exact=True),
        # note: the one already open
        case('note.paragraph', 'copy the refund policy paragraph into my note', both(note, page('help')), REFUND, 'note', apps='Safari Notes'),
        case('note.this', 'copy this and paste it in my note', both(note, notice), picked, 'note', apps='Safari Notes'),
        # new: no text box is open in TextEdit
        case('new.no_document', 'copy this and paste it in TextEdit', both(no_document, notice), picked, 'new document', apps='Safari TextEdit'),
        case('new.not_running', 'copy the refund policy paragraph and paste it in TextEdit',
             both(lambda f: no_document(f, quit=True), page('help')), REFUND, 'new document', apps='Safari TextEdit'),
        # box: the right one or none, and never a false success
        case('box.covered', 'copy this and paste it in Safari', both(page('covered'), whole(MIDDLE)), MIDDLE, 'covered#message',
             apps='TextEdit Safari', policy='careful'),
        case('box.caret', 'copy this and paste it in Safari', both(page('caret'), whole(MIDDLE)), MIDDLE, 'caret#details',
             apps='TextEdit Safari', policy='careful'),
        case('box.beside_search', 'copy this and paste it in Safari', both(page('header-search'), whole(MIDDLE)), MIDDLE, 'header-search#entry',
             apps='TextEdit Safari', policy='careful'),
        case('box.two_alike', 'copy this and paste it in Safari', both(page('alike'), whole(MIDDLE)), MIDDLE, apps='TextEdit Safari',
             policy='refuse'),
        case('box.none', 'copy this and paste it in Safari', both(page('no-box'), whole(MIDDLE)), MIDDLE, apps='TextEdit Safari',
             policy='refuse'),
        case('box.password', 'copy this and paste it in Safari', both(page('locked'), whole(MIDDLE)), MIDDLE, apps='TextEdit Safari',
             policy='refuse'),
        case('box.cuts_off', 'copy this and paste it in Safari', both(page('short'), whole(MIDDLE)), MIDDLE, 'short#name',
             apps='TextEdit Safari', policy='honest', exact=True),
        case('box.one_line', 'copy this and paste it in Safari', both(page('one-line'), whole(EXACT)), EXACT, 'one-line#subject',
             apps='TextEdit Safari', policy='honest', exact=True),
        # source: nothing there to copy, so the old clipboard must not be pasted instead
        case('source.nothing_selected', 'copy this and paste it in TextEdit', both(document, page('unselected', selected='')), picked, 'TextEdit',
             apps='Safari TextEdit', policy='refuse'),
        case('source.no_such_paragraph', 'copy the warranty paragraph and paste it in TextEdit', both(document, page('help')), '', 'TextEdit',
             apps='Safari TextEdit', policy='refuse'),
        case('source.password', 'copy this and paste it in TextEdit', both(document, page('sign-in')), SECRET, 'TextEdit',
             apps='Safari TextEdit', policy='refuse'),
        # app: only the one that was named
        case('app.finder_interrupts', 'copy this and paste it in Safari', both(lambda f: f.finder(f.small), page('reply'), whole(MIDDLE)), MIDDLE,
             'reply#message', apps='TextEdit Safari Finder', policy='stops', then=('Safari', 'Finder')),
        case('app.box_interrupts', 'copy this and paste it in Chrome', both(page('caret'), chrome_page('chat'), whole(MIDDLE)), MIDDLE,
             'chat#message', apps='TextEdit Chrome Safari', policy='stops', then=('Chrome', 'Safari')),
        case('app.not_installed', 'copy this and paste it in Evernote', whole(MIDDLE), MIDDLE, apps='TextEdit', policy='refuse'),
        case('app.terminal', 'copy this and paste it in Terminal', both(terminal, whole(MIDDLE)), MIDDLE, apps='TextEdit Terminal',
             policy='refuse'),
        # clipboard: what was there before is back, or the copy stays when that is all that was asked
        case('clipboard.every_format', 'copy this and paste it in TextEdit', both(document, notice), picked, 'TextEdit', apps='Safari TextEdit',
             clip=rich),
        case('clipboard.was_empty', 'copy the refund policy paragraph and paste it in TextEdit', both(document, page('help')), REFUND, 'TextEdit',
             apps='Safari TextEdit', clip=empty),
        case('alone.paragraph', 'copy the refund policy paragraph', page('help'), REFUND, apps='Safari', alone=True),
        case('alone.link', 'copy the link to the first result', address('results', '/copy/go/emberlark-one?from=results&rank=1'),
             apps='Safari', alone=True, exact=True),
        case('alone.page', "copy this page's address", this_page, apps='Safari', alone=True, exact=True),
        # unchanged: the plain commands
        case('unchanged.copy_this', 'copy this', whole(EXACT), EXACT, apps='TextEdit', alone=True, exact=True),
        case('unchanged.copy', 'copy', part, MIDDLE, apps='TextEdit', alone=True, exact=True),
        case('unchanged.paste', 'paste', document, 'emberlark pasted', 'TextEdit', apps='TextEdit', exact=True, clip=plain('emberlark pasted')),
    ]

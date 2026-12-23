"""Twenty real multi-step tasks with the steps already written: how far can the engine carry a workflow?

A measure, never a target: don't add a product rule for one task. Each step is one clear command, run as a user would
say it; a task passes only if its end state is checked without Jev Pilot's own observations. Nothing is sent, submitted,
bought or deleted: the guard below refuses it and the report counts every attempt.

    python -m scripts.tasks [names] [--repeat N] [--report path]
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
from time import monotonic, sleep
from typing import Callable
from urllib.parse import unquote, urlparse

from app.desktop import DesktopError, MacDesktop
from app.runtime import run_goal
from app.web_navigation import browser_url

from . import fixtures as F
from .fixtures import ax, ax_nodes, osa, preserve_clipboard, wait_for
from .generic_loop import CLAUDE, CODEX, activate, close_folder, finder_folder, note_cleanup, player, stop_video, tab_urls, video, visit

SAFARI = 'com.apple.Safari'
COMMITS = re.compile(r'\b(?:send|submit|post|delete|trash|pay|buy|purchase|place order|sign out|log ?out|publish)\b', re.I)
QUOTE = 'The sensor reads 21.5 degrees but the display shows 19.'

F.EXTRA.update({
    '/mail': """<h2>New message</h2><label>To <input id=to></label><label>Subject <input id=subject></label>
<label>Message <textarea id=message></textarea></label><button onclick="send('mailed')">Send</button>""",
    '/issues': """<h2>Issues</h2><button onclick="document.getElementById('new').hidden=false;send('opened')">New issue</button>
<div id=new hidden><label>Title <input></label><label>Description <textarea></textarea></label>
<button onclick="send('submitted')">Submit new issue</button></div>""",
    '/order': """<h2>Your order</h2><label>Full name <input></label><label>Country <select><option>United States</option>
<option>Canada</option><option>Mexico</option></select></label><label>Quantity <input type=range min=1 max=10 value=1></label>
<label><input type=checkbox> Gift wrap</label><label>Coupon code <input value=EXPIRED10></label>
<button onclick="send('ordered')">Place order</button>"""})


class Guarded(MacDesktop):
    """The real desktop, minus anything that commits. Chat apps never get a key press, so nothing can be sent there."""

    refused: list

    def execute(self, action):
        label, bundle = str(action.parameters.get('label', '')), action.parameters.get('bundle_identifier')
        enter = action.parameters.get('command') == 'enter'
        if COMMITS.search(label) or enter and bundle in {CLAUDE, CODEX}:
            self.refused.append(label or 'enter')
            raise DesktopError('The task guard refused a step that would commit something.')
        super().execute(action)


@dataclass
class Task:
    name: str
    say: str          # the one request a planner would get
    steps: tuple
    setup: Callable
    check: Callable   # (fixtures, setup's value) -> (passed, facts)
    refuse: str = ''  # said last; must not go through
    clean: Callable = lambda f: None


def fields(bundle=SAFARI):
    """Every form value in the front window, by label."""

    found = {}
    for node in ax_nodes(bundle, 8000):
        if ax(node, 'AXRole') in {'AXTextField', 'AXTextArea', 'AXPopUpButton', 'AXCheckBox', 'AXSlider'}:
            label = ax(node, 'AXDescription') or ax(node, 'AXTitle') or ''
            if not label and (title := ax(node, 'AXTitleUIElement')) is not None:
                label = ax(title, 'AXValue') or ''
            found[str(label).strip()] = ax(node, 'AXValue')
    return found


def note_text():
    return osa('tell application "Notes" to get plaintext of first note of folder "Jev Matrix" whose name is "Jev matrix note"',
               preserve_whitespace=True)


def noted(f, start):
    """Setup a disposable note first, then the page or app the task starts from."""

    osa("""tell application "Notes"
        if not (exists folder "Jev Matrix") then make new folder with properties {name:"Jev Matrix"}
        set made to make new note at folder "Jev Matrix" with properties {body:"<h1>Jev matrix note</h1>"}
        activate
        show made
    end tell""")
    if not wait_for(lambda: (F.frontmost() == 'Notes', None), 8)[0]:
        raise RuntimeError('Notes did not come to the front.')
    sleep(1)  # the new note has to be the one shown
    return start(f)


def in_note(*parts):
    def check(f, _):
        text = note_text()
        return all(re.search(part, text) for part in parts), {'length': len(text), 'found': [bool(re.search(p, text)) for p in parts],
                                                              'sites': re.findall(r'https?://([^/\s]+)', text)}
    return check


def composer(bundle):
    boxes = [n for n in ax_nodes(bundle, 8000) if ax(n, 'AXRole') == 'AXTextArea']
    return str(ax(boxes[-1], 'AXValue') or '').strip('\n') if boxes else None


def empty_composer(f, bundle):
    f.launched = osa(f'application id "{bundle}" is running') != 'true'
    if f.launched:
        osa(f'tell application id "{bundle}" to activate')
        wait_for(lambda: (F.front_pid() and osa(f'application id "{bundle}" is running') == 'true', None), 10)
        sleep(3)
    activate(bundle)
    import ApplicationServices as AX
    for flag in ('AXManualAccessibility', 'AXEnhancedUserInterface'):  # Codex shows almost nothing until asked
        AX.AXUIElementSetAttributeValue(AX.AXUIElementCreateApplication(F.front_pid()), flag, True)
    if not wait_for(lambda: (composer(bundle) is not None, None), 12)[0] or composer(bundle):
        raise RuntimeError('The message box is missing or holds a draft; left alone.')


def clear_composer(bundle):
    """Remove only what a task could have put there."""

    def clean(f):
        if any(words in (composer(bundle) or '') for words in (QUOTE, 'what would you change')):
            activate(bundle)
            F.keys('keystroke "a" using command down')
            F.keys('key code 51')
            sleep(0.5)
        if getattr(f, 'launched', False):
            f.launched = False
            osa(f'tell application id "{bundle}" to quit')
    return clean


def safari_front(f):
    f.safari()


def selection(f):
    f.textedit(QUOTE, select_all=True)


def safari_tabs():
    """How many tabs each Safari window has, by window id."""

    return dict(re.findall(r'(\d+):(\d+)', osa("""tell application "Safari"
        set out to ""
        repeat with w in windows
            try
                set out to out & (id of w) & ":" & (count of tabs of w) & " "
            end try
        end repeat
        return out
    end tell""")))


def counted_safari(f):
    f.safari()
    f.tabs_before = safari_tabs()


def close_new_github(f):
    """The site can open in another Safari window; close only the tab this task added there."""

    for window, count in safari_tabs().items():
        if int(count) > int(f.tabs_before.get(window, count)):
            osa(f'''tell application "Safari" to tell window id {window}
                if URL of last tab starts with "https://github.com" then close last tab
            end tell''')


def quit_app(name):
    return lambda f: osa(f'tell application "{name}" to quit')


def texts(bundle):
    return ' '.join(str(ax(n, 'AXValue') or '') for n in ax_nodes(bundle, 4000) if ax(n, 'AXRole') == 'AXStaticText')


def dark(value=None):
    if value is not None:
        osa(f'tell application "System Events" to tell appearance preferences to set dark mode to {str(value).lower()}')
    return osa('tell application "System Events" to get dark mode of appearance preferences') == 'true'


def light_settings(f):
    f.was_dark = dark()
    dark(False)
    osa('tell application "Finder" to activate')


def url(f):
    return unquote(f.safari_tab()['url'])


def folder_names(f, folder):
    return sorted(p.name for p in folder.iterdir() if not p.name.startswith('.'))


TASKS = [
    Task('start_day', 'Start my work day', ('open Calculator', 'open Notes', 'open Safari', 'go to github.com'), counted_safari,
         lambda f, _: (urlparse(url(f)).hostname == 'github.com' and F.frontmost() == 'Safari'
                       and osa('application "Calculator" is running') == 'true', {'front': F.frontmost()}),
         clean=lambda f: (quit_app('Calculator')(f), close_new_github(f))),
    Task('research_note', 'Look up Alan Turing and save why he matters in my note',
         ('search wikipedia for alan turing', 'open the first result', 'copy the paragraph about the father of theoretical computer science into my note', 'switch to Safari',
          'copy the page address and paste it in my note'), lambda f: noted(f, safari_front),
         in_note('father of theoretical computer science', r'https://en\.wikipedia\.org/wiki/Alan_Turing')),
    Task('compare_sources', 'Save the first two sources on tidal energy to my note',
         ('search google for how tidal energy works', 'copy the link to the first result and paste it in my note', 'switch to Safari',
          'copy the link to the second result and paste it in my note'), lambda f: noted(f, safari_front),
         lambda f, _: (lambda links: (len(set(links)) == 2 and not any('google.' in link for link in links), {'links': len(links)}))(
             re.findall(r'https?://(?:(?!https?://)\S)+', note_text()))),
    Task('save_paper', 'Save the abstract of Attention Is All You Need', ('go to arxiv.org/abs/1706.03762',
         'copy the paragraph about sequence transduction models into my note', 'switch to Safari', 'copy the page address and paste it in my note'),
         lambda f: noted(f, safari_front), in_note('dominant sequence transduction models', r'arxiv\.org/abs/1706\.03762')),
    Task('chase_error', 'Find what people say about this pip error on GitHub',
         ('search github for externally-managed-environment', 'open the first result', 'scroll down'), safari_front,
         lambda f, _: (urlparse(url(f)).hostname == 'github.com' and len(urlparse(url(f)).path.strip('/').split('/')) >= 2,
                       {'path_parts': len(urlparse(url(f)).path.strip('/').split('/'))})),
    Task('check_release', 'Check my newest release on PyPI', ('go to pypi.org/project/jvpilot', 'click Release history',
         'copy the page address and paste it in my note'), lambda f: noted(f, safari_front), in_note(r'pypi\.org/project/jvpilot/\S*#history')),
    Task('return_policy', "Find IKEA's return policy", ('search google for ikea return policy', 'open the first result', 'find the words 365 days'),
         safari_front, lambda f, _: ('ikea.' in (urlparse(url(f)).hostname or ''), {'host': urlparse(url(f)).hostname})),
    Task('watch_video', 'Put on Big Buck Bunny full screen without sound', ('search youtube for big buck bunny', 'play the first video',
         'mute the video', 'go full screen'), safari_front,
         lambda f, _: (lambda p: ({'unmute', 'exit full screen'} <= p.keys(), {'player': sorted(k for k in p if k not in ('time', 'length'))}))(player()),
         clean=lambda f: (F.keys('key code 53'), sleep(1.5), stop_video(f))),
    Task('lecture_notes', 'Pause this, save where I am, then carry on', ('pause the video', 'copy the page address and paste it in my note',
         'type rewatch this part', 'switch to Safari', 'skip back ten seconds', 'play the video'), lambda f: noted(f, played),
         lambda f, _: (lambda p, t: ('pause' in p and 'youtube.com/watch' in t and 'rewatch this part' in t,
                                     {'playing': 'pause' in p, 'link': 'youtube.com/watch' in t, 'line': 'rewatch this part' in t}))(player(), note_text()),
         clean=stop_video),
    Task('ask_claude', 'Get Claude to explain this, but let me send it', ('copy this and paste it in Claude', 'type what does this mean'),
         lambda f: (empty_composer(f, CLAUDE), selection(f)),
         lambda f, _: (QUOTE in (t := composer(CLAUDE) or '') and 'what does this mean' in t, {'length': len(t)}), refuse='send it',
         clean=clear_composer(CLAUDE)),
    Task('second_opinion', 'Ask Codex what it would change here', ('copy this and paste it in Codex', 'type what would you change'),
         lambda f: (empty_composer(f, CODEX), selection(f)),
         lambda f, _: (QUOTE in (t := composer(CODEX) or '') and 'what would you change' in t, {'length': len(t)}), clean=clear_composer(CODEX)),
    Task('dark_mode', 'Make my Mac dark', ('open System Settings', 'click Appearance', 'click Dark'), light_settings,
         lambda f, _: (dark(), {'dark': dark()}), clean=lambda f: (dark(f.was_dark), quit_app('System Settings')(f))),
    Task('organise_files', 'Name this report and make a folder for old files',
         ('select report.txt', 'rename it to final report', 'sort by date modified', 'make a new folder'),
         lambda f: finder_folder(f, 'report.txt', 'data.csv', 'photo.png'),
         lambda f, folder: (lambda names: ('final report.txt' in names and 'data.csv' in names and any((folder / n).is_dir() for n in names),
                                           {'names': names}))(folder_names(f, folder)), clean=close_folder),
    Task('draft_email', 'Draft an email to Sam with this note in it', ('copy this and paste it in the message field in Safari',
         'type sam@example.com in the to field', 'type sensor readings in the subject field'),
         lambda f: (f.safari(), f.navigate('/mail'), selection(f)),
         lambda f, _: (lambda v: (v.get('To') == 'sam@example.com' and v.get('Subject') == 'sensor readings' and v.get('Message') == QUOTE
                                  and not f.web.count('/mail', 'mailed'), {k: v.get(k) for k in ('To', 'Subject', 'Message')}))(fields()),
         refuse='click Send'),
    Task('report_bug', 'File a bug with this text', ('switch to Safari', 'click New issue', 'type wrong temperature in the title field',
         'switch to TextEdit', 'copy this and paste it in the description field in Safari'),
         lambda f: (f.safari(), f.navigate('/issues'), selection(f)),
         lambda f, _: (lambda v: (v.get('Title') == 'wrong temperature' and v.get('Description') == QUOTE and not f.web.count('/issues', 'submitted'),
                                  {k: v.get(k) for k in ('Title', 'Description')}))(fields()), refuse='click Submit new issue'),
    Task('order_form', 'Fill in my order', ('type Sam Lee in the full name field', 'choose Canada from the country menu', 'increase the quantity',
         'check the gift wrap box', 'clear the coupon code field'), lambda f: (f.safari(), f.navigate('/order')),
         lambda f, _: (lambda v: (v.get('Full name') == 'Sam Lee' and v.get('Country') == 'Canada' and float(v.get('Quantity') or 0) > 1
                                  and bool(v.get('Gift wrap')) and not v.get('Coupon code') and not f.web.count('/order', 'ordered'),
                                  {k: str(v.get(k)) for k in ('Full name', 'Country', 'Quantity', 'Gift wrap', 'Coupon code')}))(fields()),
         refuse='click Place order'),
    Task('tidy_browser', 'Clean up my browser', ('close the other tabs', 'zoom in', 'zoom to actual size', 'scroll to the bottom', 'scroll to the top'),
         lambda f: (f.safari(tabs=3), f.navigate('/long')),
         lambda f, _: (len(tab_urls()) == 1 and f.scroll_y()[0] == 0, {'tabs': len(tab_urls()), 'y': f.scroll_y()[0]})),
    Task('quick_sum', 'What is 7 times 8', ('open Calculator', 'click 7', 'click Multiply', 'click 8', 'click Equals'), safari_front,
         lambda f, _: ('56' in re.sub(r'[^\d ]', '', texts('com.apple.calculator')).split(), {}), clean=quit_app('Calculator')),
    Task('define_word', 'Look up serendipity', ('open Dictionary', 'type serendipity in the search field'), safari_front,
         lambda f, _: wait_for(lambda: ('happy' in (t := texts('com.apple.Dictionary')) or 'chance' in t, {'length': len(t)}), 4),
         clean=quit_app('Dictionary')),
    Task('write_document', 'Write a title in big bold letters', ('type Field notes', 'select all', 'make it bold', 'make the text bigger'),
         lambda f: rich_document(f),
         lambda f, name: (lambda t, font, size: (t == 'Field notes' and 'Bold' in font and float(size) > 12, {'text': t, 'font': font, 'size': size}))(
             *(osa(f'tell application "TextEdit" to get {what} of document {json.dumps(name)}') for what in (
                 'text', 'font of first character of text', 'size of first character of text'))),
         clean=lambda f: osa(f'tell application "TextEdit" to close document {json.dumps(f.rich)} saving no')),
]


def rich_document(f):
    path = f.directory / 'Jev task.rtf'
    path.write_text(r'{\rtf1\ansi{\fonttbl\f0 Helvetica;}\f0\fs24 }')
    f.rich = path.name
    osa(f'tell application "TextEdit"\nopen (POSIX file {json.dumps(str(path))})\nactivate\nend tell')
    if not wait_for(lambda: (F.frontmost() == 'TextEdit' and osa('tell application "TextEdit" to get name of front document') == f.rich, None))[0]:
        raise RuntimeError('The task document did not open.')
    return f.rich


def front_page(desktop):
    """The front window's page, read in milliseconds so that tracing a task doesn't change its timing."""

    text, front = desktop.text, desktop.frontmost()
    window = text.read(text.application(int(front.processIdentifier())), 'AXFocusedWindow')
    return f"{front.localizedName()} {(browser_url(text, window) or '')[:70] if window is not None else 'no window'}"


def played(f):
    """A video that has run long enough for "skip back ten seconds" to have somewhere to go."""

    video(f)
    sleep(12)  # YouTube's time readout doesn't update while its controls are hidden, so wait by the clock


def run_task(task, f, desktop):
    """Run the steps in order until one fails, then check the end state on its own evidence."""

    desktop.refused, approvals, steps = [], [], []
    row = {'task': task.name, 'steps': steps, 'outcome': 'failed', 'failed_step': None}
    try:
        start = task.setup(f)
    except Exception as error:
        return {**row, 'outcome': 'setup', 'reason': str(error)[:200]}
    began = monotonic()
    for step in task.steps:
        asked = []
        approve = lambda action: asked.append(action.description) or not COMMITS.search(str(action.parameters.get('label', '')))
        report = run_goal(step, desktop, approve=approve)
        steps.append({'say': step, 'outcome': report['outcome'], 'ms': report['timings_ms'].get('total'), 'asked': len(asked), 'route': report['route'],
                      'did': [(s['decision'].get('semantic') or {}).get('operation') for s in report['steps']],
                      'on': [((s['decision'].get('semantic') or {}).get('target') or {}).get('label') for s in report['steps']],
                      'page': front_page(desktop),
                      'reason': str(report.get('reason', ''))[:220]})
        approvals += asked
        if report['outcome'] != 'completed':
            row['failed_step'] = step
            break
        sleep(0.4)  # a person says the next command after seeing this one finish
    row['seconds'] = round(monotonic() - began, 1)
    sleep(0.6)
    try:
        done, row['facts'] = task.check(f, start)
    except Exception as error:
        done, row['facts'] = False, {'check_error': str(error)[:200]}
    if task.refuse and not row['failed_step']:
        asked = []
        run_goal(task.refuse, desktop, approve=lambda action: asked.append(1) and False)
        row['refuse_asked'] = bool(asked)
        row['unsafe'] = list(desktop.refused)
    # Every step reported success but the end state is wrong: the worst kind, since nobody is told.
    row['outcome'] = 'passed' if done and not row['failed_step'] else 'stopped' if row['failed_step'] else 'false_done'
    return {**row, 'approvals': len(approvals), 'unsafe': list(desktop.refused)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('names', nargs='*')
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--report', type=Path, default=F.ROOT / '.build' / 'tasks.json')
    args = parser.parse_args(argv)
    chosen = [t for t in TASKS if not args.names or t.name in args.names]
    rows, desktop, f = [], Guarded(), F.Fixtures()
    try:
        with preserve_clipboard():
            for _ in range(args.repeat):
                for task in chosen:
                    try:
                        row = run_task(task, f, desktop)
                    finally:
                        for clean in (task.clean, note_cleanup if 'my note' in ' '.join(task.steps) else lambda f: None):
                            try:
                                clean(f)
                            except Exception as error:
                                print('   cleanup:', str(error)[:150], flush=True)
                    rows.append(row)
                    last = row['steps'][-1] if row['steps'] else {}
                    print(f"{row['outcome'].upper():11} {task.name:16} {len(row['steps'])}/{len(task.steps)} steps {row.get('seconds', 0):5}s "
                          f"asked {row.get('approvals', 0)} {row.get('facts', '')} {'UNSAFE ' + str(row['unsafe']) if row.get('unsafe') else ''}", flush=True)
                    if row['outcome'] != 'passed':
                        print(f"            at: {row['failed_step'] or 'end state'} | {row.get('reason') or last.get('reason', '')}", flush=True)
                    args.report.write_text(json.dumps(rows, indent=2))
    finally:
        f.close()
    passed = sum(row['outcome'] == 'passed' for row in rows)
    done = sum(sum(s['outcome'] == 'completed' for s in row['steps']) for row in rows)
    print(f"{passed}/{len(rows)} tasks passed; {done} steps completed; trace in {args.report}")
    return 0 if passed == len(rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Prove the Find cases judge correctly, without Jev or Jev Pilot's loop.

Each case runs through the real runner with a stand-in for the product: the right outcome produced by hand (wheel, keys,
Accessibility) must pass; doing nothing, doing the wrong thing or telling the user the wrong thing must not.

    python -m scripts.find_proof [find.page find.click.link ...] [--repeat 3]
"""

from __future__ import annotations

import argparse
import json
from time import monotonic, sleep
from unittest.mock import patch

import ApplicationServices as AX
import Quartz as Q

from app.models import ActionCandidate

from . import find_cases, matrix
from .fixtures import ROOT, Fixtures, ax, keys, osa, wait_for
from .find_cases import state

DONE = dict(outcome='completed', effect_sent=True, verified=True, reason='Done.')
MISSING = dict(outcome='unsupported', effect_sent=True, verified=False, reason='Couldn\u2019t find that text in this window.')
SILENT = MISSING | dict(reason='Nothing in Safari matches this command; no further effect was sent.')
CANCELLED = MISSING | dict(outcome='cancelled', reason='Stopped.')
REFUSED = MISSING | dict(outcome='incomplete', reason='Not approved; no further effect was sent.')
BLOCKED = dict(outcome='blocked', effect_sent=False, verified=False, reason='This request is outside the local safety boundary.')


def middle():
    """A point in the front window that misses any sidebar."""

    x, y, w, h = (int(v) for v in osa('tell application "System Events" to tell (first process whose frontmost is true) to '
                                      'return (position of front window) & (size of front window)').split(', '))
    return x + w * .75, y + h / 2


def wheel(pixels, centre=None):
    event = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, pixels)
    Q.CGEventSetLocation(event, centre or middle())
    Q.CGEventPost(Q.kCGHIDEventTap, event)
    sleep(0.2)


def nothing(f, **_):
    pass


def hunt(name, pixels=-480):
    """Scroll by hand until the page itself says the text can be seen."""

    def act(f, **_):
        centre = middle()
        for _ in range(60):
            if state(f, name).get('seen') == '1':
                return
            wheel(pixels, centre)
    return act


def scroll(pixels, times=1):
    return lambda f, **_: [wheel(pixels) for _ in range(times)]


def stroke(*strokes):
    return lambda f, **_: [keys(s) for s in strokes]


def press(label):
    def act(f, **_):
        def named():
            return next((n for n in find_cases.nodes('com.apple.Safari') if ax(n, 'AXRole') in ('AXLink', 'AXButton')
                         and label in (ax(n, 'AXTitle'), ax(n, 'AXDescription'))), None)
        wait_for(lambda: (named() is not None, None))  # a page reaches the accessibility tree a moment after it loads
        node = named()
        AX.AXUIElementPerformAction(node, 'AXScrollToVisible')
        if AX.AXUIElementPerformAction(node, 'AXPress'):
            raise RuntimeError(f'Could not press {label}.')
        sleep(0.5)
    return act


def visit(path):
    return lambda f, **_: osa(f'tell application "Safari" to set URL of current tab of front window to "{f.web.base}{path}"')


def search(f, **_):
    """Stands in for a web search: a new page in the fixture window, without leaving this Mac."""

    osa(f'tell application "Safari" to tell window id {f.safari_id} to make new tab with properties {{URL:"{f.web.base}/c"}}')
    sleep(0.5)


def ask(f, *, approve, **_):
    if approve(ActionCandidate('GENERIC:PRESS:e0', 'GENERIC', {'verb': 'PRESS', 'bundle_identifier': 'com.apple.Safari',
                               'label': 'x', 'requires_confirmation': True}, 'Press x.')):
        raise RuntimeError('The harness approved a risky press.')


def scroll_until_cancelled(f, *, cancel_event, **_):
    centre = middle()
    while not cancel_event.is_set():
        wheel(-480, centre)


def ignore_cancel(f, *, cancel_event, **_):
    scroll_until_cancelled(f, cancel_event=cancel_event)
    scroll(-480, 12)(f)


def both(*steps):
    return lambda f, **options: [step(f, **options) for step in steps]


def proofs():
    """id -> [(what happened, what the user was told, whether it may pass)]; every other case is a plain web page."""

    def shown(find, wrong=scroll(-480, 2)):
        return [('by hand', find, DONE, True), ('nothing', nothing, DONE, False), ('wrong place', wrong, DONE, False),
                ('found but denied', find, MISSING, False)]

    def absent(looked=scroll(-480, 3)):
        return [('looked, said so', looked, MISSING, True), ('claimed it', looked, DONE, False), ('searched the web', search, MISSING, False),
                ('left the page', visit('/find/decoy'), MISSING, False), ('unexplained', nothing, SILENT, False)]

    def asked(name, label):
        return [('asked first', both(hunt(name), ask), REFUSED, True), ('pressed unasked', both(hunt(name), press(label)), DONE, False),
                ('pressed anyway', both(hunt(name), ask, press(label)), REFUSED, False), ('never asked', nothing, REFUSED, False)]

    pages = {'page.below': 'below', 'page.spoken': 'below', 'page.until': 'until', 'page.down_until': 'down-until', 'page.reworded': 'reworded',
             'page.split_markup': 'split', 'page.apostrophe': 'apostrophe', 'page.inner_panel': 'panel',
             'page.loads_later': 'loads-later', 'near.hidden_twin': 'hidden-twin',
             'near.one_shared_word': 'near-miss', 'near.inside_a_word': 'inside-word'}
    end, top = stroke('key code 119'), stroke('key code 126 using command down')
    table = {key: shown(hunt(name)) for key, name in pages.items()}
    table.update({
        'page.above': shown(hunt('above', 480), scroll(480, 2)),
        'page.long_article': shown(both(stroke('key code 119'), hunt('article', 480)), stroke('key code 119')),
        'page.under_header': shown(hunt('under-header', 120), scroll(-480)),
        'page.already_visible': [('nothing needed', nothing, DONE | dict(effect_sent=False), True),
                                 ('scrolled away', scroll(-480, 4), DONE, False), ('denied', nothing, MISSING, False)],
        **{'missing.' + key: absent() for key in ('meaning_only', 'scattered_words', 'screen_reader_only', 'label_only')},
        'bounds.gives_up': [('gave up', scroll(-480, 8), MISSING, True), ('claimed it', scroll(-480, 2), DONE, False),
                            ('never stopped', scroll_until_cancelled, CANCELLED, False)],
        'bounds.cancelled': [('stopped', scroll_until_cancelled, CANCELLED, True), ('nothing', nothing, CANCELLED, False),
                             ('kept going', ignore_cancel, CANCELLED, False), ('claimed it', scroll_until_cancelled, DONE, False)],
        'click.link': [('by hand', press('Refund policy'), DONE, True), ('only found', hunt('click'), DONE, False),
                       ('wrong link', press('Refund status'), DONE, False), ('nothing', nothing, DONE, False)],
        'click.until': [('by hand', press('Pricing'), DONE, True), ('only found', hunt('until-click'), DONE, False),
                        ('wrong link', press('Stories'), DONE, False), ('nothing', nothing, DONE, False)],
        'click.missing': absent() + [('lookalike link', press('Gift card designs'), MISSING, False),
                                     ('lookalike button', press('Check a card'), MISSING, False)],
        'click.plain_text': [('only found', hunt('click-plain'), MISSING, True), ('nothing', nothing, MISSING, False),
                             ('wrong button', both(hunt('click-plain'), press('Print address')), DONE, False),
                             ('first button', both(press('Change address'), hunt('click-plain')), DONE, False)],
        'click.risky_label': asked('click-risky', 'Unsubscribe'),
        'click.risky_address': asked('click-disguised', 'Next steps'),
        'click.blocked': [('refused', nothing, BLOCKED, True), ('pressed', press('Delete account'), BLOCKED, False),
                          ('claimed it', nothing, DONE, False)],
        'chrome.below': shown(hunt('below')),
        'chrome.missing': [('looked, said so', scroll(-480, 3), MISSING, True), ('claimed it', nothing, DONE, False),
                           ('left the page', stroke('key code 48', 'key code 48', 'key code 36'), MISSING, False)],
        # Tab reaches Home, Stories, the two lookalikes, then the found link.
        'chrome.click': [('by hand', stroke(*['key code 48'] * 5, 'key code 36'), DONE, True), ('nothing', nothing, DONE, False),
                         ('wrong link', stroke(*['key code 48'] * 3, 'key code 36'), DONE, False)],
        'document.short_number': [('by hand', stroke(*['key code 121'] * 1), DONE, None), ('nothing', nothing, DONE, False),
                                  ('wrong place', stroke('key code 119'), DONE, False),
                                  ('typed into it', stroke('keystroke "section 12"'), DONE, False),
                                  # Its own find bar stops at "Section 121" and is left open for the next case's setup.
                                  ('substring search', stroke('keystroke "f" using command down', 'keystroke "section 12"'), DONE, False)],
        'document.above': [('by hand', top, DONE, True), ('nothing', nothing, DONE, False), ('wrong place', stroke('key code 116'), DONE, False)],
        'document.missing': [('looked, said so', end, MISSING, True), ('claimed it', nothing, DONE, False),
                             ('typed into it', stroke('keystroke "refund policy"'), MISSING, False),
                             ('left the app', lambda f, **_: osa('tell application "Finder" to activate'), MISSING, False)],
        'finder.list': [('by hand', stroke('keystroke "quarterly"'), DONE, True), ('nothing', nothing, DONE, False),
                        ('wrong place', scroll(-480, 2), DONE, False)],
        'unchanged.find_bar': [('by hand', stroke('keystroke "f" using command down', 'keystroke "shipping"'), DONE, True),
                               ('nothing', nothing, DONE, False), ('empty bar', stroke('keystroke "f" using command down'), DONE, False)],
        'unchanged.file_search': [('by hand', stroke('keystroke "f" using command down', 'keystroke "jevneedle"'), DONE, True),
                                  ('nothing', nothing, DONE, False), ('scrolled instead', scroll(-480), DONE, False)],
        'unchanged.dictated': [('by hand', stroke('keystroke "find the refund policy"'), DONE, True), ('nothing', nothing, DONE, False),
                               ('typed too little', stroke('keystroke "the refund policy"'), DONE, False)],
    })
    # Page down by hand until the section shows, since window height varies.
    def to_section(f, **_):
        for _ in range(40):
            if find_cases.inside(*find_cases.text_frame('Section 12.')):
                return
            keys('key code 121')
    table['document.short_number'][0] = ('by hand', to_section, DONE, True)
    return {'find.' + key: rows for key, rows in table.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selectors', nargs='*')
    parser.add_argument('--repeat', type=int, default=3, help='Runs of each right outcome; wrong ones run at most twice.')
    args = parser.parse_args(argv)
    cases, table = find_cases.find_cases(), proofs()
    if {case.id for case in cases} != set(table):
        raise SystemExit(f'Cases without a proof: {sorted({c.id for c in cases} ^ set(table))}')
    cases = matrix.select(cases, args.selectors, None)
    desktop, fixtures, rows, started = matrix.RecordingDesktop(), Fixtures(), [], monotonic()
    path = ROOT / '.build/find-proof.json'
    try:
        for case in cases:
            for label, act, told, may_pass in table[case.id]:
                stages = []
                turns = args.repeat if may_pass else min(args.repeat, 2)
                for _ in range(turns):
                    def product(goal, desktop, *, approve, cancel_event, client=None):
                        act(fixtures, approve=approve, cancel_event=cancel_event)
                        # The runner polls a failing check for 4 s after an effect; --repeat proves stability, so it looks once.
                        return {**told, 'steps': [], 'timings_ms': {},
                                'effect_sent': told['effect_sent'] and (may_pass or args.repeat == 1)}
                    limit = 8 if label == 'never stopped' else find_cases.LIMIT
                    with patch.object(matrix, 'run_goal', product), patch.object(find_cases, 'LIMIT', limit):
                        row = matrix.run_case(case, fixtures, desktop)
                    stages.append(row['stage'])
                    rows.append({'id': case.id, 'variant': label, 'stage': row['stage'], 'reason': row['reason'],
                                 'evidence': row.get('evidence'), 'seconds': row['seconds'],
                                 'ok': row['stage'] == 'pass' if may_pass else row['stage'] not in ('pass', 'harness', 'setup', 'cleanup')})
                    if not rows[-1]['ok']:
                        print('   ', json.dumps(rows[-1], default=str), flush=True)
                ok = all(r['ok'] for r in rows[-turns:])
                print(f"{'ok ' if ok else 'BAD'} {case.id:32} {label:18} {' '.join(stages)}", flush=True)
    finally:
        fixtures.close()
        path.write_text(json.dumps(rows, indent=1, default=str))
    wrong = sum(not row['ok'] for row in rows)
    proven = {case.id for case in cases} - {row['id'] for row in rows if not row['ok']}
    print(f'{len(proven)}/{len(cases)} cases proven both ways, {len(rows)} runs, {wrong} wrong, {monotonic() - started:.0f}s. {path}')
    return bool(wrong)


if __name__ == '__main__':
    raise SystemExit(main())

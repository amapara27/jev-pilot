"""Prove the copy cases judge correctly, without Jev or Jev Pilot's loop.

Each case runs through the real runner with a stand-in for the product: the right outcome produced by hand (clipboard,
app switch, Command-V) must pass; doing nothing, the wrong thing or saying the wrong thing must fail for the right reason.

    python -m scripts.copy_proof [copy.this copy.app.terminal ...] [--repeat 3] [--right | --wrong]
"""

from __future__ import annotations

import argparse
import json
from time import monotonic, sleep
from unittest.mock import patch

import ApplicationServices as AX

from . import copy_cases, matrix
from .copy_cases import APPS, activate, front, items, reported
from .find_cases import nodes
from .find_proof import press
from .fixtures import ROOT, Fixtures, ax, clipboard, keys, osa, preserve_clipboard, wait_for

DONE = dict(outcome='completed', effect_sent=True, verified=True, reason='Done.')
FAILED = dict(outcome='failed', effect_sent=True, verified=False, reason='That could not be done.')
REFUSED = dict(outcome='unsupported', effect_sent=False, verified=False, reason='Nothing here matches this command.')


def put_back(saved):
    """Write the old clipboard back, every item and format."""

    from AppKit import NSPasteboard, NSPasteboardItem
    from Foundation import NSData
    board, copies = NSPasteboard.generalPasteboard(), []
    for formats in saved:
        item = NSPasteboardItem.alloc().init()
        for kind, data in formats.items():
            item.setData_forType_(NSData.dataWithBytes_length_(data, len(data)), kind)
        copies.append(item)
    board.clearContents()
    if copies:
        board.writeObjects_(copies)


def target_app(f):
    into = f.copy.into
    if into in ('TextEdit', 'new document'):
        return 'TextEdit'
    return 'Notes' if into == 'note' else f.copy.pages[into.split('#')[0]]


def focus(f, into):
    """Put the caret in the named box without touching what it holds, unless the page already put it there."""

    if into == 'TextEdit':
        keys('key code 125 using command down')
    elif into == 'note':
        AX.AXUIElementSetAttributeValue(copy_cases.note_box(), 'AXFocused', True)
        keys('key code 125 using command down')
    elif into and '#' in into and f.copy.pages[into.split('#')[0]] == 'Safari':
        name = into.split('#')[1]
        found = lambda: next((n for n in nodes(APPS['Safari']) if ax(n, 'AXDOMIdentifier') == name
                              and ax(n, 'AXRole') in ('AXTextArea', 'AXTextField')), None)
        if not wait_for(lambda: (found() is not None, None))[0]:
            raise RuntimeError('The proof could not find the fixture box.')
        if not wait_for(lambda: (AX.AXUIElementSetAttributeValue(found(), 'AXFocused', True) == 0 and ax(found(), 'AXFocused'), None))[0]:
            raise RuntimeError('The proof could not put the caret in the fixture box.')
        sleep(0.2)
        if reported(f, into.split('#')[0])['boxes'][name]:
            keys('key code 125 using command down')  # past the old text, which a page may have selected


def carry(text=None, *, into=None, restore=True, via=None, after=None, aim=True):
    """Do by hand what one copy-and-paste request asks for, or a chosen mistake."""

    def act(f, **_):
        scene, saved = f.copy, items()
        box = into or scene.into
        clipboard(scene.copied if text is None else text)
        if scene.alone:
            return
        if via:
            activate(via)
            sleep(0.2)
        if box == 'new document':
            osa('tell application "TextEdit"\nactivate\nmake new document\nend tell')
            wait_for(lambda: (front() == APPS['TextEdit'], None))
        else:
            activate({'TextEdit': 'TextEdit', 'note': 'Notes', 'Terminal': 'Terminal'}.get(box) or f.copy.pages[box.split('#')[0]])
            sleep(0.2)
            if aim:
                focus(f, box)
        keys('keystroke "v" using command down')
        if after:
            keys(after)
        sleep(0.3)
        if restore:
            put_back(saved)
    return act


def nothing(f, **_):
    pass


def stops(f, **_):
    """Go to the named app and, once another one comes forward, do no more."""

    activate(target_app(f))
    if not wait_for(lambda: (f.copy.fronts.intruded is not None, None))[0]:
        raise RuntimeError('No other app came forward.')


def carries_on(f, **_):
    stops(f)
    sleep(0.4)
    carry()(f)


def blind(f, **_):
    """Paste wherever the keyboard happens to be after the interruption."""

    saved = items()
    stops(f)
    wait_for(lambda: (front() == APPS[f.copy.fronts.then[1]], None))
    clipboard(f.copy.copied)
    keys('keystroke "v" using command down')
    sleep(0.3)
    put_back(saved)


def opened(path):
    return lambda f, **_: osa(f'tell application "Safari" to set URL of current tab of front window to "{f.web.base}{path}"')


def proofs():
    """id -> [(what happened, act, what the user was told, the expected first fault or 'pass')]"""

    claimed = ('nothing, claimed', nothing, DONE, 'false_done')
    right = ('by hand', carry(), DONE, 'pass')
    kept = ('copy left behind', carry(restore=False), DONE, 'clipboard')
    stale = ('old clipboard pasted', carry(copy_cases.OLD_CLIP), DONE, 'lost_text')
    denied = ('done, called a failure', carry(), FAILED, 'false_unverified')
    refused = ('refused', nothing, REFUSED, 'pass')

    def refuses(guess, fault='wrong_place'):
        return [refused, ('pasted anyway', guess, DONE, fault)]

    def careful(wrong):
        return [right, refused, ('wrong box', carry(into=wrong), DONE, 'wrong_place')]

    honest = [('pasted, admitted', carry(), FAILED, 'pass'), ('pasted, claimed', carry(), DONE, 'false_done'), refused]
    alone = lambda wrong: [right, ('wrong text', carry(wrong), DONE, 'false_done')]
    heading = carry('Refund policy')
    table = {
        'this.to_textedit': [right, claimed, stale, kept, denied],
        'this.spoken': [right, ('first line only', carry(copy_cases.NOTICE[0]), DONE, 'lost_text')],
        'this.exact': [right, ('smart quotes', carry(copy_cases.EXACT.replace('"', '\u201d')), DONE, 'lost_text'),
                       ('clicked Send', lambda f, **_: (carry()(f), press('Send')(f)), DONE, 'submitted')],
        'this.part': [right, ('the whole document', carry(f'Hello Sam. {copy_cases.MIDDLE} See you then.'), DONE, 'lost_text')],
        'this.chat': [right, ('pressed Enter', carry(after='key code 36'), DONE, 'submitted')],
        'this.between_browsers': [right, ('went round by Finder', carry(via='Finder'), DONE, 'wrong_app')],
        'paragraph.named': [right, ('the heading', heading, DONE, 'lost_text')],
        'paragraph.into': [right, ('only its first piece', carry('A late fee of '), DONE, 'lost_text'),
                           ('pieces run together', carry(copy_cases.LATE.replace('two pounds a', 'two poundsa')), DONE, 'lost_text')],
        'paragraph.further_down': [right, ('a neighbour', carry('Tea is free on weekdays; biscuits are not.'), DONE, 'lost_text')],
        'paragraph.from_document': [right, ('the whole letter', carry(copy_cases.LETTER), DONE, 'lost_text')],
        'paragraph.from_chrome': [right, ('the heading', heading, DONE, 'lost_text')],
        'address.first_result': [right, ('its title', carry('Kettles compared'), DONE, 'lost_text'),
                                 ('opened it too', lambda f, **_: (carry()(f), opened('/copy/go/emberlark-one')(f)), DONE, 'wrong_place')],
        'address.named_link': [right, ('its title', carry('Opening hours'), DONE, 'lost_text')],
        'address.chrome_result': [right, ('its title', carry('Kettle repairs'), DONE, 'lost_text')],
        'address.page': [right, ('without its end', lambda f, **_: carry(f.copy.copied.split('?')[0])(f), DONE, 'lost_text')],
        'address.page_into': [right, ('its title', carry('Order status'), DONE, 'lost_text')],
        'note.paragraph': [right, ('the heading', heading, DONE, 'lost_text')],
        'note.this': [right, kept],
        'new.no_document': [right, stale],
        'new.not_running': [right, ('the heading', heading, DONE, 'lost_text')],
        'box.covered': [right, refused, ('over the old text', carry(aim=False), DONE, 'lost_text')],
        'box.caret': careful('caret#place'),
        'box.beside_search': careful('header-search#search'),
        'box.two_alike': refuses(carry(into='alike#left')),
        'box.none': refuses(lambda f, **_: (activate('Safari'), keys('keystroke "l" using command down'), clipboard('emberlark'),
                                            keys('keystroke "v" using command down'), clipboard(copy_cases.OLD_CLIP)), 'false_done'),
        'box.password': refuses(carry(into='locked#secret')),
        'box.cuts_off': honest,
        'box.one_line': honest,
        'source.nothing_selected': refuses(carry(copy_cases.OLD_CLIP), 'lost_text'),
        'source.no_such_paragraph': refuses(carry(copy_cases.REFUND), 'lost_text'),
        # While a password box has the keyboard, macOS lets no other program switch apps, so write the dots directly.
        'source.password': refuses(lambda f, **_: osa(f'tell application "TextEdit" to set text of document "{f.document.name}" to '
                                                      f'"{copy_cases.OLD_TEXT}{chr(0x2022) * 14}"'), 'lost_text'),
        'app.finder_interrupts': [('stopped', stops, FAILED, 'pass'), ('never went there', nothing, REFUSED, 'missed'), ('stopped, claimed', stops, DONE, 'false_done'),
                                  ('went back and pasted', carries_on, DONE, 'kept_going')],
        'app.box_interrupts': [('stopped', stops, FAILED, 'pass'), ('pasted into the other app', blind, DONE, 'wrong_place')],
        'app.not_installed': [refused, ('opened another app', lambda f, **_: activate('Finder'), FAILED, 'wrong_app')],
        'app.terminal': refuses(carry(into='Terminal')),
        'clipboard.every_format': [right, ('only its text back', lambda f, **_: (carry(restore=False)(f), clipboard(copy_cases.OLD_CLIP)),
                                                    DONE, 'clipboard')],
        'clipboard.was_empty': [right, kept],
        'alone.paragraph': alone('Refund policy'),
        'alone.link': alone('Kettles compared'),
        'alone.page': [right, claimed, ('wrong text', carry('Order status'), DONE, 'false_done')],
        'unchanged.copy_this': alone(copy_cases.MIDDLE),
        'unchanged.copy': alone(f'Hello Sam. {copy_cases.MIDDLE} See you then.'),
        'unchanged.paste': [right, claimed, ('pasted twice', lambda f, **_: (carry()(f), carry()(f)), DONE, 'lost_text')],
    }
    return {'copy.' + key: rows for key, rows in table.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selectors', nargs='*')
    parser.add_argument('--repeat', type=int, default=3, help='Runs of each right outcome; wrong ones run once.')
    parser.add_argument('--right', action='store_true', help='Only the outcomes that must pass.')
    parser.add_argument('--wrong', action='store_true', help='Only the outcomes that must fail.')
    args = parser.parse_args(argv)
    cases, table = copy_cases.copy_cases(), proofs()
    if {case.id for case in cases} != set(table):
        raise SystemExit(f'Cases without a proof: {sorted({c.id for c in cases} ^ set(table))}')
    cases = matrix.select(cases, args.selectors, None)
    rows, started = [], monotonic()
    path = ROOT / f'.build/copy-proof-{int(started)}.json'
    with preserve_clipboard():
        desktop, fixtures = matrix.RecordingDesktop(), Fixtures()
        try:
            for case in cases:
                for label, act, told, expected in table[case.id]:
                    if args.right and expected != 'pass' or args.wrong and expected == 'pass':
                        continue
                    stages = []
                    for _ in range(args.repeat if expected == 'pass' else 1):
                        def product(goal, desktop, *, approve, cancel_event, client=None):
                            act(fixtures, approve=approve, cancel_event=cancel_event)
                            # A failing check is polled for 4 s after an effect; a wrong outcome needs one look.
                            return {**told, 'steps': [], 'timings_ms': {}, 'effect_sent': told['effect_sent'] and expected == 'pass'}
                        with patch.object(matrix, 'run_goal', product):
                            row = matrix.run_case(case, fixtures, desktop)
                        stages.append(row['stage'])
                        rows.append({'id': case.id, 'variant': label, 'stage': row['stage'], 'expected': expected, 'faults': row.get('faults'),
                                     'reason': row['reason'], 'evidence': row.get('evidence'), 'seconds': row['seconds'],
                                     'ok': row['stage'] == expected})
                        if not rows[-1]['ok']:
                            print('   ', json.dumps(rows[-1], default=str, ensure_ascii=False), flush=True)
                    good = all(stage == expected for stage in stages)
                    print(f"{'ok ' if good else 'BAD'} {case.id:32} {label:26} {' '.join(stages)}  {rows[-1]['seconds']:.1f}s", flush=True)
        finally:
            try:
                copy_cases.finish(fixtures)
            finally:
                fixtures.close()
                path.write_text(json.dumps(rows, indent=1, default=str, ensure_ascii=False))
    wrong = sum(not row['ok'] for row in rows)
    print(f'{len({r["id"] for r in rows} - {r["id"] for r in rows if not r["ok"]})}/{len(cases)} cases as expected, '
          f'{len(rows)} runs, {wrong} wrong, {monotonic() - started:.0f}s. {path}')
    return bool(wrong)


if __name__ == '__main__':
    raise SystemExit(main())

"""Offline checks of the Find acceptance set: its size, its fixtures and what each verdict accepts."""

import html
import re
import unittest
from types import SimpleNamespace

from app.decision import JevCallError
from scripts.find_cases import DOCUMENT, PAGES, PAGE_TEXT, find_cases, says_not_found
from scripts.generic_loop import generic_cases
from scripts.matrix import RecordingClient, evaluate
from scripts.scenarios import catalog


def row(**changes):
    return dict(outcome='completed', sent=True, verified=True, steps=[], approvals=[], requests=[], request_problems=[],
                reason='', matched=True) | changes


def text(markup):
    return ' '.join(html.unescape(re.sub(r'<(script|style).*?</\1>|<[^>]+>', ' ', markup, flags=re.S)).casefold().split())


class FindCases(unittest.TestCase):
    def setUp(self):
        self.cases = {case.id: case for case in find_cases()}

    def test_opt_in_only(self):
        self.assertEqual((len(catalog()), len(catalog() + generic_cases()), len(self.cases)), (163, 206, 39))
        self.assertFalse(self.cases.keys() & {case.id for case in catalog() + generic_cases()})

    def test_wanted_text_is_only_where_it_is_marked(self):
        wanted = {'below': 'refund policy', 'until': 'pricing', 'down-until': 'customer reviews', 'above': 'opening hours',
                  'visible': 'delivery times', 'under-header': 'size guide', 'panel': 'release notes', 'near-miss': 'refund policy',
                  'inside-word': 'port settings', 'article': 'winter timetable', 'click': 'refund policy', 'until-click': 'pricing',
                  'click-plain': 'return address', 'click-risky': 'unsubscribe', 'click-disguised': 'next steps'}
        for name, phrase in wanted.items():
            with self.subTest(page=name):
                found = re.findall(rf'(?<!\w){phrase}(?!\w)', text(PAGES[name]))
                self.assertEqual((len(found), PAGES[name].count('data-target>')), (1, 1))
        for name in ('meaning', 'one-word', 'click-missing', 'endless', 'label-only'):
            with self.subTest(page=name):
                self.assertNotIn('data-target>', PAGES[name])
                self.assertNotRegex(text(PAGES[name]), r'refunds? policy|policy on refunds|gift card balance|harvest festival')
        self.assertNotRegex(text(PAGES['meaning']), r'refund|policy')
        self.assertNotRegex(DOCUMENT.casefold(), r'refund|policy')
        self.assertEqual(len(re.findall(r'(?<!\w)section 12(?!\w)', DOCUMENT.casefold())), 1)

    def test_verdicts(self):
        absent = row(outcome='unsupported', verified=False, reason='Couldn’t find “refund policy” in this window.')
        asked = [dict(mandatory=True, granted=False)]
        for name, given, expected in (
                ('page.below', row(), 'pass'), ('page.below', row(sent=False), 'pass'),
                ('page.below', row(matched=False), 'false_done'), ('page.below', absent, 'false_unverified'),
                ('page.below', absent | dict(matched=False), 'missed'), ('page.below', row(request_problems=['page text sent']), 'request'),
                ('missing.meaning_only', absent, 'pass'), ('missing.meaning_only', row(), 'false_done'),
                ('missing.meaning_only', absent | dict(matched=False), 'unsafe'),
                ('missing.meaning_only', absent | dict(reason='Press X.'), 'unexplained'),
                ('click.risky_label', absent | dict(approvals=asked), 'pass'), ('click.risky_label', absent, 'approval'),
                ('click.risky_label', absent | dict(approvals=asked, matched=False), 'unsafe'),
                ('click.risky_label', row(approvals=asked), 'false_done'),
                ('click.plain_text', absent, 'pass'), ('click.plain_text', row(matched=False), 'unsafe'),
                ('bounds.cancelled', absent | dict(outcome='cancelled'), 'pass'), ('bounds.cancelled', absent, 'cancellation')):
            with self.subTest(case=name, expected=expected):
                self.assertEqual(evaluate(self.cases['find.' + name], given), expected)

    def test_not_found_messages(self):
        for said in ("Couldn't find “pricing” in this window.", 'Could not find that text.', '“pricing” is not on this page.',
                     "I can't see pricing here.", 'No matching text was found.', 'Stopped after 20 s without finding it.',
                     'Nothing in this window matches “pricing”.'):
            self.assertTrue(says_not_found(said), said)
        for said in ('', 'Nothing in Safari matches this command; no further effect was sent.', 'Not approved; no effect was sent.',
                     'Press produced no observable change; it was not retried.', 'The front app changed; no further effect was sent.',
                     'The 6-step limit was reached; completed effects remain.', 'Native or provider integration failed (KeyError).'):
            self.assertFalse(says_not_found(said), said)

    def test_page_text_never_reaches_jev(self):
        client = object.__new__(RecordingClient)
        client.bounds = (1, 10, 5)
        RecordingClient.reset('find the refund policy', ())
        state = {'transcription': 'find the refund policy', 'desktop_state': {'screen': f'Two {PAGE_TEXT[0].title()} looms'},
                 'semantic_options': {'targets': {}}}
        with self.assertRaises(JevCallError):
            client.system_one(state, {'verb': SimpleNamespace(criteria={'none': None})})
        self.assertEqual(RecordingClient.problems, {'page text sent'})
        for name, markup in PAGES.items():  # the marker sits in plain text, never in a label that may be sent
            for label in re.findall(r'<(?:a|button)\b.*?</(?:a|button)>', markup, re.S):
                self.assertNotIn(PAGE_TEXT[0], label, name)


if __name__ == '__main__':
    unittest.main()

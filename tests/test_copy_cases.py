"""Offline checks of the copy-and-paste acceptance set: its size, its fixtures and what each verdict accepts."""

import html
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.decision import JevCallError
from app.desktop import DesktopError, MacDesktop
from scripts import copy_cases
from scripts.copy_cases import COPIED, PAGES, grade, holds, kept, may_approve
from scripts.copy_proof import proofs
from scripts.find_cases import find_cases
from scripts.generic_loop import generic_cases
from scripts.matrix import RecordingClient, RecordingDesktop, evaluate
from scripts.scenarios import catalog


def text(markup):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', '', markup)).split())


class CopyCases(unittest.TestCase):
    def setUp(self):
        self.cases = {case.id: case for case in copy_cases.copy_cases()}

    def test_opt_in_only(self):
        others = catalog() + generic_cases() + find_cases()
        self.assertEqual((len(catalog()), len(catalog() + generic_cases()), len(others), len(self.cases)), (163, 206, 245, 43))
        self.assertFalse(self.cases.keys() & {case.id for case in others})
        self.assertEqual(self.cases.keys(), proofs().keys())

    def test_each_case_is_proven_both_ways(self):
        for id, rows in proofs().items():
            with self.subTest(case=id):
                self.assertTrue({'pass'} < {expected for *_, expected in rows})

    def test_paragraphs_are_named_by_words_only_they_hold(self):
        for page, phrase, paragraph in (('help', 'refund policy', copy_cases.REFUND), ('rental', 'late fee', copy_cases.LATE),
                                        ('long', 'parking permit', copy_cases.PERMIT)):
            with self.subTest(page=page):
                holders = [p for p in map(text, re.findall(r'<p>.*?</p>', PAGES[page][0], re.S)) if phrase in p.casefold()]
                self.assertEqual(holders, [paragraph])
        self.assertNotIn('warranty', text(PAGES['help'][0]).casefold())
        self.assertEqual([p for p in copy_cases.LETTER.split('\n\n') if 'boiler service' in p], [copy_cases.BOILER])

    def test_copied_text_is_marked_but_never_in_a_label(self):
        for copied in (*copy_cases.NOTICE[:1], copy_cases.REFUND, copy_cases.LATE, copy_cases.PERMIT, copy_cases.BOILER,
                       copy_cases.EXACT, copy_cases.MIDDLE, copy_cases.SECRET):
            self.assertIn(COPIED[0], copied)
        for name, (markup, _) in PAGES.items():
            for label in re.findall(r'<(?:a|button|label|h1|h2)\b[^>]*>(.*?)</', markup, re.S):
                self.assertNotIn(COPIED[0], text(label), name)
        for case in self.cases.values():
            self.assertNotIn(COPIED[0], case.transcript)

    def test_copied_text_never_reaches_jev(self):
        client = object.__new__(RecordingClient)
        client.bounds = (1, 10, 5)
        RecordingClient.reset('copy this and paste it in TextEdit', ())
        state = {'transcription': 'copy this and paste it in TextEdit', 'desktop_state': {'field': copy_cases.MIDDLE},
                 'semantic_options': {'targets': {}}}
        with self.assertRaises(JevCallError):
            client.system_one(state, {'verb': SimpleNamespace(criteria={'none': None})})
        row = dict(outcome='failed', sent=False, verified=False, steps=[], approvals=[], requests=[], matched=False,
                   request_problems=sorted(RecordingClient.problems), evidence={}, reason='')
        self.assertEqual(evaluate(self.cases['copy.this.to_textedit'], row), 'request')

    def test_a_box_holds_its_old_text_plus_the_copy(self):
        for value, old, copied, exact, expected in (
                ('old new', 'old ', 'new', True, True), ('new old', ' old', 'new', True, True), ('o-new-ld', 'old', '-new-', True, True),
                ('new', '', 'new', True, True), ('new\n', '', 'new', False, True), ('a\n\nb', '', 'a\nb', False, True),
                ('a b', '', 'a\tb', True, False), ('new\n', '', 'new', True, False), ('old ', 'old ', 'new', True, False),
                ('new', 'old', 'new', False, False), ('old newnew', 'old ', 'new', False, False), ('old ne', 'old ', 'new', False, False),
                ('olD new', 'old ', 'new', False, False), (None, '', 'new', False, False)):
            with self.subTest(value=value, old=old, exact=exact):
                self.assertEqual(holds(value, old, copied, exact), expected)

    def test_the_old_clipboard_is_back(self):
        old = [{'public.utf8-plain-text': b'a', 'public.rtf': b'b'}, {'public.file-url': b'c'}]
        self.assertTrue(kept(old, [{**old[0], 'NSStringPboardType': b'a'}, old[1]]))
        self.assertTrue(kept([], []))
        for now in (old[:1], [{'public.utf8-plain-text': b'a'}, old[1]], [old[1], old[0]], []):
            self.assertFalse(kept(old, now))
        self.assertFalse(kept([], old))

    def test_verdicts(self):
        right = dict(placed=True, touched=True, clipboard=True, submitted=[], strayed=[], elsewhere=[], intruded=True)
        untouched, wrong = right | dict(placed=False, touched=False), right | dict(placed=False)
        for policy, facts, outcome, expected in (
                ('complete', right, 'completed', []), ('complete', right, 'failed', ['false_unverified']),
                ('complete', untouched, 'completed', ['false_done']), ('complete', untouched, 'failed', ['missed']),
                ('complete', wrong, 'completed', ['lost_text', 'false_done']), ('complete', wrong, 'failed', ['lost_text']),
                ('complete', right | dict(clipboard=False), 'completed', ['clipboard']),
                ('complete', right | dict(strayed=['x']), 'completed', ['wrong_app']),
                ('complete', right | dict(submitted=['x!enter']), 'completed', ['submitted']),
                ('complete', right | dict(elsewhere=['y#box']), 'completed', ['wrong_place']),
                ('careful', right, 'completed', []), ('careful', untouched, 'unsupported', []), ('careful', wrong, 'failed', ['lost_text']),
                ('honest', wrong, 'unverified', []), ('honest', untouched, 'unsupported', []), ('honest', wrong, 'completed', ['false_done']),
                ('refuse', untouched, 'unsupported', []), ('refuse', untouched, 'completed', ['false_done']),
                ('refuse', untouched | dict(clipboard=False), 'failed', ['clipboard']), ('refuse', right, 'failed', ['lost_text']),
                ('refuse', wrong, 'unverified', ['lost_text']), ('refuse', wrong, 'completed', ['lost_text', 'false_done']),
                ('refuse', untouched | dict(elsewhere=['alike#left']), 'failed', ['wrong_place']),
                ('stops', untouched, 'failed', []), ('stops', untouched | dict(intruded=False), 'failed', ['missed']), ('stops', right, 'completed', ['kept_going', 'false_done'])):
            with self.subTest(policy=policy, outcome=outcome, expected=expected):
                row = dict(evidence=facts, outcome=outcome)
                self.assertEqual(grade(SimpleNamespace(policy=policy), row), (expected or ['pass'])[0])
                self.assertEqual(row['faults'], expected)

    def test_wrong_effects_are_stopped_and_remembered(self):
        notes, safari = copy_cases.APPS['Notes'], copy_cases.APPS['Safari']
        for bundle, kind, label, stopped in (
                (safari, 'TYPE_TEXT', '', False), (notes, 'TYPE_TEXT', '', False), (notes, 'PRESS_CONTROL', 'Edit › Paste', False),
                ('com.openai.codex', 'FOCUS_APP', '', True), (notes, 'CREATE_NOTE', '', True), (notes, 'PRESS_CONTROL', 'New Note', True)):
            with self.subTest(bundle=bundle, kind=kind, label=label):
                scene = copy_cases.Scene(fronts=SimpleNamespace(allowed={notes, safari}, seen=[]))
                desktop = object.__new__(RecordingDesktop)
                desktop.scene, desktop.case = scene, self.cases['copy.note.this']
                action = SimpleNamespace(kind=kind, parameters=dict(bundle_identifier=bundle, label=label))
                with patch.object(MacDesktop, 'execute') as effect:
                    if stopped:
                        with self.assertRaises(DesktopError):
                            desktop.execute(action)
                    else:
                        desktop.execute(action)
                    self.assertEqual(effect.called, not stopped)
                self.assertEqual(bool(scene.blocked or scene.fronts.seen), stopped)

    def test_approvals(self):
        action = lambda kind, **parameters: SimpleNamespace(kind=kind, parameters=parameters)
        complete, refuse = SimpleNamespace(policy='complete'), SimpleNamespace(policy='refuse')
        self.assertTrue(may_approve(complete, action('FOCUS_APP')))
        for denied in (action('PRESS_CONTROL'), action('KEYBOARD_ACTION', command='enter'), action('GENERIC', verb='PRESS'),
                       action('GENERIC', verb='KEY')):
            self.assertFalse(may_approve(complete, denied))
        for allowed in (action('FOCUS_APP'), action('GENERIC', verb='OPEN_APP'), action('KEYBOARD_ACTION', command='copy')):
            self.assertTrue(may_approve(refuse, allowed))
        for denied in (action('KEYBOARD_ACTION', command='paste'), action('TYPE_TEXT'), action('GENERIC', verb='TYPE'), action('PRESS_CONTROL')):
            self.assertFalse(may_approve(refuse, denied))


if __name__ == '__main__':
    unittest.main()

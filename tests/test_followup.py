"""Repeat, correct and undo Jev Pilot's own commands, with the screen faked."""

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import followup, runtime
from app.followup import Change, Done, Lasting, corrected, kind


class Spot(Change):
    """A changed thing whose state the test sets."""

    def __init__(self, log, name, moved=False, fails=False, pid=None):
        self.log, self.name, self.moved, self.fails, self.what = log, name, moved, fails, name
        if pid:
            self.pid = pid

    def still(self):
        return not self.moved

    def restore(self, desktop):
        self.log.append(self.name)

    def back(self):
        return not self.fails


def desktop(pid=1):
    front = SimpleNamespace(processIdentifier=lambda: pid, bundleIdentifier=lambda: 'app')
    return SimpleNamespace(frontmost=lambda: front, text=None)


def report(effect=True, label=None, position=None, words=None):
    target = {'label': label, **({'position': position} if position else {})}
    return {'outcome': 'completed', 'effect_sent': effect, 'verified': effect, 'reason': '', 'steps': [
        {'effect_sent': effect, 'verified': effect, 'decision': {'semantic': {'target': target, 'payload': {'text': words} if words else {}}}}]}


class Words(unittest.TestCase):
    def test_follow_ups(self):
        for goal, expected in (('do that again', 'again'), ('Again.', 'again'), ('repeat that', 'again'), ('undo that', 'undo'),
                               ('take that back', 'undo'), ('undo', 'undo_word'), ('no, the second one', 'correct'),
                               ('no, I meant Pricing', 'correct'), ('the next one', 'next'), ('open the previous one', 'previous'),
                               ('type undo that', None), ('type "do that again"', None), ('undo the bold', None),
                               ('open the next tab', None), ('notes', None)):
            self.assertEqual(kind(goal), expected, goal)

    def test_corrections_swap_only_what_was_picked(self):
        self.assertEqual(corrected('no, the second one', 'open the first result', report())[0], 'open the second result')
        self.assertEqual(corrected('no, I meant dogs', 'search youtube for cats', report(words='cats'))[0], 'search youtube for dogs')
        self.assertEqual(corrected('no, I meant Pricing', 'click the Features link', report(label='Features'))[0], 'click the Pricing link')
        self.assertEqual(corrected('no, the third one', 'click Features', report(label='Features')), (None, 3))  # no position to swap
        self.assertEqual(corrected('no, x', 'play the first video', report(position=1), position=2)[0], 'play the second video')


class Dictation(unittest.TestCase):
    def test_typing_takes_the_one_span_even_if_jev_picks_none(self):
        from app.semantics import SemanticMenu, extract_payloads
        goal = 'type undo that'
        field = {'scope': 'field', 'can_type': True, 'focusable': True, 'focused': True, 'bundle_identifier': 'x', 'process_identifier': 1, 'label': 'Body', 'role': 'AXTextArea'}
        menu = SemanticMenu(goal, {'none': {}, 'field_0': field}, extract_payloads(goal))
        semantic, _ = menu.resolve('TYPE_TEXT', 'field_0', 'none')
        self.assertEqual(menu.payloads[semantic['payload_id']]['text'], 'undo that')


    def test_dictated_words_name_no_control(self):
        from app.generic import named
        self.assertFalse(named('type undo that', 'Edit › Undo'))
        self.assertTrue(named('type hi, then press Undo', 'Edit › Undo'))


class Undo(unittest.TestCase):
    def test_controls_first_then_the_page_and_app(self):
        log = []
        done = Done('x', report(), [Spot(log, 'typed'), Spot(log, 'ticked')], [Spot(log, 'page'), Spot(log, 'app')])
        self.assertEqual(followup.undo(desktop(), done)[0], 'completed')
        self.assertEqual(log, ['ticked', 'typed', 'page', 'app'])

    def test_anything_changed_since_leaves_everything(self):
        log = []
        done = Done('x', report(), [Spot(log, 'the text'), Spot(log, 'the box', moved=True)], [])
        outcome, reason, sent = followup.undo(desktop(), done)
        self.assertEqual((outcome, sent, log), ('unsupported', False, []))
        self.assertIn('The box has changed since', reason)

    def test_what_cant_be_taken_back_is_said(self):
        done = Done('x', report(), [Lasting("A sent message can't be taken back")], [])
        self.assertEqual(followup.undo(desktop(), done)[:2], ('unsupported', "A sent message can't be taken back, so nothing was changed."))

    def test_a_restore_that_does_not_show_stops(self):
        log = []
        done = Done('x', report(), [Spot(log, 'first'), Spot(log, 'second', fails=True)], [])
        with patch.object(followup, 'SECONDS', 0.01):
            self.assertEqual(followup.undo(desktop(), done)[0], 'incomplete')
        self.assertEqual(log, ['second'])

    def test_a_restore_that_fails_is_reported_not_raised(self):
        class Stuck(Spot):
            def restore(self, desktop):
                raise followup.TextInputError('The earlier setting could not be put back.', effect_sent=False)
        done = Done('x', report(), [Stuck([], 'that setting')], [])
        self.assertEqual(followup.undo(desktop(), done)[0], 'incomplete')

    def test_a_new_folder_goes_only_while_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'new').mkdir()
            change = followup.FileChange(Path(folder), None, 'new', (Path(folder) / 'new').stat().st_ino)
            self.assertTrue(change.still())
            (Path(folder) / 'new' / 'kept.txt').write_text('mine')
            self.assertFalse(change.still())

    def test_a_page_moved_on_by_hand_is_left_alone(self):
        change = followup.PageChange(None, None, 1, 'https://a.test/', 'https://b.test/')
        with patch.object(followup.PageChange, 'url', return_value='https://c.test/'):
            self.assertFalse(change.still())
            self.assertEqual(followup.undo(desktop(), Done('x', report(), [], [change]))[0], 'unsupported')


class Session(unittest.TestCase):
    """run_goal with the loops replaced: what each follow-up runs, and what memory keeps."""

    def run_all(self, *goals, results=None):
        ran, mac = [], SimpleNamespace(text=SimpleNamespace(journal=None))
        results = dict(results or {})

        def fake(goal, desktop, **options):
            ran.append(goal)
            effect = results.get(goal, True)
            if effect:
                desktop.text.journal.append(Spot([], goal))
            out = report(effect=effect, words='cats' if 'cats' in goal else None)
            out['outcome'] = 'completed' if effect else 'unsupported'
            return out

        with patch.object(runtime, '_run', fake), patch.object(followup, 'scene', lambda d: followup.Scene()):
            reports = [runtime.run_goal(goal, mac) for goal in goals]
        return ran, reports, mac

    def test_again_runs_the_original(self):
        ran, reports, _ = self.run_all('scroll down', 'do that again', 'again')
        self.assertEqual(ran, ['scroll down'] * 3)

    def test_nothing_to_follow(self):
        ran, reports, _ = self.run_all('do that again', 'undo that', 'no, the second one')
        self.assertEqual((ran, [r['outcome'] for r in reports]), ([], ['unsupported'] * 3))

    def test_single_word_undo_falls_back_only_when_nothing_is_mine(self):
        ran, reports, mac = self.run_all('undo')
        self.assertEqual(ran, ['undo'])  # pressed Undo in the app, as before
        ran, reports, mac = self.run_all('type hi', 'undo')
        self.assertEqual((ran, reports[1]['outcome'], mac.memory), (['type hi'], 'completed', []))

    def test_undo_goes_back_one_command_at_a_time_and_again_redoes(self):
        ran, reports, mac = self.run_all('type a', 'type b', 'undo that', 'undo that', 'undo that', 'do that again')
        self.assertEqual([r['outcome'] for r in reports[2:5]], ['completed', 'completed', 'unsupported'])
        self.assertEqual(ran, ['type a', 'type b', 'type a'])

    def test_no_effect_is_nothing_to_undo(self):
        ran, reports, mac = self.run_all('type a', 'click purple', 'undo that', results={'click purple': False})
        self.assertEqual((reports[2]['outcome'], reports[2]['reason']), ('completed', 'Undid “type a”.'))

    def test_a_setting_picked_again_leaves_undo_for_the_one_before(self):
        mac = SimpleNamespace(text=SimpleNamespace(journal=None))

        def fake(goal, desktop, **options):
            change = Spot([], goal)
            if goal == 'select Canada':
                change.seal, change.kept = (lambda: False), True  # read back exactly as it was
            desktop.text.journal.append(change)
            return report()

        with patch.object(runtime, '_run', fake), patch.object(followup, 'scene', lambda d: followup.Scene()):
            runtime.run_goal('pick Canada', mac)
            runtime.run_goal('select Canada', mac)
            self.assertEqual(len(mac.memory), 1)
            self.assertEqual(runtime.run_goal('undo that', mac)['reason'], 'Undid “pick Canada”.')

    def test_an_unconfirmed_step_is_not_undone(self):
        # The scroll was sent but nothing was seen to move: undo must not turn the page back on trust.
        ran, mac = [], SimpleNamespace(text=SimpleNamespace(journal=None))

        def fake(goal, desktop, **options):
            ran.append(goal)
            desktop.text.journal.append(followup.WheelChange(desktop, None, 1, -1))
            return {**report(), 'outcome': 'unverified', 'verified': False, 'steps': [{'effect_sent': True, 'verified': False}]}

        with patch.object(runtime, '_run', fake), patch.object(followup, 'scene', lambda d: followup.Scene()):
            runtime.run_goal('scroll down', mac)
            outcome = runtime.run_goal('undo that', mac)['outcome']
        self.assertEqual((outcome, mac.memory), ('unsupported', []))

    def test_typing_again_or_instead_asks_jev_nothing(self):
        typed, mac = [], SimpleNamespace(text=SimpleNamespace(journal=None))

        def fake(goal, desktop, **options):
            change = followup.TextChange(None, None, 1, 'Dear ', (5, 0), 'Sam')
            change.seal = lambda: True
            desktop.text.journal.append(change)
            out = report()
            out['steps'][0]['decision']['semantic']['operation'] = 'TYPE_TEXT'
            return out

        def here(desktop, words):
            typed.append(words)
            change = followup.TextChange(None, None, 1, '', None, words)
            change.seal = lambda: True
            desktop.text.journal.append(change)

        with patch.object(runtime, '_run', fake), patch.object(followup, 'scene', lambda d: followup.Scene()), \
                patch.object(followup, 'type_here', here), patch.object(followup, 'undo', lambda *a: ('completed', '', True)):
            runtime.run_goal('type Sam', mac)
            again = runtime.run_goal('do that again', mac)
            instead = runtime.run_goal('no, I meant Alex', mac)
        self.assertEqual((typed, again['route'], again['goal'], instead['outcome']), (['Sam', 'Alex'], 'follow', 'do that again', 'completed'))

    def test_correction_undoes_then_runs_the_fixed_command(self):
        ran, reports, mac = self.run_all('search youtube for cats', 'no, I meant dogs')
        self.assertEqual(ran, ['search youtube for cats', 'search youtube for dogs'])
        self.assertEqual([d.goal for d in mac.memory], ['search youtube for dogs'])

    def test_a_correction_to_nothing_puts_the_first_choice_back(self):
        ran, reports, mac = self.run_all('search youtube for cats', 'no, I meant dogs', results={'search youtube for dogs': False})
        self.assertEqual(ran, ['search youtube for cats', 'search youtube for dogs', 'search youtube for cats'])
        self.assertIn('earlier choice was put back', reports[1]['reason'])

    def test_a_correction_whose_tries_changed_nothing_puts_the_first_choice_back(self):
        ran, mac = [], SimpleNamespace(text=SimpleNamespace(journal=None))

        def fake(goal, desktop, **options):
            ran.append(goal)
            if 'dogs' in goal:  # a scroll was sent looking for it, and nothing moved
                return {**report(), 'outcome': 'unverified', 'verified': False, 'steps': [{'effect_sent': True, 'verified': False}]}
            desktop.text.journal.append(Spot([], goal))
            return report(words='cats')

        with patch.object(runtime, '_run', fake), patch.object(followup, 'scene', lambda d: followup.Scene()):
            runtime.run_goal('search youtube for cats', mac)
            fixed = runtime.run_goal('no, I meant dogs', mac)
        self.assertEqual(ran, ['search youtube for cats', 'search youtube for dogs', 'search youtube for cats'])
        self.assertIn('earlier choice was put back', fixed['reason'])


if __name__ == '__main__':
    unittest.main()

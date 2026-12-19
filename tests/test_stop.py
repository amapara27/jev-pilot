import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import app.generic as generic
from app.desktop import MacDesktop
from app.models import ActionCandidate
from app.stop import GRACE_SECONDS, MOVES, CommandStop, Takeover, stopped
from app.text_input import TextInputError


class Hands:
    """Counters a test can advance, like the hardware's."""

    def __init__(self):
        self.keys = self.clicks = self.moves = 0
        self.asking = False
        self.stop = CommandStop(Event())
        self.watch = Takeover(self.stop, lambda: self.asking, read=lambda: (self.keys, self.clicks, self.moves))
        self.watch.reset(0)

    def look(self, now):
        self.watch.look(now)
        return self.stop.why


class StopTests(unittest.TestCase):
    def test_stopping_a_command_keeps_the_session(self):
        session = Event()
        stop = CommandStop(session)
        stop.stop('you pressed Stop')
        stop.stop('later')
        self.assertEqual((stop.is_set(), session.is_set(), stop.why), (True, False, 'you pressed Stop'))
        other = CommandStop(session)
        other.set()  # Control-C
        self.assertTrue(session.is_set() and other.is_set())

    def test_taking_over(self):
        for field, why in (('keys', 'you used the keyboard'), ('clicks', 'you clicked')):
            hands = Hands()
            self.assertEqual(hands.look(0.1), '')
            setattr(hands, field, 1)
            self.assertEqual(hands.look(0.2), why)

    def test_only_a_deliberate_move_counts(self):
        hands = Hands()
        hands.moves = 50  # still letting go of the mouse
        self.assertEqual(hands.look(GRACE_SECONDS / 2), '')
        for tick in range(20):  # a bump now and then
            hands.moves += 1
            self.assertEqual(hands.look(1 + tick * 0.2), '')
        hands.moves += MOVES
        self.assertEqual(hands.look(5), 'you moved the mouse')

    def test_answering_an_approval_is_not_taking_over(self):
        hands = Hands()
        hands.asking, hands.clicks, hands.moves = True, 1, 90
        self.assertEqual(hands.look(3), '')
        hands.asking = False
        hands.moves += 30
        self.assertEqual(hands.look(3.1), '')
        hands.keys += 1
        self.assertEqual(hands.look(3.2), 'you used the keyboard')

    def test_nothing_is_sent_once_stopped(self):
        desktop, sent = MacDesktop.__new__(MacDesktop), []
        desktop.cancel_event = CommandStop(Event())
        desktop.cancel_event.stop('you clicked')
        for kind in ('GENERIC', 'OPEN_APP', 'PRESS_CONTROL', 'KEYBOARD_ACTION', 'TYPE_TEXT'):
            with patch.object(generic, 'execute', lambda *a: sent.append(a)), self.assertRaises(TextInputError) as caught:
                desktop.execute(ActionCandidate('a', kind, {'bundle_identifier': 'x'}, 'Do it.'))
            self.assertFalse(caught.exception.effect_sent)
        self.assertEqual(sent, [])

    def test_the_report_says_what_was_done(self):
        step = lambda text, sent, verified: {'effect_sent': sent, 'verified': verified,
                                             'decision': {'selected_candidate': {'description': text}}}
        report = {'steps': [step('Open Notes.', True, True), step("Press 'New'.", False, False)]}
        self.assertEqual(stopped(report, 'you clicked')['reason'], 'Stopped because you clicked. Already done: Open Notes.')
        self.assertEqual(report['outcome'], 'cancelled')
        self.assertIn('Nothing was done', stopped({'steps': []}, 'you said stop')['reason'])
        self.assertIn('may not have finished', stopped({'steps': [step('Type.', True, False)]}, 'you clicked')['reason'])


if __name__ == '__main__':
    unittest.main()

"""Proof that a click did something, and the choices made before one."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import generic, runtime, targeting, transfer, verification
from app.find import find_request
from app.runtime import goal_report
from app.semantics import SemanticError
from app.text_input import expected_after
from app.verification import Settled, contents
from app.web_navigation import web_url_matches

from test_generic import Client, element
from test_transfer import Mac, box


class Text:
    """Accessibility nodes are dictionaries."""

    ax = None

    def read(self, node, name):
        return (node or {}).get(name)

    def read_many(self, node, names):
        return [node.get(name) for name in names]

    def application(self, pid):
        return {}

    def equal(self, a, b):
        return a is b


def label(value):
    return {'AXRole': 'AXStaticText', 'AXValue': value}


def view(*elements, bundle='com.apple.Safari', pages=({},)):
    return {'pid': 1, 'bundle': bundle, 'name': 'Safari', 'browser': True, 'elements': list(elements), 'pages': list(pages),
            'window': None, 'diagnostics': {}}


def loop(goal, views, client):
    """Run the loop over the given screens; the last one stays. Returns the report and the labels pressed."""

    screens, pressed = list(views), []
    desktop = SimpleNamespace(text=Text())
    desktop.execute = lambda action: pressed.append(action.parameters.get('label') or action.parameters.get('command'))
    look = lambda d: screens.pop(0) if len(screens) > 1 else screens[0]
    with patch.object(generic, 'observe', look), patch.object(generic, 'digest', lambda *a: {}), patch.object(generic, '_apps', lambda *a: {}), \
            patch.object(generic, 'proof', lambda *a: None), patch.object(generic, 'changed', lambda *a: (True, ['target'])), \
            patch.object(generic, 'sleep', lambda s: None):
        report = generic.run(goal_report(goal), goal, desktop, ask=client, approve=lambda a: True)
    return report, pressed


class EffectTests(unittest.TestCase):
    def test_a_change_counts_only_once_it_stays(self):
        clock = SimpleNamespace(now=0.0)
        value, time = label('0'), label('1:03')
        window = {'AXRole': 'AXWindow', 'AXChildren': [value, time]}
        with patch.object(verification, 'monotonic', lambda: clock.now):
            settled = Settled(Text(), window)
            time['AXValue'] = '1:04'  # a video playing on is not an effect
            clock.now = 1
            self.assertFalse(settled.changed() or settled.changed())
            for tick in range(5):  # an advert or a loading page keeps moving
                value['AXValue'], clock.now = f'loading {tick}', clock.now + 0.2
                self.assertFalse(settled.changed())
            clock.now += 0.3
            self.assertTrue(settled.changed())
            value['AXValue'] = '0'  # back where it started
            self.assertFalse(settled.changed())

    def test_a_reading_cut_short_proves_nothing(self):
        ticks = iter(range(100))
        with patch.object(verification, 'monotonic', lambda: next(ticks)):
            self.assertIsNone(contents(Text(), {'AXRole': 'AXWindow', 'AXChildren': [label('a')]}))
        settled = Settled(Text(), None)
        self.assertFalse(settled.changed())

    def test_a_ticked_menu_item_is_already_on(self):
        item = element('e0', 'View › Sort By › Name', 'AXMenuItem', web=False)
        for mark, expected in (('✓', (True, ['already_on'])), ('None', (False, []))):
            facts = {'target': ('AXMenuItem', mark)}
            with patch.object(generic, 'digest', lambda *a: facts):
                self.assertEqual(generic.changed(None, {}, item, facts, seconds=0.01), expected)

    def test_an_address_may_gain_a_slash_but_not_change(self):
        self.assertTrue(web_url_matches('https://pypi.org/project/x', 'https://pypi.org/project/x/'))
        for other in ('https://pypi.org/project/xy', 'https://pypi.org/project', 'https://pypi.org/project/x/?q=1'):
            self.assertFalse(web_url_matches('https://pypi.org/project/x', other), other)

    def test_typing_after_a_draft(self):
        draft = SimpleNamespace(bundle_id='com.anthropic.claudefordesktop', value='one\n', selection=(3, 0))
        self.assertEqual(expected_after(draft, ' two'), 'one two')
        note = SimpleNamespace(bundle_id='com.apple.Notes', value='one\n', selection=(3, 0))
        self.assertEqual(expected_after(note, ' two'), 'one two\n')


class ChoiceTests(unittest.TestCase):
    def test_a_short_name_is_still_a_name(self):
        for goal, name in (('click 7', '7'), ('click seven', '7'), ('press OK.', 'OK'), ('click the x button', 'X'), ('tap on 7 and then wait', '7')):
            self.assertTrue(generic.called(goal, name), goal)
        for goal, name in (('click 7', '17'), ('click 7', '7 items'), ('type "click 7"', '7'), ('open 7', '7')):
            self.assertFalse(generic.called(goal, name), goal)

    def test_an_exact_name_beats_a_shared_word(self):
        client = Client(verb='PRESS', finishes='done_after')
        report, pressed = loop('click release history', [view(element('e0', 'Clear History'), element('e1', 'Release history'))], client)
        self.assertEqual((report['outcome'], pressed), ('completed', ['Release history']))
        self.assertNotIn('Clear History', str(client.sent))  # only what was named leaves the Mac

    def test_a_click_on_nothing_asks_nobody(self):
        client = Client()
        report, pressed = loop('click purple', [view(element('e0', 'Private diary'))], client)
        self.assertEqual((report['outcome'], pressed, client.sent), ('unsupported', [], None))

    def test_a_control_still_being_drawn_is_waited_for(self):
        early = view(element('e0', 'Video Viewer'))
        late = view(element('e0', 'Video Viewer'), element('e1', 'Play'))
        client = lambda state, questions: Client(verb='PRESS', finishes='done_after', target_PRESS=(
            'e1' if 'e1' in state['semantic_options']['targets'] else 'e0'))(state, questions)
        report, pressed = loop('play the video', [early, late], client)
        self.assertEqual((report['outcome'], pressed), ('completed', ['Play']))

    def test_click_7_without_badges_may_name_a_control(self):
        with self.assertRaises(SemanticError) as raised:
            targeting.numbered_item(SimpleNamespace(numbers=None), None, 7)
        self.assertTrue(raised.exception.handoff)
        with self.assertRaises(SemanticError) as raised:  # shown, but no such number: never guess
            targeting.numbered_item(SimpleNamespace(numbers=(None, None, 0, [])), None, 7)
        self.assertFalse(raised.exception.handoff)

    def test_the_message_field_can_be_a_name(self):
        boxes = [box('To', 'AXTextField'), box('Subject', 'AXTextField'), box('Message')]
        mac = Mac(boxes, arrives='com.apple.TextEdit')
        mac.run('copy this and paste it in the message field in TextEdit')
        self.assertEqual([where for where, _ in mac.typed], ['Message'])
        self.assertEqual(transfer.transfer_request('copy this and paste it in the message box in Claude').hint, 'message')

    def test_find_the_words(self):
        tried = []
        with patch('app.find.matches', lambda phrase, pieces: tried.append(phrase) or []):
            finder = SimpleNamespace(request=find_request('find the words 365 days'), scan=lambda: [])
            generic.Finder.look(finder)
        self.assertEqual(tried, ['the words 365 days', '365 days'])


if __name__ == '__main__':
    unittest.main()

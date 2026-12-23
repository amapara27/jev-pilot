from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.generic import Element, amount, build_action, decide, eligible, named, ordinal, policy, site_url, spans
from app.semantics import extract_payloads, required_workflow_operations
from app.runtime import route
from app import generic, runtime
from scripts import replay


def answer(choice, criteria, confidence=0.95):
    return SimpleNamespace(choice=choice, confidence=confidence,
                           probabilities={key: float(key == choice) for key in criteria})



class Wanted(unittest.TestCase):
    def test_which_way_a_checkbox_should_end(self):
        from app.generic import _wanted
        for goal, way in (('check the remember me box', True), ('uncheck it', False), ('turn off wifi', False),
                          ('click Remember me', None), ('type "check this"', None)):
            self.assertIs(_wanted(goal), way, goal)

class Client:
    """Answers with fixed choices and records what would leave the Mac."""

    def __init__(self, **choices):
        self.choices, self.sent = choices, None

    def __call__(self, state, questions):
        self.sent = state
        picks = {name: answer(self.choices.get(name, next(iter(q.criteria))), q.criteria) for name, q in questions.items()}
        return SimpleNamespace(choices=picks, model='test', request_id=None, usage=None), 1


def element(id, label, role='AXButton', verbs=('PRESS',), web=True, area='page'):
    return Element(id, role, label, area, verbs, 1, 'com.apple.Safari', object(), object(), web=web)


VIEW = {'pid': 1, 'bundle': 'com.apple.Safari', 'name': 'Safari', 'browser': True, 'elements': [
    element('e0', 'Pause (k)'), element('e1', 'Close Other Tabs', 'AXMenuItem', area='menu bar', web=False),
    element('e2', 'Search', 'AXTextField', ('TYPE', 'CLEAR')), element('e3', 'Subscribe'), element('e4', 'Sign out')]}


class Generic(unittest.TestCase):
    def test_spans_are_exact_words(self):
        goal = 'look up python decorators.'
        texts = {p['text'] for key, p in spans(goal).items() if key != 'none'}
        self.assertIn('python decorators', texts)
        self.assertTrue(all(goal[p['start']:p['end']] == p['text'] for key, p in spans(goal).items() if key != 'none'))

    def test_naming_and_safety(self):
        self.assertTrue(named('stop generating', 'Stop response'))
        self.assertFalse(named('stop generating', 'Subscribe'))
        desktop = SimpleNamespace(default_browser=lambda: 'com.apple.Safari')
        verdicts = {}
        for target, goal in {'e0': 'pause the video', 'e3': 'pause the video', 'e1': 'close the other tabs',
                             'e4': 'sign out please', 'e2': 'clear the search box'}.items():
            verb = 'CLEAR' if target == 'e2' else 'PRESS'
            verdicts[target] = policy(build_action(goal, verb, target, None, VIEW, desktop, {}), 0.95)
        self.assertEqual(verdicts, {'e0': 'allow', 'e3': 'confirm', 'e1': 'confirm', 'e4': 'confirm', 'e2': 'allow'})

    def test_decision_sends_facts_not_handles(self):
        client = Client(verb='OPEN_SEARCH', target_OPEN_SEARCH='site_google')
        goal = 'look up python decorators'
        span = next(k for k, p in spans(goal).items() if p.get('text') == 'python decorators')
        client.choices['payload'] = span
        verb, target, payload, payloads, decision = decide(goal, VIEW, [], [], client, {'com.apple.Notes': 'Notes'})
        self.assertEqual((verb, target, payloads[payload]['text']), ('OPEN_SEARCH', 'site_google', 'python decorators'))
        self.assertNotIn('DONE', client.sent['semantic_options']['verbs'])  # nothing verified yet
        self.assertEqual(client.sent['semantic_options']['targets']['e0'],
                         {'scope': 'control', 'role': 'Button', 'label': 'Pause (k)', 'area': 'page'})
        action = build_action(goal, verb, target, payloads[payload]['text'], VIEW,
                              SimpleNamespace(default_browser=lambda: 'com.apple.Safari'), {})
        self.assertEqual(action.parameters['url'], 'https://www.google.com/search?q=python+decorators')
        self.assertEqual(policy(action, 0.95), 'allow')

    def test_fewer_requests(self):
        # Nothing left to choose after a verified step: DONE without a request.
        client = Client()
        verb, *_, decision = decide('make it bold', {**VIEW, 'elements': []}, [{'verb': 'PRESS'}], ['GENERIC_PRESS'],
                                    client, {}, withheld={'KEY'})
        self.assertEqual((verb, decision, client.sent), ('DONE', None, None))
        # The first request also asks whether the chosen step finishes the request; it rides along, never gates.
        client = Client(verb='PRESS', target_PRESS='e0', finishes='done_after')
        verb, target, *_, decision = decide('pause the video', VIEW, [], [], client, {})
        self.assertEqual((verb, target, decision.probabilities['finishes']['done_after']), ('PRESS', 'e0', 1.0))
        self.assertNotIn('finishes', decision.factor_confidences)

    def test_recorded_decision_replays(self):
        client = Client(verb='PRESS', target_PRESS='e0')

        def request(state, questions, **_):
            return client(state, questions)

        with tempfile.TemporaryDirectory() as folder, patch('scripts.replay.request_choices', request):
            path = Path(folder) / 'run.jsonl'
            with replay.recording(path, SimpleNamespace(group='generic', id='generic.media.pause')):
                ask = lambda state, questions: runtime.request_choices(state, questions)
                generic.decide('pause the video', VIEW, [], [], ask, {})
            record = json.loads(path.read_text())
            self.assertEqual(record['result'], {'step': 'PRESS', 'target': 'e0', 'text': None, 'safety': 'allow'})
            with redirect_stdout(io.StringIO()):
                self.assertEqual(replay.main([str(path)]), 0)
                with patch.object(generic, 'policy', lambda *a, **k: 'confirm'):
                    self.assertEqual(replay.main([str(path)]), 1)  # a safety change shows up
            with replay.recording(path, SimpleNamespace(group='agents', id='agents.codex.draft')):
                generic.decide('pause the video', VIEW, [], [], client, {})
            self.assertEqual(len(path.read_text().splitlines()), 1)  # private chats are never recorded

    def test_exact_checks(self):
        # A tiny accessibility tree: an app whose window holds two tabs, plus a slider and an unfamiliar button.
        tabs = [{'AXRole': 'AXRadioButton', 'AXSubrole': 'AXTabButton', 'AXValue': n == 0} for n in range(2)]
        window = {'AXRole': 'AXWindow', 'AXChildren': tabs}
        text = SimpleNamespace(read=lambda node, name: (node or {}).get(name), application=lambda pid: {'AXFocusedWindow': window})
        desktop = SimpleNamespace(text=text)

        def check(verb, node, role='AXMenuItem', label=''):
            return generic.proof(desktop, VIEW, verb, Element('e', role, label, '', (), 1, '', node, window), None)

        new, following = check('PRESS', {}, label='File › New Tab'), check('PRESS', {}, label='Window › Show Next Tab')
        window['AXTitle'] = 'Something else changed'
        self.assertFalse(new() or following())  # the old "anything changed" rule would have passed
        tabs[0]['AXValue'], tabs[1]['AXValue'] = False, True
        self.assertTrue(following())
        tabs.append(dict(tabs[0]))
        self.assertTrue(new())
        slider = {'AXValue': 30.0}
        back = check('DECREMENT', slider, 'AXSlider')
        slider['AXValue'] = 31.0  # the video simply played on
        self.assertFalse(back())
        slider['AXValue'] = 20.0
        self.assertTrue(back())
        self.assertIsNone(check('PRESS', {}, 'AXButton', 'Subscribe'))

    def test_request_parsing(self):
        self.assertEqual((ordinal('click the second one'), ordinal('scroll to the top')), (2, None))
        self.assertTrue(eligible('click the second one'))
        self.assertFalse(eligible('click save'))
        self.assertEqual((amount('skip ahead ten seconds'), amount('go back 2 minutes'), amount('turn it down')), (10, 120, None))
        self.assertFalse(named('find pricing on this page', 'Reload this page'))
        self.assertTrue(named('skip ahead ten seconds', 'Seek slider'))
        self.assertEqual(extract_payloads('find pricing on this page')['span_0']['text'], 'pricing')
        self.assertEqual(required_workflow_operations('open youtube and search for lofi beats'), {'OPEN_WEBSITE', 'SEARCH_WEB'})
        self.assertIn('/maps/dir/', site_url('maps', 'the airport', 'directions to the airport'))

    def test_routing(self):
        finder = SimpleNamespace(frontmost=lambda: SimpleNamespace(bundleIdentifier=lambda: 'com.apple.finder'))
        safari = SimpleNamespace(frontmost=lambda: SimpleNamespace(bundleIdentifier=lambda: 'com.apple.Safari'))
        for goal, front, expected in (
                ('pause the video', safari, 'generic'), ('search for best pizza near me', safari, 'generic'),
                ('search for jevneedle', finder, 'fast'), ('copy', safari, 'fast'), ('next tab', safari, 'fast'),
                ('click save', safari, 'click'), ('click the second one', safari, 'fast'),
                ('show numbers', safari, 'local'), ('delete this note', safari, 'blocked'), ('', safari, 'fast')):
            self.assertEqual(route(goal, front), expected, goal)
        self.assertIn('destination=the+airport', site_url('directions', 'the airport'))


if __name__ == '__main__':
    unittest.main()

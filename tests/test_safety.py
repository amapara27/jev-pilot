import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import app.generic as generic
from app.generic import Element, _private, _type, _unchanged, build_action, named, policy
from app.models import ActionCandidate
from app.runtime import goal_report
from app.semantics import SemanticMenu
from app.safety import COMMITTING_LABEL, disposition, requires_confirmation
from app.text_input import TextInputError

BLANK = SimpleNamespace(read=lambda node, name: None, read_many=lambda node, names: [None] * len(names))  # a window with nothing readable in it


def key(command, bundle):
    return ActionCandidate('k', 'KEYBOARD_ACTION', {'command': command, 'bundle_identifier': bundle}, '')


def element(id, label, role='AXButton', verbs=('PRESS',), bundle='com.apple.TextEdit', **state):
    return Element(id, role, label, 'window', verbs, 1, bundle, object(), object(), state, web=False)


def view(bundle, *elements, pid=1):
    return {'pid': pid, 'bundle': bundle, 'name': 'App', 'browser': False, 'window': object(), 'pages': [],
            'diagnostics': {}, 'elements': list(elements)}


class FakeText:
    """AX reads from a dict per node; records writes."""

    def __init__(self, attributes, safe=True):
        self.attributes, self.safe, self.inserted = attributes, safe, []
        self.ax = SimpleNamespace(AXUIElementSetAttributeValue=lambda *a: 0)

    def read(self, node, name):
        return self.attributes.get(name)

    def safe_ancestry(self, node):
        return self.safe

    def insert(self, *args):
        self.inserted.append(args)


@dataclass
class Decision:
    confidence: float = 0.99
    selected_candidate: object = None
    probabilities: dict = None

    def to_dict(self):
        return {}


class Safety(unittest.TestCase):
    def test_terminals_never_take_keys_or_generic_typing(self):
        for bundle in ('com.apple.Terminal', 'com.googlecode.iterm2', 'com.cmuxterm.app', 'com.mitchellh.ghostty'):
            self.assertEqual(disposition(key('enter', bundle), 0.99), 'deny', bundle)
            typing = build_action('type ls', 'TYPE', 'e0', 'ls', view(bundle, element('e0', 'Shell', 'AXTextArea', ('TYPE',), bundle)),
                                  None, {})
            self.assertEqual(policy(typing, 0.99), 'deny', bundle)

    def test_enter_asks_where_it_sends(self):
        self.assertTrue(requires_confirmation(key('enter', 'com.tinyspeck.slackmacgap')))
        self.assertTrue(requires_confirmation(key('enter', 'com.apple.MobileSMS')))
        self.assertFalse(requires_confirmation(key('enter', 'com.apple.TextEdit')))
        # An unlisted Electron chat: its composer is web content, so the generic loop asks too.
        composer = Element('e0', 'AXTextArea', 'Message', 'page', ('TYPE',), 1, 'com.example.chat', object(), object(),
                           {'focused': True}, web=True)
        action = build_action('press enter', 'KEY', 'key_enter', None, view('com.example.chat', composer), None, {})
        self.assertTrue(action.parameters['requires_confirmation'])

    def test_dictated_words_never_name_a_control(self):
        for goal in ('type "archive this" into notes', "type 'archive this' into notes", 'type “archive this” into notes'):
            self.assertFalse(named(goal, 'Archive'), goal)
        self.assertTrue(named('archive this email', 'Archive'))

    def test_irreversible_labels_always_ask(self):
        for label in ('Cancel subscription', 'Leave group', 'Empty Bin', 'Archive', 'End call', 'Deactivate account'):
            self.assertTrue(COMMITTING_LABEL.search(label), label)
        self.assertFalse(COMMITTING_LABEL.search('Format › Font › Bold'))
        notes = view('com.apple.TextEdit', element('e0', 'Body', 'AXTextArea', ('TYPE', 'CLEAR')))
        self.assertEqual(policy(build_action('clear the body', 'CLEAR', 'e0', None, notes, None, {}), 0.99), 'confirm')

    def test_labels_drop_personal_data(self):
        cases = {'Inbox - jane.doe@gmail.com - Gmail': 'Inbox - an address - Gmail', 'localhost:3000': 'this site',
                 '192.168.1.20:8080': 'this site', 'app.notion.so': 'this site', 'https://x.com/a': 'this site',
                 'Call 4805551234': 'Call #', 'notes.txt': 'notes.txt', str(generic.Path.home() / 'Documents'): '~/Documents'}
        for raw, sent in cases.items():
            self.assertEqual(_private(raw), sent)

    def test_a_relabeled_or_repointed_node_is_not_what_was_approved(self):
        button = element('e0', 'Archive')
        button.sig = ('Archive', '')
        self.assertTrue(_unchanged(FakeText({'AXRole': 'AXButton', 'AXTitle': 'Archive'}), button))
        self.assertFalse(_unchanged(FakeText({'AXRole': 'AXButton', 'AXTitle': 'Send payment'}), button))
        link = element('e1', 'Docs', 'AXLink')
        link.url = 'https://example.com/docs'
        moved = SimpleNamespace(absoluteString=lambda: 'https://evil.example/login')
        self.assertFalse(_unchanged(FakeText({'AXRole': 'AXLink', 'AXURL': moved}), link))

    def test_typing_refuses_secure_fields(self):
        text = FakeText({}, safe=False)
        desktop = SimpleNamespace(text=text, generic_view={'pid': 1})
        text.application = lambda pid: object()
        with self.assertRaises(TextInputError):
            _type(desktop, element('e0', 'Password', 'AXTextField', ('TYPE',)), 'hunter2')
        self.assertEqual(text.inserted, [])

    def test_loop_stops_when_another_app_comes_forward(self):
        views = iter([view('com.apple.TextEdit', element('e0', 'Bold')), view('com.tinyspeck.slackmacgap', pid=2)])
        sent = []
        desktop = SimpleNamespace(execute=sent.append, text=BLANK)
        decision = Decision(probabilities={})
        with patch.object(generic, 'observe', lambda d: next(views)), \
                patch.object(generic, 'decide', lambda *a, **k: ('PRESS', 'e0', 'none', {'none': {}}, decision)), \
                patch.object(generic, 'digest', lambda *a: {}), \
                patch.object(generic, 'changed', lambda *a: (True, ['target'])), \
                patch.object(generic, 'proof', lambda *a: None), \
                patch.object(generic, '_apps', lambda *a: {}):
            report = generic.run(goal_report('make it bold'), 'make it bold', desktop, ask=None, approve=lambda a: True)
        self.assertEqual((report['outcome'], len(sent)), ('incomplete', 1))
        self.assertIn('front app changed', report['reason'])


    def test_a_renamed_control_is_chosen_and_approved_again_once(self):
        for changes, outcome in ((1, 'completed'), (2, None)):
            labels, asked, tries = iter(['Send all', 'Send one', 'Send two']), [], []
            desktop = SimpleNamespace(text=BLANK)

            def execute(action):
                tries.append(action)
                if len(tries) <= changes:
                    raise generic.Relabeled('changed')

            desktop.execute = execute
            answer = ('PRESS', 'e0', 'none', {'none': {}}, Decision(probabilities={'finishes': {'done_after': 1.0}}))
            with patch.object(generic, 'observe', lambda d: view('com.apple.TextEdit', element('e0', next(labels)))), \
                    patch.object(generic, 'decide', lambda *a, **k: answer), patch.object(generic, 'digest', lambda *a: {}), \
                    patch.object(generic, 'changed', lambda *a: (True, ['target'])), \
                    patch.object(generic, 'proof', lambda *a: None), patch.object(generic, '_apps', lambda *a: {}):
                run = lambda: generic.run(goal_report('tidy up'), 'tidy up', desktop, ask=None,
                                          approve=lambda action: asked.append(action.description) or True)
                if outcome:
                    report = run()
                    self.assertEqual((report['outcome'], [s['effect_sent'] for s in report['steps']]), (outcome, [False, True]))
                else:
                    self.assertRaises(generic.Relabeled, run)
            self.assertEqual(len(tries), 2)
            self.assertEqual(len(set(asked)), 2)  # the new name was asked about, not assumed

    def test_the_pressed_element_comes_from_the_scan_jev_saw(self):
        # The page shows placeholders, then its results; e0 is a different control in each scan.
        result = element('e0', 'Big Buck Bunny', 'AXLink')
        result.state['position'] = 1
        early, late = view('com.apple.Safari', element('e0', 'Subscribe')), view('com.apple.Safari', result)
        early['pages'] = late['pages'] = [object()]
        views, pressed = iter([early, early, early, late, late, late]), []
        desktop = SimpleNamespace(text=SimpleNamespace(read=lambda node, name: None))
        desktop.execute = lambda action: pressed.append(next(
            e.label for e in desktop.generic_view['elements'] if e.id == action.parameters['element_id']))
        answer = ('PRESS', 'e0', 'none', {'none': {}}, Decision(probabilities={}))
        with patch.object(generic, 'observe', lambda d: next(views)), patch.object(generic, 'decide', lambda *a, **k: answer), \
                patch.object(generic, 'digest', lambda *a: {}), patch.object(generic, 'proof', lambda *a: None), \
                patch.object(generic, 'changed', lambda *a: (True, ['url'])), patch.object(generic, '_apps', lambda *a: {}), \
                patch.object(generic, 'sleep', lambda s: None):
            generic.run(goal_report('play the first video'), 'play the first video', desktop, ask=None, approve=lambda a: True)
        self.assertEqual(pressed, ['Big Buck Bunny'])

    def test_a_request_that_was_entirely_the_query_ends_there(self):
        for goal, query, outcome in (("what's the weather", "what's the weather", 'completed'),
                                     ("what's the weather", 'the weather', 'incomplete'),
                                     ('play lofi beats', 'play lofi beats', 'incomplete')):
            # A second observation would find another app in front, which stops the loop as incomplete.
            views = iter([view('com.apple.Safari'), view('com.tinyspeck.slackmacgap', pid=2)])
            desktop = SimpleNamespace(execute=lambda action: None, default_browser=lambda: 'com.apple.Safari')
            answer = ('OPEN_SEARCH', 'site_google', 'span', {'span': {'text': query}}, Decision(probabilities={}))
            with patch.object(generic, 'observe', lambda d: next(views)), patch.object(generic, 'decide', lambda *a, **k: answer), \
                    patch.object(generic, 'digest', lambda *a: {}), patch.object(generic, 'proof', lambda *a: None), \
                    patch.object(generic, 'changed', lambda *a: (True, ['target'])), patch.object(generic, '_apps', lambda *a: {}):
                report = generic.run(goal_report(goal), goal, desktop, ask=None, approve=lambda a: True)
            self.assertEqual(report['outcome'], outcome)


    def test_a_result_named_by_position_opens_without_asking(self):
        def verdict(goal, label, url):
            target = {'scope': 'control', 'label': label, 'url': url, 'in_web': True, 'bundle_identifier': 'com.apple.Safari'}
            menu = SemanticMenu(goal, {'none': {}, 'link': target}, {'none': {}})
            return disposition(menu.resolve('PRESS_CONTROL', 'link', 'none')[1], 0.95)

        self.assertEqual(verdict('open the first result', 'Alan Turing', 'https://example.org/turing'), 'allow')
        self.assertEqual(verdict('open the first result', 'Sign out', 'https://example.org/'), 'confirm')
        self.assertEqual(verdict('open the first result', 'Account', 'https://example.org/logout'), 'confirm')
        self.assertEqual(verdict('open the page', 'Alan Turing', 'https://example.org/turing'), 'confirm')
        # The generic loop agrees, even when Jev is unsure; other unsure steps and risky links still ask.
        for goal, label, expected in (('open the first result', 'Alan Turing', 'allow'), ('open the first result', 'Sign out', 'confirm'),
                                      ('open the second result', 'Second thing', 'confirm')):
            link = element('e0', label, 'AXLink')
            link.state['position'] = 1
            action = build_action(goal, 'PRESS', 'e0', None, view('com.apple.Safari', link), None, {})
            self.assertEqual(generic.judge(goal, link, action, 0.6), expected)

class Errors(unittest.TestCase):
    def test_no_network_says_so(self):
        from typesafe_sdk import TypeSafeAPIConnectionError, TypeSafeAPITimeoutError
        from app.decision import _provider_error
        for error in (TypeSafeAPIConnectionError(), TypeSafeAPITimeoutError(5)):
            self.assertIn('check your internet connection', str(_provider_error(error)))

    def test_no_accessibility_names_setup(self):
        desktop = SimpleNamespace(frontmost=lambda: SimpleNamespace(processIdentifier=lambda: 1, bundleIdentifier=lambda: 'x'),
                                  text=SimpleNamespace(ax=SimpleNamespace(AXIsProcessTrusted=lambda: False)))
        with self.assertRaisesRegex(TextInputError, 'jvpilot setup'):
            generic.observe(desktop)


if __name__ == '__main__':
    unittest.main()

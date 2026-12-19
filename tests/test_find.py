import unittest
from types import SimpleNamespace
from unittest.mock import patch

import app.find as find
import app.generic as generic
from app.find import Find, Finder, ambiguous, find_request, match_text, matches
from app.runtime import goal_report


class Node:
    """A fake Accessibility element with a frame in page coordinates."""

    def __init__(self, role, value=None, top=0, height=20, children=(), title=None, width=400, **extra):
        self.facts = {'AXRole': role, 'AXValue': value, 'AXTitle': title, 'AXChildren': list(children), **extra}
        self.top, self.height, self.width = top, height, width
        for child in children:
            child.facts['AXParent'] = self


class Window:
    """A window 400 points tall whose one scroll area has a settable bar; `load` adds content near the end."""

    def __init__(self, nodes, content=2000, covered=lambda y: False, load=None):
        self.offset, self.content, self.covered, self.load = 0, content, covered, load
        self.bar = Node('AXScrollBar')
        self.document = Node('AXGroup', height=content, children=nodes)
        self.area = Node('AXScrollArea', height=400, children=[self.document, self.bar], AXVerticalScrollBar=self.bar)
        self.window = Node('AXWindow', height=400, children=[self.area], title='Window')
        self.moves = 0
        ax = SimpleNamespace(AXUIElementSetAttributeValue=self.set, AXUIElementCopyElementAtPosition=self.hit,
                             AXUIElementPerformAction=lambda *a: 0)
        text = SimpleNamespace(read=self.read, equal=lambda a, b: a is b, ax=ax, application=lambda pid: None, settable=lambda *a: True)
        interactions = SimpleNamespace(geometry=self.geometry, scrollbar=lambda area, name: area.facts.get(name))
        self.desktop = SimpleNamespace(text=text, interactions=interactions)
        element = SimpleNamespace(element=self.area, web=False, role='AXScrollArea', verbs=('SCROLL_UP', 'SCROLL_DOWN'))
        self.view = {'window': self.window, 'pages': [], 'browser': False, 'bundle': 'com.apple.TextEdit', 'pid': 1, 'elements': [element]}

    def read(self, node, name):
        return self.offset / (self.content - 400) if node is self.bar and name == 'AXValue' else node.facts.get(name)

    def set(self, node, name, value):
        self.offset, self.moves = value * (self.content - 400), self.moves + 1
        if self.load and value > 0.95:
            self.load, nodes = None, self.load
            self.document.facts['AXChildren'] += nodes
            for node in nodes:
                node.facts['AXParent'] = self.document
        return 0

    def top(self, node):
        return node.top if node in (self.window, self.area) else node.top - self.offset

    def geometry(self, node, name, kind):
        return (0.0, float(self.top(node))) if name == 'AXPosition' else (float(node.width), float(node.height))

    def hit(self, application, x, y, _):
        if self.covered(y):
            return 0, self.window
        return 0, next((n for n in self.document.facts['AXChildren'] if self.top(n) <= y < self.top(n) + n.height), self.document)

    def find(self, phrase, then='', cancelled=lambda: False, guard=lambda: None):
        finder = Finder(self.desktop, self.view, Find(phrase, then=then), wheel=lambda *a: None, guard=guard, cancelled=cancelled)
        with patch.object(find, 'sleep', lambda s: None), patch.object(find, 'REVEAL_SECONDS', 0.02):
            return (*finder.run(), finder)


class Rows(dict):
    """Attributes of a list that publishes only the rows in view."""

    def __init__(self, window, rows, facts):
        super().__init__(facts)
        self.window, self.rows = window, rows

    def get(self, name, default=None):
        if name == 'AXChildren':
            return [row for row in self.rows if -20 < row.top - self.window.offset < 400]
        return super().get(name, default)

    def __getitem__(self, name):
        return self.get(name)


def text(value, top, **extra):
    return Node('AXStaticText', value, top, **extra)


class FindTests(unittest.TestCase):
    def test_requests(self):
        for goal, phrase, then in (
                ('find the refund policy', 'the refund policy', ''), ('Scroll until you see pricing.', 'pricing', ''),
                ('find the pricing link and click it', 'the pricing link', 'click it'),
                ('find terms and conditions', 'terms and conditions', ''), ('find "save and open"', 'save and open', '')):
            request = find_request(goal)
            self.assertEqual((request.phrase, request.then), (phrase, then), goal)
        for goal in ('find pricing on this page', 'find my resume in Finder', 'find cats on youtube', 'scroll down',
                     'scroll to the bottom', 'find out the weather', 'type find the refund policy'):
            self.assertIsNone(find_request(goal), goal)

    def test_words_not_meaning(self):
        self.assertEqual(match_text('the refund policy', 'Refund Policy')[0], 0)
        self.assertEqual(match_text('the refund policy', 'Read our policy on refunds today')[0], 2)
        for other in ('money-back guarantee', 'refundable policyholder', 'refund ' + 'x ' * 20 + 'policy', 'policy'):
            self.assertIsNone(match_text('the refund policy', other), other)

    def test_a_paragraph_split_by_a_link_is_one_text(self):
        pieces = [find.Piece(None, 'AXStaticText', value, (), None, True, block) for value, block in
                  (('our policy on ', 1), ('refunds', 1), ('policy', 2), ('refund', 3))]
        found = matches('refund policy', pieces)
        self.assertEqual([len(m.pieces) for m in found], [2])

    def test_finds_scrolls_and_proves(self):
        window = Window([text('Intro', 0), text('Refund policy', 1500)])
        match, _, finder = window.find('refund policy')
        self.assertEqual(match.pieces[0].value, 'Refund policy')
        self.assertTrue(finder.sent and 0 <= 1500 - window.offset <= 380)

    def test_text_already_in_view_moves_nothing(self):
        window = Window([text('Refund policy', 100), text('Refund policy', 1500)])
        match, _, finder = window.find('refund policy')
        self.assertTrue(match is not None and not finder.sent and window.moves == 0)

    def test_covered_or_missing_text_is_never_found(self):
        window = Window([text('Refund policy', 1500)], covered=lambda y: True)
        self.assertIsNone(window.find('refund policy')[0])
        window = Window([text('Intro', 0), text('Pricing', 900)])
        match, _, finder = window.find('refund policy')
        self.assertIsNone(match)
        self.assertEqual(window.offset, 0)  # the page is left where it was

    def test_content_that_loads_while_scrolling(self):
        window = Window([text('Intro', 0), text('Middle', 900)], load=[text('Refund policy', 1900)])
        self.assertIsNotNone(window.find('refund policy')[0])

    def test_a_list_that_keeps_only_visible_rows(self):
        rows = [text('Refund policy' if i == 60 else f'Row {i}', i * 20) for i in range(100)]
        window = Window(rows)
        everything = window.document.facts['AXChildren']
        window.document.facts = Rows(window, everything, window.document.facts)
        self.assertEqual(window.find('refund policy')[0].pieces[0].value, 'Refund policy')
        self.assertIsNone(window.find('unicorns')[0])

    def test_an_icon_name_is_not_text(self):
        icon = Node('AXButton', title='Refund policy', top=100, AXDescription='Refund policy')
        window = Window([icon])
        window.view.update(pages=[object()])
        finder = Finder(window.desktop, window.view, Find('refund policy'), wheel=None, guard=None, cancelled=lambda: False)
        for drawn, seen in (('X', ['X']), ('Refund policy', ['Refund policy']), (None, [])):
            icon.facts['AXRole'], window.document.facts['AXRole'] = 'AXButton', 'AXWebArea'
            with patch.object(Finder, 'drawn', lambda self, node: drawn):
                self.assertEqual([piece.value for piece in finder.scan()], seen)

    def test_a_first_answer_from_chromium_is_not_trusted(self):
        target = text('Refund policy', 100)
        window = Window([target])
        window.view['bundle'], answers = 'com.google.Chrome', [target] * 3 + [window.window] * 9
        window.desktop.text.ax.AXUIElementCopyElementAtPosition = lambda *a: (0, answers.pop(0))
        finder = Finder(window.desktop, window.view, Find('refund policy'), wheel=None, guard=None, cancelled=lambda: False)
        piece = find.Piece(target, 'AXStaticText', 'Refund policy', (window.area,), None, True, 1)
        with patch.object(find, 'sleep', lambda s: None):
            self.assertFalse(finder._shown(piece, (0, 13)))

    def test_cancel_and_focus_change_stop_before_scrolling(self):
        window = Window([text('Refund policy', 1500)])
        self.assertIsNone(window.find('refund policy', cancelled=lambda: True)[0])

        def guard():
            raise RuntimeError

        with self.assertRaises(RuntimeError):
            window.find('refund policy', guard=guard)
        self.assertEqual(window.moves, 0)

    def test_click_it_prefers_the_control_and_notices_two(self):
        links = [Node('AXLink', title='Pricing', top=top) for top in (200, 300)]
        window = Window([text('Pricing', 100), links[0]])
        match, best, _ = window.find('pricing', then='click it')
        self.assertIs(match.pieces[0].press, links[0])
        self.assertFalse(ambiguous(window.desktop.text, match, best))
        window = Window([text('Pricing', 100), *links])
        match, best, _ = window.find('pricing', then='click it')
        self.assertTrue(ambiguous(window.desktop.text, match, best))

    def test_find_then_click_asks_only_when_risky_or_unclear(self):
        def asked(label, unclear=False):
            node, approvals, pressed = object(), [], []
            found = generic.Element('e0', 'AXLink', label, 'page', ('PRESS',), 1, 'com.apple.Safari', node, None, web=True)
            seen = {'pid': 1, 'bundle': 'com.apple.Safari', 'name': 'Safari', 'window': None, 'pages': [], 'elements': [found],
                    'browser': True, 'diagnostics': {}}
            match = SimpleNamespace(pieces=[SimpleNamespace(press=node)])
            desktop = SimpleNamespace(text=SimpleNamespace(read=lambda *a: None, equal=lambda a, b: a is b), execute=pressed.append)
            with patch.object(generic, '_find', lambda *a: (match, unclear)), patch.object(generic, 'observe', lambda d: seen), \
                    patch.object(generic, 'digest', lambda *a: {}), patch.object(generic, 'proof', lambda *a: None), \
                    patch.object(generic, 'changed', lambda *a: (True, ['url'])), patch.object(generic, '_apps', lambda *a: {}):
                report = generic.run(goal_report(''), f'find {label} and click it', desktop, ask=None,
                                     approve=lambda action: approvals.append(action) or False)
            return len(approvals), len(pressed), report['outcome']

        self.assertEqual(asked('Pricing'), (0, 1, 'completed'))
        self.assertEqual(asked('Pricing', unclear=True)[:2], (1, 0))
        self.assertEqual(asked('Sign out')[:2], (1, 0))


if __name__ == '__main__':
    unittest.main()

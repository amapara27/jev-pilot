import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import app.generic as generic
import app.transfer as transfer
from app.runtime import goal_report, route
from app.text_input import TextInputError
from app.transfer import Carrier, Refused, Transfer, carry, transfer_request

SECRET = 'Our refund policy lasts thirty days.'
CATALOG = (('TextEdit', 'com.apple.TextEdit', ('textedit', 'text edit')), ('Notes', 'com.apple.Notes', ('notes',)),
           ('Terminal', 'com.apple.Terminal', ('terminal',)), ('Safari', 'com.apple.Safari', ('safari',)))


class Mac:
    """A source app with a selection, and a destination whose boxes the test sets."""

    def __init__(self, boxes=(), arrives='com.apple.TextEdit', selected=SECRET):
        self.bundle, self.arrives, self.selected, self.opened, self.typed = 'com.apple.Safari', arrives, selected, [], []
        self.seen = {'pid': 2, 'bundle': arrives, 'name': '', 'window': None, 'pages': [], 'browser': False, 'elements': list(boxes)}
        self.text = SimpleNamespace(read=self.read, equal=lambda a, b: a is b, application=lambda pid: 'app', safe_ancestry=lambda node: True,
                                    ax=SimpleNamespace(AXUIElementSetAttributeValue=lambda *a: 0))

    def read(self, node, name):
        if name == 'AXFocusedUIElement':
            return 'focused'
        if node == 'focused' and name == 'AXRole':
            return 'AXTextArea'
        return self.selected if node == 'focused' and name == 'AXSelectedText' else None

    def announce(self, text, node=None):
        pass

    def frontmost(self):
        pid = 1 if self.bundle == 'com.apple.Safari' else 2
        return SimpleNamespace(processIdentifier=lambda: pid, bundleIdentifier=lambda: self.bundle)

    def application_catalog(self):
        return CATALOG

    def open_with(self, bundle):
        self.opened.append(bundle)
        self.bundle = self.arrives

    def run(self, goal, fail=None):
        def typing(desktop, element, words):
            self.typed.append((element.label, words))
            if fail:
                raise fail

        report = goal_report(goal)
        with patch.object(generic, 'observe', lambda d: self.seen), patch.object(generic, '_type', typing), \
                patch.object(transfer, 'sleep', lambda s: None), patch.object(transfer, 'WAIT_SECONDS', 0.05):
            carry(report, self, transfer_request(goal))
        return report


def box(label, role='AXTextArea', focused=None):
    return generic.Element('e' + label, role, label, '', ('TYPE',), 2, 'com.apple.TextEdit', object(), None,
                           {'focused': focused} if focused else {})


class TransferTests(unittest.TestCase):
    def test_requests(self):
        for goal, expected in (
                ('copy this and paste it in TextEdit', Transfer('selection', app='TextEdit')),
                ('Copy the refund policy paragraph into my note.', Transfer('paragraph', 'refund policy', 'Notes')),
                ('copy the link to the first result and paste it in Claude', Transfer('link', 'the first result', 'Claude')),
                ('copy the page address, then paste it into the Subject field in Mail', Transfer('address', app='Mail', box='Subject')),
                ('copy the terms and conditions paragraph and paste it in notes', Transfer('paragraph', 'terms and conditions', 'notes')),
                ('copy this paragraph and paste it in TextEdit', Transfer('selection', app='TextEdit')),
                ('copy the paragraph on this page that starts with orders leave', Transfer('paragraph', 'orders leave')),
                ('copy the paragraph with the words "night tour"', Transfer('paragraph', 'night tour')),
                ('copy the tracking number and paste it in notes', Transfer('text', 'the tracking number', 'notes')),
                ('copy this into a new TextEdit document', Transfer('selection', app='TextEdit', new=True)),
                ('copy the pricing link', Transfer('link', 'pricing'))):
            self.assertEqual(transfer_request(goal), expected, goal)
        for goal in ('copy', 'copy this', 'paste', 'copy the last reply', 'copy this into a new note', 'select all and copy',
                     'type "copy this and paste it in notes"', 'copy this and paste it'):
            self.assertIsNone(transfer_request(goal), goal)
        self.assertEqual(route('copy this and paste it in TextEdit', None), 'generic')

    def test_the_text_arrives_and_stays_out_of_the_report(self):
        mac = Mac([box('body')])
        report = mac.run('copy this and paste it in TextEdit')
        self.assertEqual((report['outcome'], mac.typed), ('completed', [('body', SECRET)]))
        self.assertNotIn('thirty', json.dumps(report))

    def test_refusals_paste_nothing(self):
        two = [box('one', 'AXTextField'), box('two', 'AXTextField')]
        for mac, goal, words in (
                (Mac([box('body')]), 'copy this and paste it in Terminal', 'terminal'),
                (Mac([box('body')]), 'copy this and paste it in Blorp', "don't know"),
                (Mac([box('body')]), 'copy this and paste it in Safari', 'already in front'),
                (Mac([box('body')], selected=''), 'copy this and paste it in TextEdit', 'Nothing is selected'),
                (Mac([box('body')], arrives='com.apple.Notes'), 'copy this and paste it in TextEdit', 'did not come'),
                (Mac(two, arrives='com.apple.Notes'), 'copy this and paste it in Notes', "can't tell"),
                (Mac(two), 'copy this and paste it in the three field in TextEdit', 'No box'),
                (Mac(), 'copy this and paste it in TextEdit', 'No text box')):
            report = mac.run(goal)
            self.assertEqual((report['outcome'], report['verified'], mac.typed), ('incomplete', False, []), goal)
            self.assertIn(words, report['reason'])

    def test_a_named_or_focused_box_is_chosen(self):
        boxes = [box('one', 'AXTextField'), box('two', 'AXTextField', focused=True)]
        mac = Mac(boxes, arrives='com.apple.Notes')
        mac.run('copy this and paste it in Notes')
        self.assertEqual(mac.typed[0][0], 'two')
        mac = Mac(boxes)
        mac.run('copy this and paste it in the one field in TextEdit')
        self.assertEqual(mac.typed[0][0], 'one')

    def test_an_unproven_paste_is_not_success(self):
        mac = Mac([box('body')])
        with self.assertRaises(TextInputError):
            mac.run('copy this and paste it in TextEdit', fail=TextInputError('not observed', effect_sent=True))

    def test_the_clipboard_is_put_back_unless_someone_else_copied(self):
        from AppKit import NSPasteboard, NSPasteboardTypeString as TEXT
        board = NSPasteboard.pasteboardWithUniqueName()
        with patch.object(transfer, 'NSPasteboard', SimpleNamespace(generalPasteboard=lambda: board)):
            for newer, expected in ((False, 'mine'), (True, 'newer')):
                board.clearContents()
                board.setString_forType_('mine', TEXT)
                with transfer.borrowed_clipboard() as (lent, used):
                    lent.clearContents()
                    lent.setString_forType_('borrowed', TEXT)
                    used['count'] = lent.changeCount()
                    if newer:
                        lent.clearContents()
                        lent.setString_forType_('newer', TEXT)
                self.assertEqual(board.stringForType_(TEXT), expected)

    def test_a_paragraph_in_a_document(self):
        carrier = Carrier(goal_report(''), Mac(), Transfer('paragraph', 'refund'), lambda: False, None)
        value = 'Intro\nOur refund policy.\nEnd'
        piece = SimpleNamespace(web=False, role='AXTextArea', value=value)
        self.assertEqual(carrier.whole(SimpleNamespace(pieces=[piece])), [(0, 'Our refund policy.', True)])
        with patch.object(Carrier, 'find', lambda *a: [SimpleNamespace(tier=1, at=i) for i in (0, 1)]), \
                patch.object(Carrier, 'whole', lambda self, match: [(1, f'Paragraph {match.at}', True)]), self.assertRaises(Refused):
            carrier.paragraph({})
        # A link or heading with the same words neither competes with the paragraph nor stands in for it.
        for prose, expected in ((True, 'Paragraph 1'), (False, None)):
            with patch.object(Carrier, 'find', lambda *a: [SimpleNamespace(at=0), SimpleNamespace(at=1)]), \
                    patch.object(Carrier, 'whole', lambda self, match: [(match.at, f'Paragraph {match.at}', prose and match.at == 1)]):
                if expected:
                    self.assertEqual(carrier.paragraph({}), expected)
                else:
                    self.assertRaises(Refused, carrier.paragraph, {})


if __name__ == '__main__':
    unittest.main()

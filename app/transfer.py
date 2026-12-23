"""Copy something the user names and put it in another app they name, entirely on this Mac.

The text goes straight from what was read to the checked insertion every typed word uses. Only a selection on a page and a
multi-line box that takes no other insertion borrow the clipboard, and it is put back; "copy X" alone leaves X there. The text never reaches Jev or the saved report.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import re
from time import monotonic, sleep

from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString
import Quartz

from .agent_control import AGENTS
from .commands import SELECTIONS, ordinal
from .find import Find, Finder, KIND_NOUN, _tokens, match_text, matches
from .interactions import QUOTES
from .web_navigation import BROWSER_BUNDLES
from .text_input import MAX_VALUE_CHARACTERS, TERMINALS, TEXT_ROLES, TextInputError, expected_after, utf16_length

WAIT_SECONDS = 4.0
KEY_C, KEY_V = 8, 9  # ponytail: ANSI key positions; look them up in the layout if Dvorak users need this
TRANSIENT = 'org.nspasteboard.TransientType'  # asks clipboard managers not to record it
NEW_DOCUMENT = {'com.apple.TextEdit'}  # apps where a missing text box means "start a document"
JOIN = r"(?:\s*,\s*(?:and\s+)?(?:then\s+)?|\s+and\s+(?:then\s+)?|\s+then\s+)"
PUT = r"(?:paste|put|drop|insert)(?:\s+(?:it|that|this|them))?\s+(?:in|into|on|onto|to|inside)\s+(?P<to>.+)"
LEAD = r"(?:please\s+|(?:can|could)\s+you\s+(?:please\s+)?)?"
CARRY = [re.compile(LEAD + pattern, re.I) for pattern in (
    rf"(?:copy|grab|take)\s+(?P<what>.+?){JOIN}{PUT}",
    rf"copy\s+(?P<what>.+?){JOIN}(?:open|switch\s+to|go\s+to)\s+(?P<to>.+?){JOIN}paste(?:\s+(?:it|that|this))?(?:\s+(?:there|in))?",
    rf"copy\s+and\s+paste\s+(?P<what>.+?)\s+(?:in|into|on|to)\s+(?P<to>.+)",
    rf"copy\s+(?P<what>.+?)\s+(?:into|over\s+to)\s+(?P<to>.+)")]
COPY = re.compile(LEAD + r"copy\s+(?P<what>.+)", re.I)
SELECTION = re.compile(r"(?:this|that|it|(?:the|this|my)\s+(?:current\s+)?(?:selection|selected\s+text|highlighted\s+text|highlighted\s+part)|"
                       r"(?:this|that|the\s+selected|the\s+highlighted)\s+(?:text|paragraph|line|sentence|section|word|words)|what(?:'s|\s+is|\s+i(?:'ve|\s+have)?)\s+(?:selected|highlighted))", re.I)
ADDRESS = re.compile(r"(?:the\s+|this\s+)?(?:current\s+)?(?:(?:web\s*)?(?:page|site|tab)(?:'s)?\s+)?(?:url|web\s+address|address|link)"
                     r"(?:\s+(?:of|to|for)\s+(?:this|the)(?:\s+current)?\s+(?:web\s*)?(?:page|site|tab))?", re.I)
LINK = re.compile(r"(?:the\s+)?(?:link|url|address)\s+(?:to|of|for)\s+(?P<a>.+)|(?:the\s+)?(?P<b>.+?)\s+(?:link|url)(?:'s\s+(?:address|url))?", re.I)
PLACE = r"(?:paragraph|section|line|sentence|passage)"
SAYING = (r"(?:about|on|for|regarding|describing|containing|mentioning|saying|"
          r"(?:that|which)\s+(?:says|mentions|contains|has|reads|describes|explains|(?:is|talks)\s+about|(?:starts|begins)\s+with)|"
          r"(?:starting|beginning)\s+with|where\s+it\s+says|with)(?:\s+the\s+(?:words?|text|phrase))?")
PARAGRAPH = re.compile(rf"(?:the\s+)?(?:whole\s+|entire\s+|full\s+)?(?:{PLACE}\s+{SAYING}\s+(?P<b>.+)|(?P<a>.+?)\s+{PLACE})", re.I)
SCOPE = re.compile(r"\s+(?:from|on|in|of)\s+(?:this|the|my)\s+(?:current\s+|open\s+)?(?:web\s*)?(?:page|site|article|document|window|tab)\b", re.I)
NOTE = re.compile(r"(?:the|my|this|that|a)\s+(?:open\s+|current\s+)?note", re.I)
BOX = re.compile(r"(?:the\s+)?(?P<label>.+?)\s+(?:field|box)\s+(?:in|of|on)\s+(?P<app>.+)", re.I)
MESSAGE = re.compile(r"(?:text|message|chat|input|typing|prompt)", re.I)  # these words say which kind of box, not its name


@dataclass
class Transfer:
    """What to copy and where it goes; `app` is empty for "copy X" alone."""

    kind: str          # selection, address, link, paragraph, or text when the words don't say which kind
    what: str = ''
    app: str = ''
    box: str = ''
    new: bool = False  # "a new TextEdit document"
    hint: str = ''     # "message", "chat": the kind of box, or the name of one


def transfer_request(goal):
    """Parse a copy the older commands can't do, or None."""

    goal = goal.strip().rstrip('.!?')
    if goal.casefold() in SELECTIONS:
        return None
    masked = re.sub(QUOTES, lambda quote: 'x' * len(quote[0]), goal)  # quoted words are never part of the command
    match = next((m for pattern in CARRY if (m := pattern.fullmatch(masked))), None)
    alone = match is None
    match = match or COPY.fullmatch(masked)
    if not match:
        return None
    what = goal[slice(*match.span('what'))].strip()
    plain = _source(what)
    if alone:
        # "copy", "copy this" and "copy the last reply" keep their own paths.
        named = plain.kind in {'address', 'link', 'paragraph'}
        return plain if named and not re.search(r'\s(?:and|then)\s', masked) else None
    to = goal[slice(*match.span('to'))].strip()
    if re.fullmatch(r"(?:a|the)\s+new\s+(?:note|tab|window)(?:\s+in\s+.+)?|here|there", to, re.I):
        return None
    plain.new = bool(re.match(r'(?:(?:a|the)\s+)?(?:brand\s+)?new\s', to, re.I))
    box = BOX.fullmatch(to)
    if box:
        kind = MESSAGE.fullmatch(box['label'])
        to, plain.box, plain.hint = box['app'], '' if kind else box['label'], box['label'] if kind else ''
    plain.app = 'Notes' if NOTE.fullmatch(to) else re.sub(
        r"^(?:(?:the|my|a|an)\s+)?(?:(?:brand\s+)?new\s+|open\s+|blank\s+)?|(?:'s)?\s+(?:app|window|document|chat|conversation|file)$", '', to, flags=re.I).strip()
    inside = re.fullmatch(r"(?:document|note|file|window|chat|message)\s+(?:in|on)\s+(.+)", plain.app, re.I)
    plain.app = inside[1] if inside else plain.app
    return plain


def _source(what):
    if SELECTION.fullmatch(what):
        return Transfer('selection')
    if ADDRESS.fullmatch(what):
        return Transfer('address')
    what = SCOPE.sub('', what) or what
    link, paragraph = LINK.fullmatch(what), PARAGRAPH.fullmatch(what)
    if link:
        return Transfer('link', link['a'] or link['b'])
    return Transfer('paragraph' if paragraph else 'text', (paragraph['a'] or paragraph['b'] if paragraph else what).strip('"“”\''))


class Refused(Exception):
    """The request stops here, with a reason to say; nothing was pasted."""


@contextmanager
def borrowed_clipboard():
    """Lend the clipboard and put back everything that was on it, unless someone else has copied since."""

    board, saved = NSPasteboard.generalPasteboard(), []
    for item in board.pasteboardItems() or ():
        clone = NSPasteboardItem.alloc().init()
        for kind in item.types():
            data = item.dataForType_(kind)
            if data is None or not clone.setData_forType_(data, kind):
                raise Refused('What is on your clipboard could not be saved first; nothing was copied.')
        saved.append(clone)
    used = {'count': board.changeCount()}
    start = used['count']
    try:
        yield board, used
    finally:
        if start != board.changeCount() == used['count']:
            board.clearContents()
            if saved and not board.writeObjects_(saved):
                raise TextInputError('Your clipboard could not be put back.', effect_sent=True)


class Carrier:
    """One copy, and the paste that may follow it."""

    def __init__(self, report, desktop, request, cancelled, timing):
        from . import generic
        self.generic, self.report, self.desktop, self.request = generic, report, desktop, request
        self.cancelled, self.timing, self.text = cancelled, timing or (lambda name: None), desktop.text

    def step(self, verb, label, *, sent=False, verified=False):
        """Record a step by what it was, never by the text it carried."""

        decision = self.generic._local_decision(verb, 'local', label).to_dict()
        step = {'index': len(self.report['steps']) + 1, 'decision': decision, 'effect_sent': sent, 'verified': verified, 'generic': True,
                'verification': {'reason': 'exact_effect' if verified else 'not_found', 'changed': []}}
        self.report['steps'].append(step)
        self.report['decision'] = decision
        self.report['effect_sent'] = self.report['effect_sent'] or sent
        self.report['verified'] = verified
        return step

    def stop(self):
        if self.cancelled():
            raise Refused('Stopped before the next step.')

    def front(self):
        app = self.desktop.frontmost()
        return (int(app.processIdentifier()), str(app.bundleIdentifier() or '')) if app is not None else (None, '')

    def destination(self):
        """The one installed app the words name in full."""

        spoken = self.request.app.casefold()
        found = {bundle: name for name, bundle, aliases in self.desktop.application_catalog()
                 if spoken == name.casefold() or spoken in aliases}
        if len(found) != 1:
            raise Refused(f"I don't know which app “{self.request.app}” is; nothing was copied or pasted.")
        bundle, name = next(iter(found.items()))
        if bundle in TERMINALS:
            raise Refused('Pasting into a terminal is not allowed, because pasted text can run as a command.')
        if self.request.new and bundle not in NEW_DOCUMENT:
            raise Refused(f'I can only start a new document in TextEdit, not in {name}; nothing was pasted.')
        return bundle, name

    # What to copy
    def collect(self):
        pid, bundle = self.front()
        if self.request.kind == 'selection':
            return self.selection(pid)
        view = self.generic.observe(self.desktop)
        self.generic._loaded(self.desktop, view)
        self.desktop.generic_view = view = self.generic.observe(self.desktop)
        if self.request.kind == 'address':
            url = self.text.read(view['pages'][0], 'AXURL') if view['browser'] and view['pages'] else None
            return self.address(url, 'No web page is in front to copy the address of.')
        if self.request.kind == 'link':
            return self.link(view)
        return self.paragraph(view)

    def selection(self, pid):
        read = self.text.read
        application = self.text.application(pid)
        node = read(application, 'AXFocusedUIElement')
        self.text.scan_deadline = monotonic() + 0.5
        if node is None or not self.text.safe_ancestry(node):
            raise Refused('The selection here cannot be read safely; nothing was copied.')
        # A page's accessibility text loses its paragraph breaks (Chrome) or is missing (Safari), so let the app copy it.
        value = read(node, 'AXSelectedText') if read(node, 'AXRole') in TEXT_ROLES else self.copied(pid)
        if not isinstance(value, str) or not value.strip():
            raise Refused('Nothing is selected; nothing was copied.')
        return value

    def copied(self, pid):
        """What the app's own Copy gives for its selection; None when it copies nothing."""

        with borrowed_clipboard() as (board, used):
            before, deadline = used['count'], monotonic() + 1
            self.text.key(pid, KEY_C, Quartz.kCGEventFlagMaskCommand)()
            value = None
            while value is None and monotonic() < deadline:
                sleep(0.02)
                if board.changeCount() != before:
                    used['count'] = board.changeCount()
                    value = board.stringForType_(NSPasteboardTypeString)
            return str(value) if value is not None else None

    def address(self, url, missing):
        url = str(url.absoluteString()) if hasattr(url, 'absoluteString') else url
        if not isinstance(url, str) or not re.match(r'(?:https?|file|mailto|tel):', url, re.I):
            raise Refused(missing)
        return url

    def link(self, view):
        place = ordinal(self.request.what)
        if place is not None:
            found = [e for e in view['elements'] if e.state.get('position') == place]
            if not found:
                view = self.generic._settled(self.desktop, view, results=bool(view['pages']))
                found = [e for e in view['elements'] if e.state.get('position') == place]
            if not found:
                raise Refused(f'There is no “{self.request.what}” on this page; nothing was copied.')
            return self.address(self.text.read(found[0].element, 'AXURL'), 'That result has no address to copy.')
        urls = {}
        tier = None
        for match in self.find(view, self.request.what):
            node = next((p.press for p in match.pieces if p.press is not None and self.text.read(p.press, 'AXRole') == 'AXLink'), None)
            if node is None or tier is not None and match.tier > tier:
                continue
            url = self.text.read(node, 'AXURL')
            if url is not None:
                tier = match.tier
                urls[str(url.absoluteString()) if hasattr(url, 'absoluteString') else str(url)] = True
        if len(urls) > 1:
            raise Refused(f'More than one link matches “{self.request.what}”; nothing was copied.')
        return self.address(next(iter(urls), None), f"I couldn't find a link for “{self.request.what}” in this window; nothing was copied.")

    def find(self, view, words):
        """Every match in the window, after loading what the page loads if there is none yet."""

        def guard():
            if self.front()[0] != view['pid']:
                raise TextInputError('Another app came forward while looking; nothing was copied.', effect_sent=finder.sent)

        finder = Finder(self.desktop, view, Find(words), wheel=lambda *turn: self.generic._wheel(self.desktop, *turn), guard=guard,
                        cancelled=self.cancelled)
        finder.pieces = finder.scan()
        found = matches(words, finder.pieces)
        if not found and KIND_NOUN.search(words):
            found = matches(KIND_NOUN.sub('', words), finder.pieces)
        if not found:
            match, best = finder.run()
            found = best if match is not None else []
        self.finder = finder
        return found

    def paragraph(self, view):
        """The whole paragraph around the words. Headings, links and buttons that have them don't compete with it."""

        prose, labels = {}, {}
        for match in self.find(view, self.request.what):
            for tier, whole, is_prose in self.whole(match):
                if whole:
                    (prose if is_prose else labels).setdefault(tier, {})[whole] = True
        if self.request.kind == 'paragraph' and labels and not prose:
            raise Refused(f'Only a heading, link or button here says “{self.request.what}”, not a paragraph; nothing was copied.')
        found = prose or labels
        if not found:
            raise Refused(f"I couldn't find “{self.request.what}” in this window; nothing was copied.")
        best = found[min(found)]
        if len(best) > 1:
            raise Refused(f'More than one paragraph matches “{self.request.what}”; nothing was copied.')
        return next(iter(best))

    def whole(self, match):
        """(match tier, exact text, whether it is running text) for each paragraph the match stands for."""

        read, piece = self.text.read, match.pieces[0]
        if piece.role in TEXT_ROLES:  # a document holds many paragraphs in one value
            lines = [line.strip() for line in re.split('[\n\r\u2028\u2029]', piece.value)]
            return [(hit[0], line, True) for line in lines if (hit := match_text(self.request.what, line))]
        node = piece.node
        while (node := read(node, 'AXParent')) is not None and (
                read(node, 'AXRole') in {'AXLink', 'AXStaticText', 'AXButton'} or str(read(node, 'AXSubrole') or '').endswith('StyleGroup')):
            pass
        parts = [p for p in self.finder.pieces if p.block == piece.block]
        prose = any(p.press is None for p in parts) and (node is None or read(node, 'AXRole') != 'AXHeading')
        text = ' '.join(p.value.strip() for p in parts) if parts else piece.value
        # The page's own text keeps the spacing around links; use it only when it is this paragraph and no more.
        drawn = self.finder.drawn(node) if piece.web and node is not None else None
        squeeze = lambda value: re.sub(r'\W+', '', value)
        if drawn and squeeze(drawn) == squeeze(text):
            text = drawn
        first = next(iter(read(node, 'AXChildren') or ()), None) if node is not None else None
        if first is not None and read(first, 'AXRole') == 'AXListMarker':  # the bullet or number is not in the words
            marker = (self.finder.drawn(first) or read(first, 'AXValue') or '').strip()
            text = text.strip().removeprefix(marker)
        value = read(node, 'AXValue') if node is not None else None  # WebKit draws the marker into the text but not here
        if isinstance(value, str) and value.strip() and text.strip().endswith(value.strip()):
            if re.fullmatch(r'\W*|\w{1,4}[.)]\s*', text.strip().removesuffix(value.strip())):
                text = value
        return [(match.tier, text.replace('\ufffc', '').strip(), prose)]

    # Where it goes
    def arrive(self, bundle, name):
        """Bring the named app forward; any other app in front stops the request."""

        self.desktop.announce(f'Open {name}')
        self.stop()
        self.desktop.open_with(bundle)
        deadline = monotonic() + WAIT_SECONDS
        while self.front()[1] != bundle and monotonic() < deadline:
            self.stop()
            sleep(0.05)
        if self.front()[1] != bundle:
            raise Refused(f'{name} did not come to the front; nothing was pasted.')
        self.step('OPEN_APP', name, sent=True, verified=True)

    def boxes(self, view):
        read = self.text.read
        return [e for e in view['elements'] if 'TYPE' in e.verbs and read(e.element, 'AXSubrole') != 'AXSearchField' and e.role != 'AXSearchField']

    def choose(self, view, name):
        """The one box the request can mean: the one it names, the one being edited, or the only one. None if there is none."""

        boxes = self.boxes(view)
        application = self.text.application(view['pid'])
        if self.text.read(self.text.read(application, 'AXFocusedUIElement'), 'AXSubrole') == 'AXSecureTextField':
            raise Refused('A password box is selected there; nothing was pasted.')
        if self.request.box:
            words = lambda value: {word for word, _, _ in _tokens(value)}
            found = [e for e in boxes if words(self.request.box) <= words(e.label)]
            exact = [e for e in found if e.label.casefold() == self.request.box.casefold()]
            found = exact or found
            if len(found) != 1:
                raise Refused(f'{"More than one" if found else "No"} box in {name} matches “{self.request.box}”; nothing was pasted.')
            return found[0]
        if self.request.hint:
            called = [e for e in boxes if e.label.strip(' :*').casefold() == self.request.hint.casefold()]
            if len(called) == 1:
                return called[0]
        if view['bundle'] in NEW_DOCUMENT:
            boxes = [e for e in boxes if e.role == 'AXTextArea']  # its Open window has a name field for every file
        focused = [e for e in boxes if e.state.get('focused')]
        areas = [] if view['browser'] else [e for e in boxes if e.role == 'AXTextArea']  # an app's main area, not one box of a page
        found = focused if len(focused) == 1 else areas if len(areas) == 1 else boxes
        if len(found) > 1:
            raise Refused(f'{name} has {len(found)} text boxes and I can\'t tell which one you mean; nothing was pasted.')
        return found[0] if found else None

    def cursor(self, bundle):
        """The text box that already has the cursor, found without walking a window that can take seconds."""

        read, (pid, front) = self.text.read, self.front()
        application = self.text.application(pid)
        node, window = read(application, 'AXFocusedUIElement'), read(application, 'AXFocusedWindow')
        role = read(node, 'AXRole') if node is not None else None
        named = self.request.hint and bundle not in AGENTS.values()  # it may name a box other than the one with the cursor
        if (self.request.box or named or self.request.new or front != bundle or bundle in BROWSER_BUNDLES or window is None or role not in TEXT_ROLES
                or bundle in NEW_DOCUMENT and role != 'AXTextArea' or read(node, 'AXSubrole') == 'AXSearchField'
                or not self.text.settable(node, 'AXValue') or not self.generic._safe(self.text, node)):
            return None
        self.desktop.generic_view = {'pid': pid, 'bundle': bundle, 'window': window, 'elements': [], 'pages': [], 'browser': False}
        return self.generic.Element('cursor', role, 'text field', '', ('TYPE',), pid, bundle, node, window, {'focused': True})

    def box(self, bundle, name):
        """Wait for the app's text box to be ready; start a document where the app has none."""

        deadline, made, last, old = monotonic() + WAIT_SECONDS, False, None, []
        while True:
            self.stop()
            if self.front()[1] != bundle:
                raise Refused('Another app came to the front; nothing was pasted.')
            ready = self.cursor(bundle)
            if ready is not None:
                if last is not None and self.text.equal(ready.element, last):
                    return ready
                last = ready.element
                sleep(0.1)  # an app coming forward can still move the cursor
                continue
            view = self.generic.observe(self.desktop)
            self.desktop.generic_view = view
            chosen = self.choose(view, name)
            if self.request.new and chosen is not None:
                if not made:
                    old.append(chosen.element)
                if any(self.text.equal(chosen.element, e) for e in old):
                    chosen = None  # the document that was already open is not the new one
            if chosen is not None and last is not None and self.text.equal(chosen.element, last):
                return chosen
            last = chosen.element if chosen is not None else None
            if chosen is None and bundle in NEW_DOCUMENT and not made and (old or monotonic() > deadline - WAIT_SECONDS + 0.5):
                item = next((e for e in view['elements'] if e.role == 'AXMenuItem' and e.label == 'File › New'), None)
                if item is not None:
                    made, deadline = True, monotonic() + WAIT_SECONDS
                    self.text.ax.AXUIElementPerformAction(item.element, 'AXPress')
                    self.step('NEW_DOCUMENT', name, sent=True, verified=True)
            if monotonic() > deadline:
                raise Refused(f'No text box is open in {name}; nothing was pasted.')
            sleep(0.15)

    def paste(self, element, text, name):
        """Add the text at the caret the user placed, or after what is there. Selected words are kept."""

        read, ax = self.text.read, self.text.ax
        node, application = element.element, self.text.application(self.desktop.generic_view['pid'])
        focused = lambda: (now := read(application, 'AXFocusedUIElement')) is not None and bool(self.text.equal(now, node))
        placed = focused()
        ax.AXUIElementSetAttributeValue(node, 'AXFocused', True)
        deadline = monotonic() + 0.5
        while not focused() and monotonic() < deadline:
            sleep(0.03)

        def caret():
            raw = read(node, 'AXSelectedTextRange')
            valid, span = ax.AXValueGetValue(raw, ax.kAXValueCFRangeType, None) if raw is not None else (False, None)
            return tuple(span) if valid else None

        span, value = caret(), read(node, 'AXValue')
        if span is not None and isinstance(value, str):
            # A caret at the very start is where an untouched box puts it, not a place someone chose.
            # Claude and Codex report one final break that no caret can pass.
            body = value.removesuffix('\n') if element.bundle in AGENTS.values() else value
            end = sum(span) if placed and sum(span) else utf16_length(body)
            if span != (end, 0):
                ax.AXUIElementSetAttributeValue(node, 'AXSelectedTextRange', ax.AXValueCreate(ax.kAXValueCFRangeType, (end, 0)))
                deadline = monotonic() + 0.5
                while caret() != (end, 0):
                    if monotonic() > deadline:
                        raise Refused('The caret could not be placed after the text already there; nothing was pasted.')
                    sleep(0.02)
        self.desktop.announce(f'Paste into {element.label if self.request.box else name}', node)
        self.stop()
        step = self.step('PASTE', element.label if self.request.box else name)
        try:
            try:
                if element.bundle in AGENTS.values() and (read(node, 'AXValue') or '').strip():
                    raise TextInputError('A message box with a draft ignores direct insertion.')
                self.generic._type(self.desktop, element, text)  # refuses unsafe boxes and proves old text + new text exactly
            except TextInputError as error:
                if error.effect_sent or element.role != 'AXTextArea' or '\n' not in text and element.bundle not in AGENTS.values():
                    raise
                self.press_paste(element, text)
        except TextInputError as error:
            step['effect_sent'] = error.effect_sent
            raise
        step.update(effect_sent=True, verified=True, verification={'reason': 'exact_effect', 'changed': ['typed']})
        self.report.update(effect_sent=True, verified=True)

    def press_paste(self, element, text):
        """Command-V, for a multi-line box that takes line breaks no other way; the same checks apply."""

        node, view = element.element, self.desktop.generic_view
        focused = self.text.read(self.text.application(view['pid']), 'AXFocusedUIElement')
        self.text.scan_deadline = monotonic() + 0.5
        field = self.text.inspect(node, view['pid'], element.bundle, element.window, focused)
        if field is None or not field.can_type or not field.focused:
            raise TextInputError('The box could not be checked before pasting; nothing was pasted.')
        expected = expected_after(field, text)
        with borrowed_clipboard() as (board, used):
            board.clearContents()
            if not board.setString_forType_(text, NSPasteboardTypeString):
                raise TextInputError('macOS did not accept the text to paste.')
            board.setString_forType_('', TRANSIENT)
            used['count'] = board.changeCount()
            if self.front()[0] != view['pid']:
                raise TextInputError('Another app came to the front; nothing was pasted.')
            from .followup import text_change
            text_change(self.text, node, view['pid'])
            self.text.key(view['pid'], KEY_V, Quartz.kCGEventFlagMaskCommand)()
            deadline = monotonic() + 2
            while self.text.read(node, 'AXValue') not in (expected, expected + '\n'):
                if monotonic() > deadline:
                    raise TextInputError('The pasted text was not observed exactly in the box; it was not retried.', effect_sent=True)
                sleep(0.05)

    def keep(self, text):
        """"Copy X" alone leaves X on the clipboard."""

        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        if not board.setString_forType_(text, NSPasteboardTypeString) or board.stringForType_(NSPasteboardTypeString) != text:
            raise Refused('macOS did not keep the copied text.')

    def run(self):
        request, source = self.request, self.front()
        destination = self.destination() if request.app else None  # a wrong or refused app stops before anything is read
        if destination and destination[0] == source[1]:
            raise Refused(f'{destination[1]} is already in front, so I can\'t tell where to copy from; nothing was pasted.')
        if source[1] in TERMINALS and request.kind != 'selection':
            raise Refused('Only a selection can be copied from a terminal.')
        text = self.collect()
        if len(text) > MAX_VALUE_CHARACTERS:
            raise Refused('That is too much text to copy and check.')
        self.stop()
        if self.front() != source:
            raise Refused('Another app came to the front; nothing was copied.')
        said = {'selection': 'The selection', 'address': 'The page address', 'link': 'The link address', 'paragraph': 'The paragraph', 'text': 'The text'}[request.kind]
        if not destination:
            self.keep(text)
            self.step('COPY', request.kind, sent=True, verified=True)
            self.timing('copy')
            return f'{said} is on the clipboard.'
        self.step('COPY', request.kind, verified=True)
        self.timing('copy')
        self.arrive(*destination)
        element = self.box(*destination)
        self.timing('switch')
        self.paste(element, text, destination[1])
        self.timing('paste')
        return f'{said} is in {destination[1]}.'


def carry(report, desktop, request, *, cancel_event=None, timing=None):
    """Run one copy, with its paste if one was asked for, and write the outcome into the report."""

    cancelled = lambda: cancel_event is not None and cancel_event.is_set()
    report.update(generic=True, outcome='failed', reason='')
    try:
        reason = Carrier(report, desktop, request, cancelled, timing).run()
    except Refused as refusal:
        report.update(outcome='cancelled' if cancelled() else 'incomplete', verified=False, reason=str(refusal))
    else:
        report.update(outcome='completed', verified=True, completion_scope='generic_effects', reason=reason)
    return report

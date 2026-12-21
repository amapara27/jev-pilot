"""Find words in the front window and bring them into view, entirely on this Mac.

Page text never leaves here: only whether the request's words were found goes into Jev's history. Success means a
match's own box is inside every scroll area around it and the app reports that text at that point of the screen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from time import monotonic, sleep
import unicodedata

from .interactions import QUOTES
from .text_input import native_true, utf16_length
from .web_navigation import SITE_NAMES

NODE_LIMIT, SCAN_SECONDS = 20_000, 6.0
MAX_PAGES, FIND_SECONDS, REVEAL_SECONDS = 40, 20.0, 1.5
SWEEP = 16  # stops on the way back through a page, so sections that load when seen get their chance
SEE = re.compile(r"(?:keep\s+)?(?:scroll(?:ing)?|go)(?:\s+(up|down))?\s+(?:until|till|to\s+where)\s+(?:you|i|we|it)?\s*(?:can\s+)?"
                 r"(?:see|sees|find|finds|reach|reaches|get\s+to|says?|shows?)\s+(.+)", re.I)
SCROLL_TO = re.compile(r"scroll(?:\s+(up|down))?\s+to\s+(?!(?:the\s+)?(?:very\s+)?(?:top|bottom|end|start|beginning|left|right|next|previous)\b)(.+)", re.I)
FIND = re.compile(r"(?:find|locate)\s+(?:me\s+)?(?:where\s+it\s+says\s+)?(?!out\b|and\b|my\s+way\b)(.+)", re.I)
# Existing commands: the find bar, a file search, or a search on a site.
ELSEWHERE = re.compile(rf"\b(?:on|in)\s+(?:{SITE_NAMES})\b|" r"\b(?:on|in)\s+(?:this|the)\s+page\b|\bfinder\b|\b(?:on|in)\s+(?:the\s+)?(?:web|internet)\b|\bonline\b", re.I)
THEN = re.compile(r"(?:\s*,\s*|\s+)(?:and\s+then|and|then)\s+((?:click|tap|press|open|select|choose|check|type|play|copy|read|scroll|fill|enter)\b.*)$", re.I)
PRESS_IT = re.compile(r"(?:click|tap|press|open|select|choose)\s+(?:on\s+)?(?:it|that|this)(?:\s+(?:link|button|one))?", re.I)
LEAD_NOUN = re.compile(r"(?:the\s+)?(?:exact\s+)?(?:words?|phrase|text)\s+(?=\S)", re.I)
KIND_NOUN = re.compile(r"\s+(?:link|button|tab|field|heading|section|part|paragraph|text|word|words)$", re.I)
CONNECTORS = {'the', 'a', 'an', 'my', 'our', 'your', 'this', 'that', 'of', 'on', 'for', 'to', 'in', 'and', 'or', 'some', 'any'}
PRESSABLE = {'AXLink', 'AXButton', 'AXCheckBox', 'AXRadioButton', 'AXPopUpButton', 'AXMenuButton', 'AXTab'}
TITLED = PRESSABLE | {'AXDisclosureTriangle'}
FIELDS = {'AXTextArea', 'AXTextField', 'AXSearchField', 'AXComboBox'}
VALUED = FIELDS | {'AXStaticText'}


@dataclass
class Find:
    """What to look for, which way to page, and what the user asked to do once it is in view."""

    phrase: str
    up: bool = False
    then: str = ''

    @property
    def press(self):
        return bool(PRESS_IT.fullmatch(self.then))


@dataclass
class Piece:
    """One on-screen run of text. Native handles stay local."""

    node: object
    role: str
    value: str
    clips: tuple       # the scroll areas (and the page) it can be scrolled out of
    press: object      # the nearest link or button around it
    web: bool
    block: int         # pieces of one paragraph share this


@dataclass
class Match:
    tier: int          # 0 the exact words in a row, 1 the same words in a row, 2 the same words close together
    order: int
    pieces: list
    spans: list = field(default_factory=list)  # character range inside each piece


def find_request(goal):
    """Parse a spoken Find, or None when the words mean something the app already does."""

    goal = goal.strip().rstrip('.!?')
    goal = re.sub(r"^(?:please\s+|(?:can|could)\s+you\s+(?:please\s+)?)", '', goal, flags=re.I)
    masked = re.sub(QUOTES, lambda quote: 'x' * len(quote[0]), goal)  # quoted words are never part of the command
    scroll = SEE.fullmatch(masked) or SCROLL_TO.fullmatch(masked)
    match = scroll or FIND.fullmatch(masked)
    if not match or not scroll and ELSEWHERE.search(masked):
        return None
    group = 2 if scroll else 1
    start, end = match.span(group)
    then = THEN.search(masked, start)
    if then:
        end = then.start()
    phrase = goal[start:end].strip(' ,').strip('"“”\'')
    if not _tokens(phrase):
        return None
    return Find(phrase, bool(scroll and (match[1] or '').casefold() == 'up'), goal[then.start(1):].strip() if then else '')


def _fold(word):
    word = ''.join(c for c in unicodedata.normalize('NFKD', word.casefold()) if not unicodedata.combining(c))
    return word


def _stem(word):
    """Fold a plural, the only word form the request may differ by."""

    if len(word) > 4 and word.endswith('ies'):
        return word[:-3] + 'y'
    if len(word) > 4 and re.search(r'(?:x|ch|sh|ss)es$', word):
        return word[:-2]
    return word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith('ss') else word


def _tokens(text):
    """(folded word, start, end) for each word; an apostrophe stays inside its word."""

    return [(_fold(m[0]).replace('’', '').replace("'", ''), m.start(), m.end()) for m in re.finditer(r"\w+(?:['’]\w+)*", text)]


def match_text(phrase, text):
    """(tier, start, end) of the best place the phrase's words appear together in the text, or None."""

    exact = [word for word, _, _ in _tokens(phrase)]
    while len(exact) > 1 and exact[0] in {'the', 'a', 'an'}:
        exact = exact[1:]
    wanted = [word for word in exact if word not in CONNECTORS] or exact
    tokens = _tokens(text)
    if not wanted or len(tokens) < len(wanted):
        return None
    folded = [word for word, _, _ in tokens]
    stems, goal = [_stem(word) for word in folded], [_stem(word) for word in wanted]
    for tier, have, want in ((0, folded, exact), (1, stems, goal)):
        for i in range(len(have) - len(want) + 1):
            if have[i] == want[0] and have[i:i + len(want)] == want:
                return tier, tokens[i][1], tokens[i + len(want) - 1][2]
    need, best = set(goal), None
    seen = {}  # each wanted word's latest place; the window between the oldest and newest holds them all
    for i, stem in enumerate(stems):
        if stem in need:
            seen[stem] = i
            if len(seen) == len(need):
                first = min(seen.values())
                if i - first < len(need) * 2 + 3 and (best is None or i - first < best[1] - best[0]):
                    best = first, i
    return (2, tokens[best[0]][1], tokens[best[1]][2]) if best else None


def matches(phrase, pieces):
    """Every match, best first, in page order within a tier. A paragraph split by links or bold is read as one."""

    found, blocks = [], {}
    for order, piece in enumerate(pieces):
        hit = match_text(phrase, piece.value)
        if hit:
            found.append(Match(hit[0], order, [piece], [hit[1:]]))
        blocks.setdefault(piece.block, []).append((order, piece))
    for parts in blocks.values():
        if len(parts) < 2 or any(m.order in {order for order, _ in parts} for m in found):
            continue
        joined, places = '', []
        for _, piece in parts:
            gap = '' if not joined or joined[-1].isspace() or piece.value[:1].isspace() or not piece.value[:1].isalnum() else ' '
            places.append((len(joined) + len(gap), piece))
            joined += gap + piece.value
        hit = match_text(phrase, joined)
        if hit:
            inside = [(piece, (max(hit[1] - at, 0), min(hit[2] - at, len(piece.value)))) for at, piece in places
                      if at < hit[2] and at + len(piece.value) > hit[1]]
            found.append(Match(hit[0], parts[0][0], [p for p, _ in inside], [span for _, span in inside]))
    return sorted(found, key=lambda m: (m.tier, m.order))


@dataclass
class _Target:
    """Where the wheel turns."""

    element: object


class _Stopped(Exception):
    """The user stopped the search; run() ends with nothing found."""


class Finder:
    """One search of one window. `wheel(element, direction, events)` scrolls it; `guard()` raises if focus moved."""

    def __init__(self, desktop, view, request, *, wheel, guard, cancelled):
        self.desktop, self.view, self.request = desktop, view, request
        self.text, self.ax = desktop.text, desktop.text.ax
        self.wheel, self.guard, self.cancelled = wheel, guard, cancelled
        self.application = self.text.application(view['pid'])
        self.deadline = monotonic() + FIND_SECONDS
        self.sent = False

    def check(self):
        """Before every scroll: still the same window, and not told to stop."""

        if self.cancelled():
            raise _Stopped
        self.guard()

    def pause(self, seconds):
        """Wait for the page, but end at once when told to stop."""

        for _ in range(max(1, round(seconds / 0.05))):
            if self.cancelled():
                raise _Stopped
            sleep(min(seconds, 0.05))

    def frame(self, node):
        geometry = self.desktop.interactions.geometry
        origin = geometry(node, 'AXPosition', getattr(self.ax, 'kAXValueCGPointType', 1))
        size = geometry(node, 'AXSize', getattr(self.ax, 'kAXValueCGSizeType', 2))
        return origin + size if origin and size and min(size) > 0 else None

    def scan(self):
        """All readable text in page order, with the areas that can scroll it out of view."""

        read, window = self.text.read, self.view['window']
        if self.view['browser'] and not self.view['pages']:
            return []
        stack = []
        for page in reversed(self.view['pages'] if self.view['browser'] else [window]):
            parent = read(page, 'AXParent') if self.view['browser'] else None
            clip = parent if parent is not None and read(parent, 'AXRole') == 'AXScrollArea' else page
            stack.append((page, (clip,), None, self.view['browser'], 0))
        pieces, visited, deadline = [], 0, min(self.deadline, monotonic() + SCAN_SECONDS)
        while stack and visited < NODE_LIMIT and monotonic() < deadline and not self.cancelled():
            node, clips, press, web, block = stack.pop()
            visited += 1
            role = read(node, 'AXRole')
            if not isinstance(role, str) or role in {'AXToolbar', 'AXMenuBar', 'AXMenu', 'AXScrollBar'} and not web:
                continue
            if native_true(read(node, 'AXHidden')) or read(node, 'AXSubrole') == 'AXSecureTextField':
                continue
            web = web or role == 'AXWebArea'
            if role == 'AXScrollArea':
                clips = (*clips, node)
            if role in PRESSABLE:
                press = node
            else:
                # Bold or italic words are a group of their own in Chromium, yet part of the paragraph around them.
                styled = role == 'AXGroup' and str(read(node, 'AXSubrole') or '').endswith('StyleGroup')
                block = visited if role not in VALUED and not styled else block
            children = read(node, 'AXChildren') or ()
            value = read(node, 'AXValue') if role in VALUED else None
            if role in FIELDS and not value:
                value = read(node, 'AXPlaceholderValue')  # the grey hint shows while the field is empty
            elif role in TITLED and not len(children):
                # An icon's name is invisible. A page can say which text it drew; an app's button draws its title.
                value = self.drawn(node) if web else read(node, 'AXTitle')
            if isinstance(value, str) and value.strip():
                if not (node is not window and not web and role == 'AXStaticText' and len(clips) == 1
                        and value == read(window, 'AXTitle')):  # the title bar names the window, not its contents
                    pieces.append(Piece(node, role, value, clips, press, web, block))
            if role != 'AXStaticText':
                stack.extend((child, clips, press, web, block) for child in reversed(children))
        return pieces

    def ask(self, page, question, value):
        """A page's answer to a parameterized question, or None."""

        error, answer = self.ax.AXUIElementCopyParameterizedAttributeValue(page, question, value, None)
        return answer if error == 0 else None

    def drawn(self, node):
        """The text a page really draws for an element, without names meant for screen readers."""

        for page in self.view['pages']:
            span = self.ask(page, 'AXTextMarkerRangeForUIElement', node)
            text = self.ask(page, 'AXStringForTextMarkerRange', span) if span is not None else None
            if isinstance(text, str):
                return text
        return None

    def words_box(self, piece, start, length):
        """WebKit merges bold and plain words into one text; markers give the rectangle of just the matched words."""

        for page in self.view['pages'] if piece.web else ():
            span = self.ask(page, 'AXTextMarkerRangeForUIElement', piece.node)
            first = self.ax.AXTextMarkerRangeCopyStartMarker(span) if span is not None else None
            at = self.ask(page, 'AXIndexForTextMarker', first) if first is not None else None
            if not isinstance(at, int) or at < 0:
                continue
            wanted = piece.value.encode('utf-16-le')[2 * start:2 * (start + length)].decode('utf-16-le', 'ignore')
            for shift in (0, -1, 1):  # a line break can count as a character here
                ends = [self.ask(page, 'AXTextMarkerForIndex', at + offset) for offset in (start + shift, start + length)]
                span = self.ask(page, 'AXTextMarkerRangeForUnorderedTextMarkers', ends) if None not in ends else None
                if span is None or ' '.join(str(self.ask(page, 'AXStringForTextMarkerRange', span)).split()) != ' '.join(wanted.split()):
                    continue
                rect = self.ask(page, 'AXBoundsForTextMarkerRange', span)
                valid, bounds = self.ax.AXValueGetValue(rect, self.ax.kAXValueCGRectType, None) if rect is not None else (False, None)
                if valid and bounds[1][0] > 0 and bounds[1][1] > 0:
                    return (*bounds[0], *bounds[1])
        return None

    def box(self, piece, span):
        """The matched words' own rectangle where the app gives one, else the whole text's."""

        ax, value = self.ax, piece.value
        start, length = utf16_length(value[:span[0]]), utf16_length(value[span[0]:span[1]])
        try:
            wanted = ax.AXValueCreate(ax.kAXValueCFRangeType, (start, length))
            error, rect = ax.AXUIElementCopyParameterizedAttributeValue(piece.node, 'AXBoundsForRange', wanted, None)
            valid, bounds = ax.AXValueGetValue(rect, ax.kAXValueCGRectType, None) if not error and rect is not None else (False, None)
            # WebKit answers with a caret-thin box.
            if valid and bounds[1][0] > (3 if length > 1 else 0) and bounds[1][1] > 0:
                return (*bounds[0], *bounds[1])
        except (AttributeError, TypeError, ValueError):
            pass
        frame = self.frame(piece.node)
        if frame is None:
            return None
        if length < utf16_length(value) and (words := self.words_box(piece, start, length)):
            return words
        x, y, width, height = frame
        area = self.frame(piece.clips[-1])
        if area and height > area[3] / 2:  # a tall text: estimate the line from where the words sit in it
            y, height = y + height * span[0] / max(len(value), 1), 20
        return x, y, width, height

    def visible(self, match):
        return all(self._shown(piece, span) for piece, span in zip(match.pieces, match.spans))

    def _shown(self, piece, span):
        box = self.box(piece, span)
        if box is None:
            return False
        x, y, width, height = box
        for area in (self.view['window'], *piece.clips):
            frame = self.frame(area)
            if frame is None:
                return False
            left, top = max(x, frame[0]), max(y, frame[1])
            width, height = min(x + width, frame[0] + frame[2]) - left, min(y + height, frame[1] + frame[3]) - top
            x, y = left, top
            if width < 2 or height < min(box[3], 8) * 0.6:
                return False
        # Sticky headers, dialogs and inner panels hide text without changing its frame: ask what is at that point.
        points = [(x + width * part, y + height / 2) for part in (0.5, 0.1, 0.9)]
        if piece.web and self.view['bundle'] != 'com.apple.Safari':
            # Chromium answers the first question about a point from an old picture, then asks the page.
            for point in points:
                self.hit(point)
            self.pause(0.1)
        return any((hit := self.hit(point)) is not None and self._same_text(hit, piece) for point in points)

    def hit(self, point):
        error, node = self.ax.AXUIElementCopyElementAtPosition(self.application, *point, None)
        return node if error == 0 else None

    def _same_text(self, hit, piece):
        """The hit is the text, something inside it, or its own immediate wrapper; never a page or scroll area."""

        read, equal = self.text.read, self.text.equal
        node = hit
        for _ in range(4):
            if node is None:
                break
            if equal(node, piece.node):
                return True
            node = read(node, 'AXParent')
        node = piece.node
        for _ in range(2):
            node = read(node, 'AXParent')
            if node is None or read(node, 'AXRole') in {'AXWebArea', 'AXScrollArea', 'AXWindow', 'AXSplitGroup', 'AXTable', 'AXOutline', 'AXList'}:
                return False
            if equal(hit, node):
                return True
        return False

    def bar(self, area, name='AXVerticalScrollBar'):
        bar = self.desktop.interactions.scrollbar(area, name)
        value = self.text.read(bar, 'AXValue') if bar is not None else None
        return (bar, float(value)) if isinstance(value, (int, float)) and self.text.settable(bar, 'AXValue') else (None, None)

    def slack(self, area, frame, axis):
        """How many points of content lie outside a scroll area; its bar runs from 0 to 1 over exactly that."""

        sizes = [f[axis + 2] for child in (self.text.read(area, 'AXChildren') or ()) if self.text.read(child, 'AXRole') != 'AXScrollBar'
                   and (f := self.frame(child))]
        return max(sizes, default=0) - frame[axis + 2]

    def set_bar(self, bar, value):
        self.check()
        self.sent = True
        return self.ax.AXUIElementSetAttributeValue(bar, 'AXValue', min(max(value, 0.0), 1.0)) == 0

    def reveal(self, match):
        """Bring the match into view and prove it; True only when its words are visible."""

        if self.visible(match):
            return True
        piece, span = match.pieces[0], match.spans[0]
        if piece.web:
            self.show(piece)
            if self.settled(match):
                return True
        # Centre the words themselves: a tall text, or one left under a sticky header, can still be out of view.
        moved = False
        for area in piece.clips:
            box, frame = self.box(piece, span), self.frame(area)
            for axis, name in ((1, 'AXVerticalScrollBar'), (0, 'AXHorizontalScrollBar')):
                bar, value = self.bar(area, name)
                if bar is None or not box or not frame or (slack := self.slack(area, frame, axis)) <= 0:
                    continue
                off = box[axis] + box[axis + 2] / 2 - frame[axis] - frame[axis + 2] / 2
                if axis == 1 or abs(off) > frame[axis + 2] / 2:
                    moved = self.set_bar(bar, value + off / slack) or moved
            self.pause(0.1)
        return moved and self.settled(match)

    def show(self, piece):
        self.check()
        self.sent = True
        self.ax.AXUIElementPerformAction(piece.node, 'AXScrollToVisible')

    def settled(self, match):
        """Wait out a smooth scroll; words that have stopped moving and still can't be seen stay hidden."""

        deadline, last, rest = monotonic() + REVEAL_SECONDS, None, 0
        while monotonic() < deadline and rest < 3 and not self.cancelled():
            if self.visible(match):
                return True
            place = self.box(match.pieces[0], match.spans[0])
            last, rest = place, rest + 1 if place == last else 0
            self.pause(0.1)
        return False

    def area(self):
        """The largest scroll area in the window, the one a person would scroll."""

        areas = [(frame[2] * frame[3], e) for e in self.view['elements'] if 'SCROLL_DOWN' in e.verbs and (frame := self.frame(e.element))
                 and (e.web or e.role == 'AXWebArea' or not self.view['browser'])]  # never the sidebar
        return max(areas, key=lambda pair: pair[0])[1] if areas else None

    def to_end(self, pieces, direction):
        """Go to the end of the content in that direction."""

        web = [piece for piece in pieces if piece.web]
        if self.outer is not None:
            self.set_bar(self.outer, 1.0 if direction > 0 else 0.0)
        elif web:
            self.show(web[-1 if direction > 0 else 0])
            self.turn(direction)  # past the last words, where a page loads more
        else:
            for _ in range(8):
                self.turn(direction)

    def turn(self, direction, events=5):
        self.check()
        self.sent = True
        # Aim at the part of the page in view, which is its scroll area's frame.
        holder = self.holder if self.holder is not None and self.text.read(self.holder, 'AXRole') == 'AXScrollArea' else None
        self.wheel(_Target(holder) if holder is not None else self.element, -direction, events)

    def sweep(self, pieces, direction):
        """Pass back through a page without stopping to read, for sections that only fill in once seen."""

        web = [piece for piece in pieces if piece.web]
        for i in range(SWEEP if len(web) > SWEEP else 0):
            if self.cancelled():
                return
            at = len(web) * (SWEEP - 1 - i if direction > 0 else i) // SWEEP
            self.show(web[at])
            self.pause(0.04)

    def look(self):
        """Read the window; a visible match, if any, and every equally good one."""

        self.pieces = self.scan()
        wording = [self.request.phrase]
        if KIND_NOUN.search(self.request.phrase):
            wording.append(KIND_NOUN.sub('', self.request.phrase))  # "the pricing link" is a link that says "Pricing"
        if LEAD_NOUN.match(self.request.phrase):
            wording.append(LEAD_NOUN.sub('', self.request.phrase, count=1))  # "the words 365 days" says what to look for after "words"
        pressable = lambda m: any(p.press is not None for p in m.pieces)
        for phrase in wording:
            found = matches(phrase, self.pieces)
            if not found:
                continue
            if self.request.press:
                found.sort(key=lambda m: not pressable(m))
            best = [m for m in found if m.tier == found[0].tier and (not self.request.press or pressable(m) == pressable(found[0]))]
            # Words already in view answer the request without moving the page; then page order decides.
            shown = next((m for m in best if self.visible(m)), None)
            if shown is not None:
                return shown, best
            for m in found[:12]:
                if self.over():
                    return None, []
                key = m.order, m.pieces[0].value
                if key not in self.hidden:
                    if self.reveal(m):
                        return m, best
                    self.hidden.add(key)  # collapsed or covered: the next one may be shown
        return None, []

    def over(self):
        return self.cancelled() or monotonic() > self.deadline

    def texts(self):
        return [piece.value for piece in self.pieces]

    def step_through(self, direction, step):
        """Page by page through a list that only keeps the rows in view."""

        stuck, events = 0, 5
        for _ in range(MAX_PAGES):
            before = self.texts()
            step(direction, events)
            self.pause(0.3)
            found = self.look()
            if found[0] is not None or self.over():
                return found
            now = self.texts()
            if now != before and before and not set(now) & set(before) and events > 2:
                # Nothing in common: rows between the two views went by unread. Go back and take smaller steps.
                step(-direction, 3)
                events = 2
                self.pause(0.2)
                found = self.look()
                if found[0] is not None:
                    return found
            stuck = stuck + 1 if now == before else 0
            if stuck >= 2:
                break
        return None, []

    def bar_step(self, direction, events):
        frame = self.frame(self.holder)
        slack = self.slack(self.holder, frame, 1) if frame else 0
        _, value = self.bar(self.holder)
        self.set_bar(self.outer, (value or 0) + direction * (0.16 * events * frame[3] / slack if slack > 0 else 0.1))

    def run(self):
        """The first match that can be shown, or None once the content ends, the limits are reached or the user stops it."""

        try:
            return self._run()
        except _Stopped:
            return None, []

    def _run(self):
        self.hidden, self.element = set(), self.area()
        self.holder = self.outer = None
        if self.element is not None:
            node = self.element.element
            self.holder = node if self.text.read(node, 'AXRole') == 'AXScrollArea' else self.text.read(node, 'AXParent')
            self.outer, start = self.bar(self.holder) if self.holder is not None else (None, None)
        found = self.look()
        if found[0] is not None or self.element is None or self.over():
            return found
        anchor = None
        if self.outer is None and (view := self.frame(self.element.element)):
            # The first text inside the visible page marks the user's place where there is no scroll bar to read.
            anchor = next((p for p in self.pieces if p.web and (box := self.frame(p.node)) and view[1] < box[1] < view[1] + view[3]), None)
        direction = -1 if self.request.up else 1
        found = self.explore(direction)
        if found[0] is None and not self.cancelled():
            # Nothing was found: leave the page where the user had it.
            if self.outer is not None:
                self.set_bar(self.outer, start)
            elif anchor is not None:
                self.show(anchor)
        return found

    def explore(self, direction):
        """Load what loads, then page through whatever keeps only its visible rows."""

        for _ in range(MAX_PAGES):
            before = self.texts()
            self.to_end(self.pieces, direction)
            self.pause(0.3)
            found = self.look()
            if found[0] is not None or self.over():
                return found
            if self.texts() == before:
                self.sweep(self.pieces, direction)
                self.pause(0.3)
                found = self.look()
                if found[0] is not None or self.over():
                    return found
                if self.texts() == before:
                    break  # everything is loaded and none of it matches
            if set(before) - set(self.texts()):
                self.to_end(self.pieces, -direction)
                self.pause(0.3)
                found = self.step_through(direction, self.bar_step if self.outer is not None else self.turn)
                if found[0] is not None or self.over():
                    return found
                break
        if not any(piece.web for piece in self.pieces):
            return None, []
        # A panel inside the page scrolls on its own, and a page may not say so: turn the wheel over the middle.
        if self.outer is not None:
            self.set_bar(self.outer, 0.0)
        else:
            self.to_end(self.pieces, -1)
        self.pause(0.1)
        before = self.texts()
        self.turn(1, 2)
        self.pause(0.3)
        found = self.look()
        return found if found[0] is not None or self.texts() == before else self.step_through(1, self.turn)


def ambiguous(text, match, best):
    """Several equally good matches lead to different controls, so pressing one is a guess."""

    controls = []
    for m in best:
        for piece in m.pieces:
            if piece.press is None:
                continue
            url = text.read(piece.press, 'AXURL') if text.read(piece.press, 'AXRole') == 'AXLink' else None
            identity = str(url.absoluteString()) if hasattr(url, 'absoluteString') else None
            if not any(text.equal(piece.press, node) or identity and identity == other for node, other in controls):
                controls.append((piece.press, identity))
    return len(controls) > 1

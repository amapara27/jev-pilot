"""Recognize local requests and preserve literal text when resolving spoken targets."""

import re

from Foundation import NSUserDefaults

from .agent_control import agent_prompt
from .web_navigation import normalize_web_url


FIELD = re.compile(r'(?:type|enter|write|insert)\s+(?P<text>.+?)\s+(?:in|into)\s+(?:the\s+)?'
                   r'(?:(?P<label>.+?)\s+(?:field|box)|(?:field\s+)?(?P<number>\d{1,3}))[.!?]?', re.I)
OPEN_TITLE = r'\s*(?:please\s+)?(?:open|switch\s+to|go\s+to|focus)\s+(?:the\s+)?'
TITLE = re.compile(OPEN_TITLE + r'(?P<title>.+?)\s+(?P<kind>window|conversation|chat|thread)\s+'
                   r'(?:in|on)\s+(?P<app>.+?)[.!?]?\s*', re.I)
AGENT_TITLE = re.compile(OPEN_TITLE + r'(?:(?P<kind>chat|conversation|thread)\s+(?:(?:called|named)\s+)?)?'
                         r'(?P<title>.+?)\s+(?:in|on)\s+(?P<app>claude|codex|chat\s*gpt)[.!?]?\s*', re.I)
NUMBER = re.compile(r'(?:click|tap|press|choose)\s+(?:number\s+)?(\d{1,3})[.!?]?', re.I)
NUMBER_WORDS = {word: n for n, word in enumerate('zero one two three four five six seven eight nine ten eleven twelve '
                                                 'thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split())}
TENS = dict(twenty=20, thirty=30, forty=40, fifty=50, sixty=60, seventy=70, eighty=80, ninety=90)
# ASR writes a lone spoken badge number as its most common homophone.
SOUNDS_LIKE = {'won': 1, 'to': 2, 'too': 2, 'for': 4, 'fore': 4, 'ate': 8}
ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth')
ORDINAL = re.compile(rf"\b(?:({'|'.join(ORDINALS)})|(\d{{1,2}})(?:st|nd|rd|th))\b", re.I)
RESULT = re.compile(rf"(?:open|click)\s+(?:the\s+)?({'|'.join(ORDINALS)}|\d{{1,2}})(?:st|nd|rd|th)?\s+result[.!?]?", re.I)
SELECT_FILE = re.compile(r'\s*(?:please\s+)?select\s+(.+?)\s+and\s+(?:then\s+)?open\s+it[.!?]*\s*', re.I)
LEARN = re.compile(r'learn ([\w .+-]{1,60}?) means ([\w .+-]{1,60}?)[.!?]?', re.I)
LOCAL = {'show numbers', 'hide numbers', 'what can i say here'}
SELECTIONS = {
    'search google for this error': ('Google', 'google selected text'),
    'search google for this selection': ('Google', 'google selected text'),
    'copy this into a new note': ('Notes', 'create a new note in Notes and type "selected text"'),
    'copy this selection into a new note': ('Notes', 'create a new note in Notes and type "selected text"'),
    **{f'ask {app.lower()} to explain this selection': (app, f'ask {app} to explain this selection')
       for app in ('Claude', 'Codex')},
}


def normalized_label(value):
    """Match common account controls without collapsing unrelated word boundaries."""

    value = re.sub(r'[-\s]+', ' ', value.casefold().strip())
    return re.sub(r'\b(log|sign) (in|out|up)\b', r'\1\2', value)


def ordinal(goal):
    """The position a request designates ("the second one", "3rd result", "3 result"), if any."""

    match, result = ORDINAL.search(goal), RESULT.fullmatch(goal)
    if match:
        return int(match[2]) if match[2] else ORDINALS.index(match[1].casefold()) + 1
    return int(result[1]) if result else None


def spoken_number(words, *, homophones):
    """Read a badge number ASR wrote as words: "two", "twenty-one", or (for a click) "to"."""

    parts = re.split(r'[\s-]+', words.casefold())
    if len(parts) == 2:
        return TENS[parts[0]] + NUMBER_WORDS[parts[1]] if parts[0] in TENS and 0 < NUMBER_WORDS.get(parts[1], 0) < 10 else None
    return NUMBER_WORDS.get(parts[0]) or TENS.get(parts[0]) or homophones and SOUNDS_LIKE.get(parts[0]) or None


def title_request(goal):
    """Omit the word 'conversation' only for an agent, preserving other open and typing commands."""

    if agent_prompt(goal) or re.search(r'(?:[,;]|\b(?:and|then))\s+(?:type|write|dictate|insert)\s+', goal, re.I):
        return None
    explicit = TITLE.fullmatch(goal)
    if explicit:
        return explicit
    match = AGENT_TITLE.fullmatch(goal)
    if match and not match['kind']:
        name = match['title'].strip('"“”\x27')
        if (normalize_web_url(name) or re.search(r'[/\\]|\.\w+$', name)
                or re.search(r'\b(?:type|write|dictate|insert)\s+|^file\b', name, re.I)
                or re.fullmatch(r'(?:a\s+)?(?:new\s+)?(?:note|document|tab|window|it|this|that)', name, re.I)):
            return None
    return match


def vocabulary(goal, *, save=False):
    """Use macOS user preferences for pronunciations, restricted to command targets."""

    learn = LEARN.fullmatch(goal)
    if not learn and not re.match(r'(?:open|launch|switch to|focus|ask|in|put|move|tile|place|snap)\s', goal, re.I):
        return goal
    prefs = NSUserDefaults.alloc().initWithSuiteName_('local.jevpilot.vocabulary')
    aliases = dict(prefs.dictionaryForKey_('aliases') or {})
    if learn:
        if (not learn[1].strip() or not learn[2].strip()
                or re.search(r'\b(and|then|type|insert|write|dictate|send|click|press|enter|to|in|on)\b',
                             learn[1] + ' ' + learn[2], re.I)):
            raise ValueError('Use just a pronunciation and an app or project name.')
        if save:
            aliases[learn[1].strip().casefold()] = learn[2].strip()
            prefs.setObject_forKey_(aliases, 'aliases')
        return goal
    if not aliases:
        return goal
    title = title_request(goal)
    if title:
        return (goal[:title.start('title')] + aliases.get(title['title'].casefold(), title['title'])
                + goal[title.end('title'):title.start('app')] + aliases.get(title['app'].casefold(), title['app'])
                + goal[title.end('app'):])
    # Never expand a pronunciation inside the prompt or dictated payload.
    match = re.match(r'(?:open|launch|switch to|focus|ask|in|put|move|tile|place|snap)\s+(?:the\s+)?', goal, re.I)
    tail = goal[match.end():]
    boundary = re.search(r'[,;]|\s+(?:and|then|type|write|dictate|insert|to|on|in)\b|[.!?]?\s*$', tail, re.I)
    name = tail[:boundary.start()]
    return goal[:match.end()] + aliases.get(name.casefold(), name) + tail[boundary.start():]


def text_edit(goal):
    """Keep edit operands out of ordinary shortcut recognition."""

    if re.fullmatch(r'select (?:the )?last sentence[.!?]?', goal, re.I):
        return 'select_last_sentence', '', ''
    match = re.fullmatch(r'replace (.+?) with (.+)', goal, re.I)
    if match:
        return 'replace_text', match[1].strip('"“”'), match[2].strip('"“”')

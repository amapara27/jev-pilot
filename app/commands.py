"""Recognize local requests and preserve literal text when resolving spoken targets."""

import re

from Foundation import NSUserDefaults


FIELD = re.compile(r'(?:type|enter|write|insert)\s+(?P<text>.+?)\s+(?:in|into)\s+(?:the\s+)?'
                   r'(?:(?P<label>.+?)\s+(?:field|box)|(?:field\s+)?(?P<number>\d{1,3}))[.!?]?', re.I)
TITLE = re.compile(r'(?:open|switch to|focus)\s+(?:the\s+)?(.+?)\s+(window|conversation|chat)\s+in\s+(.+?)[.!?]?', re.I)
NUMBER = re.compile(r'(?:click|tap|press|choose)\s+(?:number\s+)?(\d{1,3})[.!?]?', re.I)
RESULT = re.compile(r'(?:open|click)\s+(?:the\s+)?(first|second|third|fourth|fifth|\d{1,2})(?:st|nd|rd|th)?\s+result[.!?]?', re.I)
SELECT_FILE = re.compile(r'\s*(?:please\s+)?select\s+(.+?)\s+and\s+(?:then\s+)?open\s+it[.!?]*\s*', re.I)
ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth')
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
    title = TITLE.fullmatch(goal)
    if title:
        return (goal[:title.start(1)] + aliases.get(title[1].casefold(), title[1]) + goal[title.end(1):title.start(3)]
                + aliases.get(title[3].casefold(), title[3]) + goal[title.end(3):])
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

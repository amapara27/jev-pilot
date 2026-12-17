"""Recognize explicit desktop agent requests and keep the prompt literal."""

from dataclasses import dataclass
import re


AGENTS = {'claude': 'com.anthropic.claudefordesktop', 'codex': 'com.openai.codex'}
AGENT_NODE_LIMIT = 1536


@dataclass(frozen=True)
class AgentPrompt:
    """Offsets refer to the original transcript, including any Unicode text."""

    bundle: str
    start: int
    end: int
    send: bool


def agent_prompt(goal):
    """Only 'ask' or an explicit trailing send authorizes a submission proposal."""

    match = re.fullmatch(
        r'\s*(?:please\s+)?(?:ask\s+(?P<ask>claude|codex)\s+(?:to\s+)?|'
        r'(?:switch\s+to|open|focus|in)\s+(?P<app>claude|codex)\s*[,.;]?\s+'
        r'(?:(?:and\s+)?then\s+|and\s+)?(?:type|write|dictate|insert)\s*:?\s+)'
        r'(?P<body>.+?)(?P<send>(?:\s*[,;.]|\s+(?:and(?:\s+then)?|then))\s+'
        r'(?:and\s+)?(?:send(?:\s+it)?|(?:press|hit)\s+(?:enter|return))[.!?]?)?\s*', goal, re.I | re.S)
    if not match:
        return None
    start, end = match.span('body')
    # "Ask" already requests submission. Preserve command-like words in its prompt.
    if match['ask']:
        end = len(goal.rstrip())
    if re.fullmatch(r'"[^"]+"|“[^”]+”|\x27[^\x27]+\x27', goal[start:end], re.S):
        start, end = start + 1, end - 1
    return AgentPrompt(AGENTS[(match['ask'] or match['app']).lower()], start, end,
                       bool(match['ask'] or match['send']))


def prosemirror(field, text):
    """Match an editor class token, never a substring of another class."""

    classes = text.read(field.element, 'AXDOMClassList') or ()
    return 'ProseMirror' in (classes.split() if isinstance(classes, str) else classes)


def empty_message(field, text):
    """An empty ProseMirror paragraph can expose a single LF before its first edit."""

    return (field.selection == (0, 0) and field.bundle_id in AGENTS.values() and field.role == 'AXTextArea'
            and (field.value == '' or field.value == '\n' and prosemirror(field, text)))


def message_matches(field, expected, text):
    """Some ProseMirror builds retain their final paragraph break after typing."""

    return field.value == expected or field.value == expected + '\n' and prosemirror(field, text)


def _composer(field, text):
    """A thread can also contain editable ProseMirror copies of earlier prompts."""

    if field.role != 'AXTextArea' or field.bundle_id not in AGENTS.values():
        return False
    if re.search(r'\b(?:search|find|rename|edit|history)\b', field.label, re.I):
        return False
    # Codex labels its composer "Ask ChatGPT" or "Work with ChatGPT"; in a coding thread it has no form scope.
    if re.fullmatch(r'(?:(?:claude|codex|chatgpt) )?(?:message|ask|prompt|reply|chat input|work with)'
                    r'(?: (?:claude|codex|chatgpt|anything|box|input))?(?:…|\.\.\.)?', field.label, re.I):
        return True
    if not prosemirror(field, text):
        return False
    node = field.element
    form = False
    for _ in range(64):
        node = text.read(node, 'AXParent')
        if node is None:
            break
        role = text.read(node, 'AXRole')
        if role in {'AXWindow', 'AXWebArea'}:
            break
        scope = text.read(node, 'AXSubrole') or role
        # Both apps have used each form scope (Codex moved to a fieldset in late 2026).
        if scope in {'AXApplicationGroup', 'AXFieldset'}:
            form = True
        if scope == 'AXLandmarkMain':
            return form
    return False


def message_field(fields, text):
    """Require one recognized composer regardless of its value, focus or position."""

    matches = [item for item in fields if _composer(item, text)]
    return matches[0] if len(matches) == 1 else None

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


def message_field(fields, text):
    """Require one recognizable rich-text composer, never a search or rename box."""

    matches = [item for item in fields if item.role == 'AXTextArea'
               and not re.search(r'\b(?:search|find|rename)\b', item.label, re.I)
               and ('ProseMirror' in (text.read(item.element, 'AXDOMClassList') or ())
                    or re.search(r'\b(?:message|ask|prompt|reply|chat input)\b', item.label, re.I))]
    return matches[0] if len(matches) == 1 else None

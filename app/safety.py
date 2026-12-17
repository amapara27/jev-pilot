"""Apply deterministic local policy after Jev selects a supplied action."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from .models import ActionCandidate
from .agent_control import AGENTS
from .web_navigation import WEB_OPERATIONS, normalize_web_url
from .interactions import WINDOW_COMMANDS
from .text_input import TERMINALS


# User preference: these tab commands never prompt, even at low confidence.
UNPROMPTED_TABS = {'new_tab': {'com.apple.Safari'},
                   'close_tab': {'com.apple.Safari', 'com.google.Chrome', 'net.imput.helium'}}
# Clicks on these words (in a label or a link's destination) still ask: they send, commit, grant, remove or sign in/out.
# Enter in these sends a message. ponytail: a list; an unlisted chat app's Enter follows the generic loop's web rule.
MESSAGING = frozenset({'com.tinyspeck.slackmacgap', 'com.apple.MobileSMS', 'com.hnc.Discord', 'net.whatsapp.WhatsApp',
                       'desktop.WhatsApp', 'com.microsoft.teams2', 'com.microsoft.teams', 'ru.keepcoder.Telegram',
                       'org.whispersystems.signal-desktop', 'com.facebook.archon', 'com.apple.FaceTime'})
COMMITTING_LABEL = re.compile(r"\b(?:send|submit|pay|order|checkout|check\s+out|confirm|sign[-\s]*(?:out|in|up)|log[-\s]*(?:out|in)|post|publish|"
                              r"unsubscribe|subscribe|transfer|eject|install|uninstall|restart|shut\s+down|quit|"
                              r"allow|accept|agree|authori[sz]e|grant|remove|add\s+to\s+(?:cart|bag)|book|reserve|donate|"
                              r"share|invite|discard|don[\u2019']?t\s+save|reply|forward|push|merge|"
                              r"subscription|deactivate|revoke|disconnect|leave|block|unfollow|archive|revert|"
                              r"end\s+call|hang\s+up|empty|overwrite)\b", re.I)
# Opening these runs code or hands off to another app or URL; they are never opened by voice.
RUNNABLE_SUFFIXES = {".app", ".command", ".sh", ".workflow", ".scpt", ".scptd", ".pkg", ".mpkg", ".dmg", ".webloc", ".url",
                     ".terminal", ".tool", ".zsh", ".bash", ".csh", ".jar", ".action", ".applescript", ".osax",
                     ".fileloc", ".inetloc"}
FAMILIAR_CONTROLS = {'new', 'new document', 'new window', 'new tab', 'find', 'search', 'back', 'next', 'cancel', 'preferences', 'settings'}


def _url_words(url) -> str:
    """Path and query as plain words, so "/account_delete?confirm=1" reads "account delete confirm 1"."""

    parts = urlparse(url or "")
    return re.sub(r"[\W_]+", " ", unquote(f"{parts.path} {parts.query}"))


def _alias_to_app(path: Path) -> bool:
    """A Finder alias or symlink is judged by what it opens, not by its own name."""

    try:
        from Foundation import NSURL
        resolved, _ = NSURL.URLByResolvingAliasFileAtURL_options_error_(NSURL.fileURLWithPath_(str(path)), 0, None)
        target = Path(resolved.path()) if resolved is not None else path.resolve()
    except Exception:
        target = path.resolve()
    return target.suffix.casefold() in RUNNABLE_SUFFIXES


def blocked_goal(goal: str) -> bool:
    """Keep credential, purchase, and destructive requests away from the provider."""

    if re.fullmatch(r'\s*delete\s+(?:the\s+)?last\s+word[.!?]?\s*', goal, re.I):
        return False
    return bool(
        re.search(
            r"\b(password|passcode|credit card|payment|purchase|buy|delete|erase|trash)\b",
            goal,
            re.IGNORECASE,
        )
    )


def requires_confirmation(action: ActionCandidate) -> bool:
    """Keep risky interactions and unfamiliar controls interactive even with --yes."""

    if (action.kind == 'KEYBOARD_ACTION' and action.parameters.get('command') == 'enter'
            and action.parameters.get('bundle_identifier') in set(AGENTS.values()) | MESSAGING):
        return True
    if action.parameters.get('requires_confirmation'):
        return True
    if action.kind != 'PRESS_CONTROL':
        return False
    label = action.parameters.get('label', '')
    if action.parameters.get('bundle_identifier') in AGENTS.values() and re.search(
            r'\b(?:approve|yes|run|execute|apply|continue|trust|permit|enable)\b', label, re.I):
        return True
    if COMMITTING_LABEL.search(label) or COMMITTING_LABEL.search(_url_words(action.parameters.get('url'))):
        return True
    if action.parameters.get('requested_click'):
        return False
    # A web control the user didn't name always asks: page authors choose its label.
    return action.parameters.get('in_web', False) or label.casefold().strip('.…') not in FAMILIAR_CONTROLS


def disposition(action: ActionCandidate, confidence: float, *, auto_approve_basic: bool = False) -> str:
    """Return allow, confirm, or deny independently of the model's recommendation."""

    if action.kind == "STOP":
        return "deny"
    if (action.kind == 'KEYBOARD_ACTION' and action.parameters.get('bundle_identifier')
            in UNPROMPTED_TABS.get(action.parameters.get('command'), ())):
        return 'allow'
    if action.kind in {'KEYBOARD_ACTION', 'SCROLL'}:
        if action.parameters.get('bundle_identifier') in TERMINALS and action.kind == 'KEYBOARD_ACTION' and action.parameters.get('command') not in WINDOW_COMMANDS:
            return 'deny'
        return 'confirm' if requires_confirmation(action) or confidence < 0.82 else 'allow'
    if action.kind in WEB_OPERATIONS:
        url = action.parameters.get("url")
        if not isinstance(url, str) or normalize_web_url(url) != url:
            return "deny"
        return "allow" if auto_approve_basic or confidence >= 0.82 else "confirm"
    if action.kind == "PRESS_CONTROL":
        label = action.parameters.get("label", "")
        if (blocked_goal(label) or blocked_goal(_url_words(action.parameters.get("url")))
                or action.parameters.get("bundle_identifier") in TERMINALS):
            return "deny"
        if requires_confirmation(action):
            return "confirm"
        # User preference: a control the user explicitly asked to click doesn't prompt, even at low confidence.
        if action.parameters.get("requested_click"):
            return "allow"
        return 'confirm' if confidence < 0.82 else 'allow'
    if action.kind == "SEARCH" and (not action.parameters.get("text") or len(action.parameters["text"]) > 4096 or any(ord(c) < 32 or c in "\u2028\u2029" for c in action.parameters["text"])):
        return "deny"
    if action.kind == "OPEN_ITEM":
        path = Path(unquote(urlparse(action.parameters.get("url", "")).path))
        if path.suffix.casefold() in RUNNABLE_SUFFIXES or _alias_to_app(path):
            return "deny"
    if action.kind not in {"OPEN_APP", "FOCUS_APP", "FOCUS_FIELD", "TYPE_TEXT", "CREATE_NOTE", "PREPARE_SEARCH", "SEARCH", "SELECT_ITEM", "OPEN_ITEM"}:
        return "deny"
    if action.kind in {"CREATE_NOTE", "SEARCH", "SELECT_ITEM", "OPEN_ITEM"}:
        return "allow" if confidence >= 0.82 or auto_approve_basic and action.kind == 'SEARCH' else "confirm"
    return "allow" if confidence >= 0.65 or auto_approve_basic and action.kind in {'OPEN_APP', 'FOCUS_APP', 'PREPARE_SEARCH'} else "confirm"

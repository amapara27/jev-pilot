"""Bind numbered and named choices to the original local Accessibility elements."""

from time import monotonic
import re

from .agent_control import AGENTS
from .commands import FIELD, NUMBER, RESULT, normalized_label, ordinal, title_request
from .semantics import SemanticError, SemanticMenu
from .text_input import TERMINALS, TextField
from .web_navigation import CLICK_BROWSERS


def clear_numbers(desktop):
    """Expire all choices together with the displayed badges."""

    desktop.numbers = None
    if getattr(desktop, 'show_badges', None):
        desktop.show_badges([])


def display_numbers(desktop, state, items, *, overlay=False):
    """Keep native identities local. Only show badges inside the active window."""

    choices, badges = [], []
    for item in items:
        if item.role == 'AXMenuItem':
            continue
        frame = desktop.interactions.window_frame(item.element)
        if overlay:
            bounds = desktop.interactions.window_frame(item.window)
            if not frame or not bounds:
                continue
            x, y, w, h = frame
            left, top, width, height = bounds
            if x + w <= left or y + h <= top or x >= left + width or y >= top + height:
                continue
            badges.append((len(choices) + 1, max(x, left), max(y, top)))
        choices.append((item, frame))
        if len(choices) == 99:
            break
    if not choices:
        raise SemanticError('No visible controls could be numbered. Say a unique full name.')
    desktop.numbers = (state.active, state.browser_url, monotonic(), choices)
    if getattr(desktop, 'show_badges', None):
        desktop.show_badges(badges)
    if overlay:
        example = 'type hello in 1' if isinstance(choices[0][0], TextField) else 'click 1'
        return f'{len(choices)} targets. Say “{example}” or use a unique full name.'
    return 'Choose a number. ' + ' · '.join(f'{i} {item.label[:48]}' for i, (item, _) in enumerate(choices, 1))


def numbered_item(desktop, state, number):
    """Reject stale numbers even if another element now occupies the same spot."""

    saved = getattr(desktop, 'numbers', None)
    if not saved:
        # Nothing is numbered, so "click 7" can still mean a control called 7.
        raise SemanticError('Say show numbers first, then use a displayed number.', handoff=True)
    if not 1 <= number <= len(saved[3]):
        raise SemanticError('Say show numbers first, then use a displayed number.')
    active, page, shown, choices = saved
    old, frame = choices[number - 1]
    current = next((item for item in (*state.text_fields, *state.workflow_targets) if item.id == old.id), None)
    if (active != state.active or page != state.browser_url or monotonic() - shown > 60 or not current
            or desktop.interactions.window_frame(current.element) != frame
            # Only a focused field had its text and caret read; focusing the numbered field itself must not expire it.
            or isinstance(old, TextField) and old.focused and (old.value != current.value or old.selection != current.selection)
            or not (desktop.text.same_target(old, current, typing=False) if isinstance(old, TextField)
                    else desktop.workflows.same_target(old, current))):
        raise SemanticError('The numbered target changed or expired. Say show numbers again.')
    return current


def scoped_menu(desktop, goal, state, targets, payloads):
    """Offer one verified field, title or result and only its relevant operations."""

    field, title = FIELD.fullmatch(goal), title_request(goal)
    window = title and (title['kind'] or '').casefold() == 'window'
    number, result = NUMBER.fullmatch(goal), RESULT.fullmatch(goal)
    if not (field or title or number or result):
        return None
    if not state.active:
        raise SemanticError('Focus an accessible window first.')
    bundle = state.active.bundle_id
    choices = {'none': targets['none']}
    ops = ['STOP', 'UNSUPPORTED']
    intent = {'mode': 'target', 'bundle': bundle, 'operations': ops}
    numbered = number[1] if number else field and field['number']
    controls = [item for item in state.workflow_targets if item.kind == 'control']
    incomplete = state.editor_diagnostics.get('workflow_discovery', {}).get('scan_limit_reached')
    if numbered:
        item = numbered_item(desktop, state, int(numbered))
        if bool(field) != isinstance(item, TextField):
            raise SemanticError('Use type for fields and click for buttons or links.')
        matches = [item]
        intent['numbered'] = (item.id, int(numbered))
    elif field:
        if state.editor_diagnostics.get('scan_limit_reached'):
            raise SemanticError('The field scan was incomplete.')
        name = normalized_label(field['label'].strip('"“”'))
        matches = [item for item in state.text_fields
                   if normalized_label(item.label.rstrip(':')) in {name, name + ' field'}]
    elif title:
        name = title['app'].casefold()
        apps = [key for key, facts in targets.items() if facts.get('scope') == 'application'
                and name in {facts['name'].casefold(), *facts['aliases']}]
        if (len(apps) != 1 or not targets[apps[0]]['running'] or len(targets[apps[0]]['process_identifiers']) != 1):
            raise SemanticError('Name one running app with an accessible window.', handoff=True)
        if not window and apps[0] not in AGENTS.values():
            raise SemanticError('Conversation titles are supported in Claude and Codex.')
        name = title['title'].strip('"“”\x27').casefold()
        if not name.strip():
            raise SemanticError('Say the title to open.')
        if bundle != apps[0]:
            intent['bundle'] = apps[0]
            choices[apps[0]] = targets[apps[0]]
            ops.append('FOCUS_APP_FOR_WORKFLOW')
            return SemanticMenu(goal, choices, {'none': payloads['none']}, intent)
        eligible = [item for item in controls if (item.role == 'AXWindow' if window else item.conversation)]
        matches = [item for item in eligible if item.label.casefold() == name] or [
            item for item in eligible if re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', item.label.casefold())]
        if incomplete and not window:
            raise SemanticError('The conversation scan was incomplete.')
    else:
        if bundle not in CLICK_BROWSERS or incomplete or not state.browser_url:
            raise SemanticError('Open a readable results page in Safari, Chrome or Helium.')
        rank = ordinal(goal)
        links = [item for item in controls if item.result and item.url]
        matches = links[rank - 1:rank] if rank else []
    if len(matches) > 1:
        raise SemanticError(display_numbers(desktop, state, matches, overlay=not window))
    if not matches:
        raise SemanticError('No matching accessible target was found.', handoff=True)
    item = matches[0]
    if field:
        if bundle in TERMINALS:
            raise SemanticError('Terminal input is unavailable.')
        if not (item.can_type or item.focusable and not item.focused):
            raise SemanticError('The requested field does not currently support verified input.')
        choices[item.id] = item.provider_target()
        next_operation = 'TYPE_TEXT' if item.can_type else 'FOCUS_FIELD'
        intent.update(mode='named_field', next_operation=next_operation)
        ops.append(next_operation)
    else:
        choices[item.id] = dict(item.provider_target(), ambiguous=False)
        payloads = {'none': payloads['none']}
        ops.append('PRESS_CONTROL')
    return SemanticMenu(goal, choices, payloads, intent)


def local_help(desktop, state):
    """Describe observed capabilities without a provider request."""

    examples = ['open an app']
    if not state.ax_trusted or not state.active:
        return 'Open an app. Enable Accessibility for more commands.'
    if any(item.kind == 'control' for item in state.workflow_targets) or state.text_fields:
        examples.append('show numbers')
    if any(item.can_type for item in state.text_fields) and state.active.bundle_id not in TERMINALS:
        examples.append('type hello')
    if any(item.can_type and item.selection[1] for item in state.text_fields):
        examples.append('copy this into a new note')
    if state.active.bundle_id in AGENTS.values():
        examples.append('ask ' + next(name.title() for name, key in AGENTS.items() if key == state.active.bundle_id) + ' to explain')
    if state.active.bundle_id in CLICK_BROWSERS:
        examples.append('search GitHub for MLX')
    return ' · '.join(examples)


def selected_text(desktop):
    """Read one bounded native selection locally. Retain its identity for the approval check."""

    state = desktop.snapshot()
    if (not state.ax_trusted or not state.active or state.editor_diagnostics.get('front_app_check') == 'disagreed'
            or state.active.bundle_id in TERMINALS):
        raise SemanticError('Focus a readable selection first.')
    text = desktop.text
    app = text.application(state.active.pid)
    node = text.read(app, 'AXFocusedUIElement')
    window = text.read(app, 'AXFocusedWindow')
    text.scan_deadline = monotonic() + 0.5
    if node is None or window is None or not text.safe_ancestry(node):
        raise SemanticError('The current selection cannot be read safely.')
    field = next((f for f in state.text_fields if f.can_type and text.equal(f.element, node)), None)
    if field:
        start, length = field.selection
        value = field.value.encode('utf-16-le')[start*2:(start+length)*2].decode('utf-16-le')
    else:
        value = text.read(node, 'AXSelectedText')
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise SemanticError('Select between 1 and 4096 readable characters.')
    return state.active, window, node, value

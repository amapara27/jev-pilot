"""Run the shared observe/Jev/effect/verify loop for accessible desktop workflows."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from threading import Event
import re
import sys
from time import perf_counter, monotonic, sleep
from typing import Callable

from .decision import JevCallError, request_choices, select_action
from .commands import FIELD, TITLE, NUMBER, RESULT, SELECT_FILE, LOCAL, LEARN, SELECTIONS, spoken_number, text_edit, title_request, vocabulary, ordinal
from .agent_control import agent_prompt
from .config import ConfigurationError, load_api_key
from .models import ActionCandidate, JevDecision, Request
from .desktop import DesktopError, DesktopState
from .safety import blocked_goal, disposition
from . import followup
from .verification import Settled, verify_action, editor_readiness, note_body, same_created_note
from .semantics import SemanticError, SemanticMenu, PREPARATION_OPERATIONS, TYPING_START, required_workflow_operations
from .text_input import TextInputError
from .targeting import local_help, selected_text, clear_numbers, display_numbers
from .transfer import transfer_request
from .web_navigation import SITE_NAMES, WEB_OPERATIONS, search_url
from .interactions import BROWSER_COMMANDS, QUOTES, WINDOW_COMMANDS, command_actions, action_operation
from .find import find_request
from .generic import eligible, run as run_generic


MAX_STEPS = 4
DRAFT_MAX_AGE = 3
# One worker: Jev calls never overlap, and the caller's thread stays free to pump the panel and notice Stop.
_JEV_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jev")
_session_key: str | None = None


@dataclass(frozen=True)
class DraftDecision:
    """The first observation and provider request for one possible final transcript."""

    goal: str
    before: DesktopState
    menu: SemanticMenu
    future: Future[JevDecision]
    created_at: float


def _goal_commands(goal, required, desktop):
    """Keep explicit keyboard commands and any insertion in spoken order."""

    prompt = agent_prompt(goal)
    desktop.request.agent_bundle = prompt.bundle if prompt else None
    desktop.request.layout_index = 0
    if hasattr(desktop, 'interactions'):
        desktop.interactions.edit = text_edit(goal)
    desktop.request.title = title_request(goal)
    desktop.request.result = RESULT.fullmatch(goal)
    desktop.request.number = NUMBER.fullmatch(goal)
    desktop.request.field = FIELD.fullmatch(goal)
    desktop.request.named_click |= goal.casefold().rstrip('.!?') in LOCAL or bool(desktop.request.number)
    desktop.request.numbering = goal.casefold().rstrip('.!?') == 'show numbers' or bool(desktop.request.number)
    if desktop.request.number and getattr(desktop, 'numbers', None):
        # Re-observe a duplicate chat title in the same sidebar scope as its original badges.
        if all(getattr(item, 'conversation', False) for item, _ in desktop.numbers[3]):
            desktop.request.numbering = False
    # Tab, page, zoom, scroll and window commands never read a field, so their scans skip text and page controls.
    desktop.request.commands_only = False
    if prompt:
        return (['enter'], ['TYPE_TEXT', 'enter'], None) if prompt.send else ([], [], None)
    if desktop.request.title or SELECT_FILE.fullmatch(goal):
        return [], [], None
    commands = command_actions(goal)
    desktop.request.commands_only = bool(commands) and required <= {'KEYBOARD_ACTION', 'SCROLL'} and all(
        item in BROWSER_COMMANDS | WINDOW_COMMANDS | {'select_tab'} or item.startswith('scroll_') for item in commands)
    ordered = command_actions(goal, with_positions=True)
    masked = re.sub(QUOTES, lambda match: ' ' * len(match.group()), goal)
    typing = TYPING_START.search(masked)
    if commands and typing and 'TYPE_TEXT' in required:
        ordered.append((typing.end(), 'TYPE_TEXT'))  # where the typed words begin, after a "find" that opens their field
    return commands, [command for _, command in sorted(ordered)], typing


def _decision_inputs(before, menu, required, remaining, ordered, inserted_field=None):
    """Apply the same next-command filter and provider facts to drafts and live decisions."""

    state = before.provider_state()
    workflow = bool(required - {"TYPE_TEXT"})
    state.update(verified_steps=[], pending_payload_id=None, recent_actions=[],
                 required_operations=sorted(required) if workflow else [],
                 remaining_operations=sorted(remaining) if workflow else [])
    if ordered is not None:
        next_command = ordered[0] if ordered else None
        menu = SemanticMenu(menu.goal, {
            key: facts for key, facts in menu.targets.items()
            if facts.get('scope') != 'interaction' or facts.get('command') == next_command
            and (next_command != 'enter' or inserted_field is None or facts.get('field_id') == inserted_field.id)
        }, menu.payloads, menu.intent)
        state['next_command'] = next_command
        state['remaining_operations'] = sorted(remaining | {
            'TYPE_TEXT' if item == 'TYPE_TEXT' else action_operation(item) for item in ordered})
    return menu, state


def _with_key(call, client):
    """Run one Jev request with the caller's client, or the saved key; a failure drops the key so a fixed one is reread."""

    global _session_key
    if client is not None:
        return call(api_key=None, client=client)
    key = _session_key = _session_key or load_api_key()
    try:
        return call(api_key=key, client=None)
    except (JevCallError, ConfigurationError):
        _session_key = None
        raise


def _select(goal, state, menu, model, client):
    """Resolve a decision with the same configuration in both call paths."""

    return _with_key(lambda **access: select_action(goal, state, menu, model=model, **access), client)


def spoken_goal(goal, desktop):
    """Recover unambiguous command words and keep recognized payloads literal."""

    if blocked_goal(goal):
        return goal
    if getattr(desktop, 'numbers', None):
        # Only while badges are shown is "click two" a number; dictated text keeps homophones like "in to".
        click = re.fullmatch(r'((?:click|tap|press|choose)\s+(?:number\s+)?)([a-z]+(?:[\s-][a-z]+)?)([.!?]?)', goal, re.I)
        field = re.fullmatch(r'((?:type|enter|write|insert)\s+.+\s+(?:in|into)\s+(?:the\s+)?(?:field\s+)?)'
                             r'([a-z]+(?:[\s-][a-z]+)?)([.!?]?)', goal, re.I)
        match = click or field
        number = match and spoken_number(match[2], homophones=bool(click))
        if number:
            goal = f'{match[1]}{number}{match[3]}'
    # ASR sometimes joins an explicit verb to an app or search destination.
    joined = re.fullmatch(r'(open)([^\s].*?)[.!?]?', goal, re.I)
    if joined:
        spaced = f'{joined[1]} {joined[2]}'
        name = vocabulary(spaced).split(maxsplit=1)[1]
        aliases = desktop.application_aliases()
        if name.casefold() not in aliases or goal.casefold().rstrip('.!?') in aliases:
            return None
        goal = spaced
    if (re.search(r'\b(?:in|into)\s+(?:the\s+)?.+\s+(?:field|box)[.!?]?$', goal, re.I)
            and not FIELD.fullmatch(goal) and not required_workflow_operations(goal)):
        # A broken field command must not reach unrelated app controls.
        return None
    goal = re.sub(rf'^(search)(?=(?:finder|{SITE_NAMES})\s+for\s+)', r'\1 ', goal, flags=re.I)
    separator = re.search(r'\b(?:window|conversation|chat|thread)\s+(and)\s+', goal, re.I)
    if separator:
        candidate = goal[:separator.start(1)] + 'in' + goal[separator.end(1):]
        named = TITLE.fullmatch(vocabulary(candidate))
        if named and named[3].casefold() in desktop.application_aliases():
            goal = candidate
    # A single ASR sentence period is outside a quoted term or replacement.
    # Dictation and agent prompts preserve their text, including punctuation.
    if goal.endswith('.') and not goal.endswith('..'):
        operations = required_workflow_operations(goal)
        if operations in ({'SEARCH'}, {'SEARCH_WEB'}) or re.fullmatch(r'replace .+ with .+', goal, re.I):
            goal = goal[:-1]
    if re.fullmatch(r'[\w’\-]+[.!?]*', goal) and not command_actions(goal):
        # An isolated misheard word must not open or focus an unrelated app.
        return None
    return goal


def prepare_draft(goal, desktop, submit, *, model, client):
    """Observe on the caller's AppKit thread and submit only the provider work."""

    key = goal.strip().casefold().rstrip('.!?')
    if route(goal, desktop) == 'generic':
        return None  # the generic loop takes it; a fast-path draft would be a wasted request
    if (not goal.strip() or blocked_goal(goal) or key in LOCAL or key in SELECTIONS or LEARN.fullmatch(goal)
            or vocabulary(goal) != goal or 'what can i say here'.startswith(key)
            or getattr(desktop, 'numbers', None) or re.match(r'(?i)(?:click|choose|press|tap|learn)\b', goal)):
        return None
    created_at = monotonic()
    desktop.request = Request()
    required = required_workflow_operations(goal)
    desktop.request.named_click = 'PRESS_CONTROL' in required
    desktop.request.commands, ordered, _ = _goal_commands(goal, required, desktop)
    before = desktop.snapshot()
    if required - WEB_OPERATIONS and not before.ax_trusted or before.editor_diagnostics.get('front_app_check') == 'disagreed':
        return None
    menu, state = _decision_inputs(before, desktop.semantic_menu(goal, before), required, required, ordered or None)
    return DraftDecision(goal, before, menu, submit(_select, goal, state, menu, model, client), created_at)


def goal_report(goal):
    """Start the same run report for text, voice, and speech rejected before dispatch."""

    return {
        "schema_version": 3, "goal": goal, "outcome": "failed", "python_executable": sys.executable,
        "effect_sent": False, "verified": False,
        "completion_scope": "selected_action", "timings_ms": {}, "steps": [],
    }


def route(goal, desktop):
    """The one decision about who handles a request, before any scan of the screen.

    blocked: refused. local: answered on this Mac. click: a control named by the user. fast: an older command. Both go
    to the old loop, which may hand over; for a click only the labels the user named leave the Mac in either loop.
    generic: the generic loop.
    """

    raw, goal = goal, vocabulary(goal)
    key = goal.strip().casefold().rstrip('.!?')
    if blocked_goal(goal):
        return 'blocked'
    if key in LOCAL or LEARN.fullmatch(goal):
        return 'local'
    if transfer_request(goal):
        return 'generic'
    if find_request(goal):
        front = desktop.frontmost()
        # While Finder is in front, an unnamed "find" is a file search, as before.
        if front is None or front.bundleIdentifier() != 'com.apple.finder' or not re.match(r'\W*(?:\w+\s+){0,3}?(?:find|locate)\b', goal, re.I):
            return 'generic'
    if not eligible(raw):
        return 'click'
    if not goal.strip():
        return 'fast'  # it reports the empty request
    if (key in SELECTIONS or NUMBER.fullmatch(goal) or command_actions(goal)
            or re.match(r'\s*(?:please\s+)?(?:open|launch|focus|switch\s+to|go\s+to)\b', goal, re.I)):
        return 'fast'
    required = required_workflow_operations(goal)
    if required == {'SEARCH'} and not re.search(r'\bfinder\b', goal, re.I):
        front = desktop.frontmost()  # an unnamed search means Finder only while Finder is in front
        return 'fast' if front is not None and front.bundleIdentifier() == 'com.apple.finder' else 'generic'
    return 'fast' if required else 'generic'


def _timer(report, prefix=''):
    """Add each stage's cost to the report, summed across steps. Both loops use it."""

    stage = perf_counter()

    def timing(name):
        nonlocal stage
        now = perf_counter()
        report['timings_ms'][prefix + name] = report['timings_ms'].get(prefix + name, 0) + round((now - stage) * 1_000)
        stage = now

    return timing


def _pump(future, cancelled, idle, idle_end):
    """Keep the caller's panel alive until Jev answers or the user stops. Both loops wait here."""

    try:
        while not future.done() and not cancelled():
            if idle is not None:
                idle()
            wait((future,), timeout=0.05)
    finally:
        if idle_end is not None:
            idle_end()


def run_goal(goal: str, desktop: object, **options) -> dict[str, object]:
    """One spoken command: a follow-up on the last one ("do that again", "no, the second one", "undo that"), or a new one,
    recorded so it can be followed up."""

    follow = None if options.get('dry_run') or options.get('allowed_operations') is not None else followup.kind(goal)
    memory = getattr(desktop, 'memory', None)
    if memory is None:
        memory = desktop.memory = []
    last = getattr(desktop, 'last_command', None)  # (goal, report): the last command carried out, even with no effect
    if follow == 'undo_word' and not memory:
        follow = None  # the single word keeps pressing Undo in the app in front
    if follow is None:
        return _recorded(goal, desktop, options)
    report = goal_report(goal)
    report.update(route='follow', follow=follow)
    if follow in {'undo', 'undo_word'}:
        if not memory:
            report.update(outcome='unsupported', reason='There is nothing of mine to undo.')
            return report
        outcome, reason, sent = followup.undo(desktop, memory[-1], options.get('cancel_event'))
        report.update(outcome=outcome, reason=reason, effect_sent=sent, verified=outcome == 'completed')
        if outcome == 'completed':
            done = memory.pop()
            desktop.last_command = (done.goal, done.report)  # "do that again" now does the undone command again
        return report
    if last is None:
        report.update(outcome='unsupported', reason='There is no earlier command to follow up.')
        return report
    previous, before = last
    done = memory[-1] if memory and memory[-1].report is before else None
    words = followup.typed(done)
    if follow == 'again':
        if words:  # typing again needs no Jev request, so the words never leave the Mac again
            return {**_recorded(previous, desktop, options, local=lambda: followup.type_here(desktop, words)), 'follow': 'again', 'goal': goal}
        return {**_recorded(previous, desktop, options), 'follow': 'again', 'goal': goal}  # the report keeps what was said
    if follow == 'correct' and words:
        match = followup.CORRECT.fullmatch(goal.strip())
        instead = (match['what'] or match['meant']).strip().strip('"“”')
        if not ordinal(instead):
            outcome, reason, sent = followup.undo(desktop, done, options.get('cancel_event'))
            if outcome != 'completed':
                report.update(outcome=outcome, reason=f'The earlier text could not be undone: {reason}', effect_sent=sent)
                return report
            memory.pop()
            return {**_recorded(goal, desktop, options, local=lambda: followup.type_here(desktop, instead)), 'follow': follow}
    position = None
    if follow in {'next', 'previous'}:
        _, picked, _ = followup.chosen(before)
        picked = picked or ordinal(previous)
        position = picked and picked + (1 if follow == 'next' else -1)
        if not position:
            report.update(outcome='unsupported', reason='There is no other one next to it to open.')
            return report
    target, number = followup.corrected(goal if follow == 'correct' else 'no, x', previous, before, position)
    tabbed = done is not None and any(isinstance(c, followup.TabChange) and c.after > c.before for c in done.scene)
    if target is None and number != 'last':
        report.update(outcome='unsupported', reason="I couldn't tell which one you meant instead; say its name.")
        return report
    if done is not None and not (follow in {'next', 'previous'} and tabbed):
        outcome, reason, sent = followup.undo(desktop, done, options.get('cancel_event'))
        if outcome != 'completed':
            report.update(outcome=outcome, reason=f'The earlier choice could not be undone: {reason}', effect_sent=sent)
            return report
        memory.pop()
    if number == 'last':
        from .generic import observe
        positions = [e.state['position'] for e in observe(desktop)['elements'] if 'position' in e.state]
        target = positions and followup.corrected(goal, previous, before, max(positions))[0]
        if not target:
            target = None
    fixed = _recorded(target, desktop, options) if target else {**report, 'outcome': 'unsupported',
                                                                'reason': "I couldn't find the one you meant."}
    seen = fixed.get('verified') or any(step.get('verified') for step in fixed.get('steps', ()))
    if fixed['outcome'] != 'completed' and not seen and done is not None and memory is not None:
        # The one asked for isn't there, and nothing it tried took effect: put the earlier choice back.
        _recorded(previous, desktop, options)
        # Say what the user needs to know (no such choice), not how the search for it went.
        fixed.update(outcome='unsupported', reason="I couldn't find the one you meant here, so the earlier choice was put back.")
    return {**fixed, 'follow': follow}


def _typed(goal, run):
    """A report for typing done here, without a Jev request."""

    report = goal_report(goal)
    report.update(route='follow', effect_sent=True)
    try:
        run()
    except TextInputError as error:
        report.update(outcome='failed', reason=str(error), effect_sent=error.effect_sent)
        return report
    step = {'index': 1, 'decision': {'semantic': {'operation': 'TYPE_TEXT', 'target': {}}}, 'effect_sent': True, 'verified': True}
    report.update(outcome='completed', verified=True, completion_scope='single_insertion', steps=[step])
    return report


def _recorded(goal, desktop, options, local=None):
    """Run one new command and remember what it changed, so it can be repeated, corrected or undone.

    `local` does the command here instead (typing words already known), under the same record."""

    text = getattr(desktop, 'text', None)
    record = text is not None and not options.get('dry_run')
    if record:
        text.journal = []
        try:
            before = followup.scene(desktop)
        except Exception:
            before = followup.Scene()
    try:
        report = _typed(goal, local) if local else _run(goal, desktop, **options)
    finally:
        journal = text.journal if record else []
        if record:
            text.journal = None
    if not record:
        return report
    desktop.last_command = (goal, report)
    if not report.get('effect_sent'):
        return report
    try:
        after = followup.scene(desktop)
    except Exception:
        after = followup.Scene()
    changes = [change for change in journal if change.seal()]
    scene = followup.differences(desktop, before, after, any(isinstance(c, followup.KeyChange) for c in changes))
    if not report.get('verified') and not any(step.get('verified') for step in report.get('steps', ())):
        # Nothing was seen to happen: keep only what was read back as changed, never a step taken on trust.
        changes = [c for c in changes if isinstance(c, (followup.TextChange, followup.ControlChange,
                                                        followup.ScrollChange, followup.StyleChange))]
        if not changes and not scene:
            return report
    if changes and all(change.nothing for change in changes) and not scene:
        return report  # select all, copy: nothing to put back, so undo reaches the command before
    if not changes and not scene and journal and all(change.kept for change in journal):
        return report  # every setting it touched reads as it was (picked again, sorted again): nothing to put back
    if not changes and not scene:
        changes = [followup.Lasting()]  # something happened that wasn't recorded; never skip past it to an older command
    desktop.memory = (getattr(desktop, 'memory', None) or [])[-(followup.MEMORY - 1):] + [
        followup.Done(goal, report, [c for c in changes if not c.nothing], scene)]
    return report


def _run(goal: str, desktop: object, **options) -> dict[str, object]:
    """Send a request to the loop route() picked; the old loop may hand over what it found nothing for."""

    # A restricted run (dry run, streaming clause, queued app) never reaches the generic loop.
    restricted = bool(options.get('dry_run') or options.get('allowed_operations') is not None
                      or options.get('stream_app') or options.get('intended_bundle'))
    desktop.cancel_event = options.get('cancel_event')
    chosen = route(goal, desktop)
    if restricted and chosen == 'generic':
        chosen = 'fast'
    report = goal_report(goal) if chosen == 'generic' else _run_fast_path(goal, desktop, **options)
    # A hand-over also needs every effect already sent to be verified.
    handed = report.pop('handoff', False) and chosen in {'fast', 'click'} and not restricted and all(
        step['verified'] for step in report['steps'] if step['effect_sent'])
    report['route'] = f'{chosen}, generic' if handed else chosen
    if chosen != 'generic' and not handed:
        return report
    hint = report.get('reason') if NUMBER.fullmatch(goal) else None
    started, timing = perf_counter(), _timer(report, 'generic_')
    model, client = options.get('model', 'jev-latest'), options.get('client')
    cancel = options.get('cancel_event')

    def ask(state, questions):
        future = _JEV_WORKER.submit(_with_key, lambda **access: request_choices(state, questions, model=model, **access), client)
        _pump(future, lambda: cancel is not None and cancel.is_set(), options.get('idle'), options.get('idle_end'))
        if not future.done():
            raise KeyboardInterrupt
        return future.result()

    try:
        run_generic(report, vocabulary(goal), desktop, ask=ask,
                    approve=options.get('approve', lambda _: False), cancel_event=options.get('cancel_event'),
                    auto_approve_basic=options.get('auto_approve_basic', False), timing=timing)
        if hint and report['outcome'] == 'unsupported':
            report['reason'] = hint  # no control is called 7, so the number meant a badge
    except (DesktopError, JevCallError, ConfigurationError, SemanticError, TextInputError) as error:
        if isinstance(error, TextInputError) and report['steps']:
            report['steps'][-1]['effect_sent'] = error.effect_sent
            report['effect_sent'] = any(item['effect_sent'] for item in report['steps'])
        report.update(outcome='failed', reason=str(error))
    except KeyboardInterrupt:
        if cancel is not None and not cancel.is_set():
            cancel.set()  # Control-C; a stopped command is already set and must not end the session
        report.update(outcome='cancelled', reason='Interrupted; any already sent effect cannot be undone.')
    except Exception as error:
        report.update(outcome='failed', reason=f'Native or provider integration failed ({type(error).__name__}).')
    finally:
        report['timings_ms']['generic'] = round((perf_counter() - started) * 1_000)
        report['timings_ms']['total'] = report['timings_ms'].get('total', 0) + report['timings_ms']['generic']
    return report


def _local_command(goal, key, desktop, report, *, dry_run, whole):
    """Show or hide numbers, learn a pronunciation, or list what can be said; nothing leaves the Mac."""

    if not whole:
        raise DesktopError('Local commands require a complete utterance.')
    if dry_run:
        report.update(outcome='dry_run')
        return
    if LEARN.fullmatch(goal):
        try:
            vocabulary(goal, save=True)
        except ValueError as error:
            raise DesktopError(str(error)) from error
        message = 'Saved pronunciation on this Mac.'
    elif key == 'hide numbers':
        message = 'Numbers hidden.'
    else:
        desktop.request.named_click = True
        desktop.request.commands, _, _ = _goal_commands(goal, set(), desktop)
        state = desktop.snapshot()
        if key == 'show numbers':
            if not state.ax_trusted or state.editor_diagnostics.get('front_app_check') == 'disagreed':
                raise DesktopError('Focus an accessible window first.')
            items = [item for item in state.workflow_targets if item.kind == 'control']
            message = display_numbers(desktop, state, items + list(state.text_fields), overlay=True)
        else:
            message = local_help(desktop, state)
    report.update(outcome='completed', completion_scope='local', verified=True, reason=message)


def _legal_step(goal, action, decision, report, *, required, verified, pressed, ordered, next_command, commands,
                typing, prepared_field, trusted):
    """Refuse a chosen step that skips, repeats or swaps part of the request. Reads no screen and sends nothing."""

    if ordered and action.kind in {'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL'}:
        selected = 'TYPE_TEXT' if action.kind == 'TYPE_TEXT' else action.parameters['command']
        if selected != next_command:
            raise DesktopError('The selected input action skipped the next explicit command; no effect was sent.')
    if action.kind == 'TYPE_TEXT' and 'TYPE_TEXT' in verified:
        raise DesktopError('The insertion already verified; it was not repeated.')
    if ordered and action.kind == 'PRESS_CONTROL' and 'PRESS_CONTROL' not in required:
        raise DesktopError('Explicit keyboard commands must use their grounded command target; no generic press was sent.')
    if action.kind == 'TYPE_TEXT' and commands and typing:
        payload = decision.semantic['payload']
        tails = [position for position, _ in command_actions(goal, with_positions=True) if position > typing.start()]
        if tails and payload['end'] > min(tails):
            raise SemanticError('The chosen typing span includes an explicit command tail; quote it to type those words literally.')
    if action.parameters.get("continue_typing") and not trusted:
        raise TextInputError("Typing preparation requires macOS Accessibility permission.")
    if (action.kind == "TYPE_TEXT" and bool((required & {"CREATE_NOTE", "PRESS_CONTROL"}) - verified)
            or action.kind in {"SELECT_ITEM", "OPEN_ITEM"} and "SEARCH" in required and "SEARCH" not in verified):
        report["outcome"] = "incomplete"
        report["reason"] = "Jev skipped a required creation/search prerequisite; no effect was sent."
        return False
    if action.kind in {"CREATE_NOTE", "SEARCH", "SELECT_ITEM", "OPEN_ITEM"} and action.kind in verified:
        raise DesktopError("This workflow effect already verified; it was not repeated.")
    if action.kind == "PRESS_CONTROL" and action.parameters["element_id"] in pressed:
        raise DesktopError("This control effect already verified; it was not repeated.")
    if prepared_field is not None and action.kind in {"TYPE_TEXT", "FOCUS_FIELD"} and action.parameters["element_id"] != prepared_field.id:
        raise DesktopError("Jev selected a different editor from the verified preparation; no effect was sent.")
    return True


def _run_fast_path(
    goal: str,
    desktop: object,
    *,
    model: str = "jev-latest",
    dry_run: bool = False,
    approve: Callable[[ActionCandidate], bool] = lambda _: False,
    client: object | None = None,
    cancel_event: Event | None = None,
    allowed_operations: set[str] | None = None,
    intended_bundle: str | None = None,
    stream_app: str | None = None,
    auto_approve_basic: bool = False,
    draft: DraftDecision | None = None,
    speech_ended_at: float | None = None,
    idle: Callable[[], object] | None = None,
    idle_end: Callable[[], object] | None = None,
) -> dict[str, object]:
    """Let Jev select each prerequisite; never repeat a sent or uncertain insertion."""

    report = goal_report(goal)
    started, timing = perf_counter(), _timer(report)
    pending_payload_id = None
    created_note = None
    prepared_field = None
    inserted_field = None
    pressed_controls = set()
    recoveries = 0
    verified_operations = set()
    command_index = 0

    def cancellation_requested() -> bool:
        """Stop before another provider request or native effect after voice Stop."""

        if cancel_event is not None and cancel_event.is_set():
            report["outcome"] = "cancelled"
            report["reason"] = "Stopped before the next desktop effect; completed effects remain."
            return True
        return False

    sharing = None
    consume_numbers = False
    desktop.request = Request()
    try:
        if not goal.strip():
            raise DesktopError("Enter a nonempty text goal.")
        if cancellation_requested():
            return report
        goal = vocabulary(goal)
        key = goal.strip().casefold().rstrip('.!?')
        if blocked_goal(goal):
            report["outcome"] = "blocked"
            report["reason"] = "This request is outside the local safety boundary."
            return report
        field = FIELD.fullmatch(goal)
        consume_numbers = bool(NUMBER.fullmatch(goal) or field and field['number'])
        if not consume_numbers and getattr(desktop, 'numbers', None):
            clear_numbers(desktop)
        if key in LOCAL or LEARN.fullmatch(goal):
            _local_command(goal, key, desktop, report, dry_run=dry_run, whole=allowed_operations is None)
            return report
        if key in SELECTIONS:
            destination, goal = SELECTIONS[key]
            draft = None
            if allowed_operations is not None:
                raise DesktopError('Selection sharing requires a complete utterance.')
            source, window, node, value = selected_text(desktop)
            if blocked_goal(value):
                raise DesktopError('The selection is outside the local safety boundary.')
            if dry_run:
                report.update(outcome='dry_run')
                return report
            consent = ActionCandidate('share_selection', 'SHARE_SELECTION', {'requires_confirmation': True},
                                      f'Share {len(value)} selected characters from {source.name} with {destination}?')
            if cancellation_requested():
                return report
            granted = approve(consent)
            if cancellation_requested():
                return report
            if not granted:
                report.update(outcome='rejected')
                return report
            active, current_window, current, content = selected_text(desktop)
            if (active != source or not desktop.text.equal(window, current_window)
                    or not desktop.text.equal(node, current) or value != content):
                raise DesktopError('The selection changed during approval.')
            sharing = destination
            if destination in {'Claude', 'Codex'}:
                desktop.request.local_prompt = 'Explain this selection:\n' + value
        required = required_workflow_operations(goal)
        desktop.request.named_click = 'PRESS_CONTROL' in required
        workflow = bool(required - {"TYPE_TEXT"})
        limit = 8 if workflow else MAX_STEPS
        commands, ordered, typing = _goal_commands(goal, required, desktop)
        desktop.request.commands = commands

        index = -1
        while index + 1 < limit:
            index += 1
            if cancellation_requested():
                return report
            using_draft = index == 0 and draft is not None
            if using_draft:
                wait_started = monotonic()
                status = 'hit'
                if draft.goal != goal:
                    status = 'miss_text'
                elif intended_bundle is not None or stream_app is not None or allowed_operations is not None:
                    status = 'none'
                if status == 'hit' or client is not None:
                    # A client supplied by the caller may not support overlapping requests.
                    _pump(draft.future, cancellation_requested, idle, idle_end)
                if cancellation_requested():
                    return report
                if status == 'hit':
                    if monotonic() - draft.created_at >= DRAFT_MAX_AGE:
                        status = 'stale_fallback'
                    else:
                        try:
                            decision = draft.future.result()
                            if decision.selected_candidate is None:
                                status = 'stale_fallback'
                        except Exception:
                            status = 'stale_fallback'
                report['draft'] = {'status': status, 'wait_ms': round((monotonic() - wait_started) * 1_000)}
                using_draft = status == 'hit'
                if not using_draft:
                    draft = None
            report["verified"] = False
            before: DesktopState = draft.before if using_draft else desktop.snapshot()
            if inserted_field is not None and command_index < len(ordered) and ordered[command_index] == 'enter':
                current = next((item for item in before.text_fields if item.id == inserted_field.id), None)
                if not current or not desktop.text.same_target(inserted_field, current, typing=True):
                    raise TextInputError('The inserted text, caret or focus changed before explicit Enter; no submission was sent.')
            if index == 0 and intended_bundle and (before.active is None or before.active.bundle_id != intended_bundle):
                raise DesktopError("The queued instruction's intended app changed; no effect was sent.")
            if created_note is not None and 'TYPE_TEXT' in required - verified_operations:
                deadline = monotonic() + 3
                while True:
                    if cancellation_requested():
                        return report
                    if not same_created_note(desktop, created_note, before):
                        raise DesktopError('The newly created note changed while waiting for its body; no text was sent.')
                    body = note_body(before)
                    if not body.focused or body.can_type:
                        break
                    if monotonic() >= deadline:
                        report.update(outcome='incomplete', editor_readiness=editor_readiness(before),
                                      reason='The note was created, but its body did not expose readable text and a valid caret within three seconds; creation was not repeated.')
                        return report
                    cancel_event.wait(0.05) if cancel_event is not None else sleep(0.05)
                    before = desktop.snapshot()
                timing('editor_readiness')
            menu = draft.menu if using_draft else desktop.semantic_menu(goal, before)
            menu = SemanticMenu(goal, {key: facts for key, facts in menu.targets.items() if key not in pressed_controls}, menu.payloads, menu.intent)
            if prepared_field is not None:
                current = next((item for item in before.text_fields if item.id == prepared_field.id), None)
                if not current or not desktop.text.same_target(prepared_field, current, typing=False):
                    raise DesktopError("The workflow's prepared editor or window changed; no further effect was sent.")
                if "TYPE_TEXT" in required - verified_operations:
                    menu = SemanticMenu(goal, {key: facts for key, facts in menu.targets.items()
                                              if key in {"none", current.id}}, menu.payloads, menu.intent)
            if created_note is not None and "TYPE_TEXT" in required - verified_operations:
                if not same_created_note(desktop, created_note, before):
                    raise DesktopError("The newly created note or its editor changed; no further effect was sent.")
                body = note_body(before)
                menu = SemanticMenu(goal, {key: facts for key, facts in menu.targets.items()
                                          if key in {"none", body.id}}, menu.payloads, menu.intent)
            next_command = ordered[command_index] if command_index < len(ordered) else None
            if not using_draft:
                menu, state = _decision_inputs(before, menu, required, required - verified_operations,
                                               ordered[command_index:] if ordered else None, inserted_field)
            report["observed_app"] = before.active.name if before.active else None
            if before.editor_diagnostics.get("front_app_check") == "disagreed":
                raise DesktopError("macOS gave two different answers about which app is in front; no request or effect was sent. "
                                   "Click the window you want and say it again.")
            report["accessibility_trusted"] = before.ax_trusted
            report["editor_readiness"] = editor_readiness(before)
            report["target_ids"], report["payload_ids"] = list(menu.targets), list(menu.payloads)
            timing("observation")
            if required - WEB_OPERATIONS and not before.ax_trusted:
                report["outcome"] = "failed"
                report["reason"] = (
                    "Typing and Notes/Finder workflows require macOS Accessibility permission for this Python host. "
                    "Run python -m app --request-accessibility from the same terminal, enable the identified host "
                    "in System Settings > Privacy & Security > Accessibility, and restart it if needed. "
                    "No Jev request or desktop effect was sent."
                )
                return report
            if not using_draft:
                # Prior verified operations help Jev advance through preparation.
                state["verified_steps"] = [item["decision"]["semantic"]["operation"] for item in report["steps"] if item["verified"]]
                state["pending_payload_id"] = pending_payload_id
                state["recent_actions"] = [{"operation": item["decision"]["semantic"]["operation"],
                                            "target_id": item["decision"]["semantic"]["target_id"],
                                            "effect_sent": item["effect_sent"], "verified": item["verified"],
                                            "outcome": item.get("outcome")}
                                           for item in report["steps"][-8:]]
                pending = _JEV_WORKER.submit(_select, goal, state, menu, model, client)
                _pump(pending, cancellation_requested, idle, idle_end)
                if not pending.done():
                    return report  # the late answer is discarded; the worker finishes it unseen
                decision = pending.result()
            action = decision.selected_candidate
            # Substitute only at the native boundary. Keep private text out of Jev and saved decisions.
            if action and sharing:
                if action.kind == 'TYPE_TEXT':
                    if action.parameters['bundle_identifier'] != (desktop.request.agent_bundle or 'com.apple.Notes'):
                        raise DesktopError('The approved selection destination changed.')
                    action = replace(action, parameters={**action.parameters, 'text': desktop.request.local_prompt or value})
                elif action.kind == 'SEARCH_WEB':
                    if sharing != 'Google' or decision.semantic['target'].get('site') != 'google':
                        raise DesktopError('The approved search destination changed.')
                    url = search_url('google', value)
                    if not url:
                        raise DesktopError('Select a single line for a Google search.')
                    action = replace(action, parameters={**action.parameters, 'url': url})
            report["decision"] = decision.to_dict()
            step = {"index": index + 1, "decision": decision.to_dict(), "effect_sent": False, "verified": False}
            report["steps"].append(step)
            timing("jev")
            if cancellation_requested():
                return report
            if allowed_operations is not None and decision.semantic["operation"] not in allowed_operations:
                report["outcome"] = "unsupported"
                report["reason"] = "Streaming app clauses may only open or focus an app; this effect was withheld."
                return report
            if stream_app and action is not None and action.parameters.get("bundle_identifier") != stream_app:
                raise DesktopError("The streaming decision did not match the explicitly named app; no effect was sent.")
            payload_id = decision.semantic["payload_id"]
            if pending_payload_id is not None and payload_id not in {"none", pending_payload_id}:
                raise SemanticError("Jev changed the prepared typing payload; no further effect was sent.")
            if decision.semantic["operation"] == "STOP":
                wanted = menu.intent['bundle'] if menu.intent.get('mode') == 'app' else stream_app
                if wanted and before.active and before.active.bundle_id == wanted:
                    current = desktop.snapshot()
                    if current.active != before.active:
                        raise DesktopError('The requested already-active app changed during the decision.')
                    step.update(verified=True, outcome='already_active')
                    report.update(outcome='completed', verified=True, completion_scope='already_active')
                    return report
                if required == {"PRESS_CONTROL"} and pressed_controls:
                    report.update(outcome="completed", verified=True, completion_scope="verified_actions",
                                  reason="Jev stopped after observable control effects; arbitrary goal completion is not proven.")
                    return report
                report["outcome"] = "incomplete" if index else "stopped"
                report["handoff"] = not index
                report["reason"] = "Jev selected STOP before the requested effects were verified; no further effect was sent."
                return report
            if action is None:
                report["outcome"] = "unsupported"
                report["handoff"] = True
                report["reason"] = (f"Nothing in {before.active.name if before.active else 'the app in front'} (the app in front) "
                                    "matches this command; no effect was sent.")
                return report
            if not _legal_step(goal, action, decision, report, required=required, verified=verified_operations,
                               pressed=pressed_controls, ordered=ordered, next_command=next_command, commands=commands,
                               typing=typing, prepared_field=prepared_field, trusted=before.ax_trusted):
                return report
            if decision.semantic["operation"] in PREPARATION_OPERATIONS and payload_id != "none":
                pending_payload_id = payload_id
            if created_note is not None and action.kind == "TYPE_TEXT":
                body = note_body(before)
                if action.parameters["element_id"] != body.id or body.value != "" or body.selection != (0, 0):
                    raise DesktopError("The new note is not an empty body with a readable starting caret; no text was sent.")

            def validate_target() -> DesktopState:
                """Bind decision and approval to the same live application/editor facts."""

                fresh = (desktop.snapshot() if prepared_field is not None or created_note is not None
                         else desktop.recheck(action, before))
                if prepared_field is not None:
                    current = next((item for item in fresh.text_fields if item.id == prepared_field.id), None)
                    if not current or not desktop.text.same_target(prepared_field, current, typing=False):
                        raise DesktopError("The workflow's prepared editor changed while deciding or approving; no effect was sent.")
                if created_note is not None and not same_created_note(desktop, created_note, fresh):
                    raise DesktopError("The newly created note changed while deciding or approving; no effect was sent.")
                desktop.validate_action(action, before, fresh)
                target_id = decision.semantic["target_id"]
                fresh_menu = desktop.semantic_menu(goal, fresh)
                if (fresh_menu.targets.get(target_id) != decision.semantic["target"]
                        or using_draft and fresh_menu.intent != menu.intent):
                    raise DesktopError("The selected target is no longer a current action.")
                return fresh

            try:
                fresh = validate_target()
            except (DesktopError, TextInputError) as error:
                if using_draft:
                    report['draft']['status'] = 'stale_fallback'
                    report['steps'].pop()
                    report.pop('decision')
                    pending_payload_id = None
                    draft = None
                    index -= 1
                    timing("recovery")
                    continue
                if not isinstance(error, DesktopError) or action.kind not in {"CREATE_NOTE", "PREPARE_SEARCH", "PRESS_CONTROL"} or recoveries >= 2:
                    raise
                fresh = desktop.snapshot()
                original = next((item for item in before.workflow_targets if item.id == action.parameters.get("element_id")), None)
                replacement = next((item for item in fresh.workflow_targets if original and item.kind == original.kind
                                    and item.label == original.label and item.pid == original.pid
                                    and desktop.text.equal(item.window, original.window)
                                    and not desktop.text.equal(item.element, original.element)
                                    and item.selected == original.selected and item.expanded == original.expanded), None)
                if before.active != fresh.active or replacement is None:
                    raise
                recoveries += 1
                step.update(outcome="reobserve", reason="The control changed before dispatch; asking Jev against fresh targets.")
                timing("recovery")
                continue
            timing("fresh_target")
            if cancellation_requested():
                return report
            policy = disposition(action, decision.confidence, auto_approve_basic=auto_approve_basic)
            report["safety"] = policy
            if policy == "deny":
                report["outcome"] = "blocked"
                return report
            if dry_run:
                report["outcome"] = "dry_run"
                return report
            if policy == "confirm":
                approved = approve(action)
                if cancellation_requested():
                    return report
                if not approved:
                    report["outcome"] = "rejected"
                    return report
                fresh = validate_target()
                timing("approval")

            if cancellation_requested():
                return report

            # Dispatch failure can still mean a partial effect. Never replay it.
            report["effect_sent"] = step["effect_sent"] = True
            report["verified"] = False
            settled = (Settled(desktop.text, desktop.text.read(desktop.text.application(fresh.active.pid), 'AXFocusedWindow'))
                       if action.kind == 'PRESS_CONTROL' else None)
            desktop.execute(action)
            if speech_ended_at is not None and "speech_end_to_effect_ms" not in report:
                report["speech_end_to_effect_ms"] = round((monotonic() - speech_ended_at) * 1_000)
            timing("execution")
            observations, diagnostics = [], {}
            verified = verify_action(desktop, action, fresh, observations=observations, diagnostics=diagnostics,
                                     cancel_event=cancel_event, settled=settled)
            step["verification"] = diagnostics
            report["verified"] = step["verified"] = verified
            timing("verification")
            if cancellation_requested():
                return report
            if not verified:
                report["outcome"] = "unverified"
                report["reason"] = "The exact intended effect was not observed; it was not retried."
                if action.kind in {"OPEN_APP", "FOCUS_APP"} and (action.parameters.get("continue_typing") or action.parameters.get("continue_workflow")):
                    report["reason"] = "App preparation did not reach a usable focused Accessibility window; no further Jev decision or typing was sent."
                elif diagnostics.get("reason"):
                    report["reason"] = f"{action.kind} could not be verified ({diagnostics['reason']}); it was not retried."
                return report
            if action.kind == "CREATE_NOTE":
                created_note = observations[-1]
            if (desktop.request.agent_bundle or desktop.request.field) and action.kind == 'FOCUS_FIELD':
                prepared_field = next(item for item in observations[-1].text_fields if item.id == action.parameters['element_id'])
            if action.kind == "PRESS_CONTROL":
                pressed_controls.add(action.parameters["element_id"])
                if menu.intent.get('mode') == 'target' or required == {'PRESS_CONTROL'} and re.fullmatch(
                        r'\s*(?:click|tap|press|choose)(?:\s+on)?\s+(?!.*\b(?:and|then)\b).+', goal, re.I):
                    report.update(outcome='completed', completion_scope='single_control')
                    return report
                if diagnostics["reason"] == "new_window_observed" and required == {"PRESS_CONTROL"} and not re.search(
                        r"\b(?:click|tap|press|choose)\b", goal, re.I):
                    report.update(outcome="completed", completion_scope="new_document")
                    return report
                if diagnostics["reason"] in {"editor_changed", "new_window_observed"} and len(observations[-1].text_fields) == 1:
                    prepared_field = observations[-1].text_fields[0]
            verified_operations.add(action.kind)
            if action.kind == 'TYPE_TEXT' and commands:
                inserted_field = next(item for item in observations[-1].text_fields if item.id == action.parameters['element_id'])
            if ordered and action.kind in {'TYPE_TEXT', 'KEYBOARD_ACTION', 'SCROLL'}:
                command_index += 1
                if menu.intent.get('mode') == 'layout':
                    desktop.request.layout_index = command_index
            if workflow:
                if required <= verified_operations and command_index == len(ordered) and required != {"PRESS_CONTROL"}:
                    report["outcome"] = "completed"
                    report["completion_scope"] = "verified_workflow"
                    report["verified_operations"] = sorted(verified_operations)
                    return report
                if action.kind == "TYPE_TEXT" and not commands:
                    report["outcome"] = "incomplete"
                    report["reason"] = "Typing verified but another requested workflow effect remains; insertion was not repeated."
                    return report
                continue
            if action.kind in {"FOCUS_FIELD", "PRESS_CONTROL"} or action.parameters.get("continue_typing") or action.parameters.get("continue_workflow") or action.kind == "PREPARE_SEARCH":
                continue
            report["outcome"] = "completed"
            if action.kind == "TYPE_TEXT":
                report["completion_scope"] = "single_insertion"
            return report
        report["outcome"] = "incomplete"
        report["reason"] = f"The {limit}-step preparation/workflow limit was reached; completed effects remain."
    except (DesktopError, JevCallError, ConfigurationError, SemanticError, TextInputError) as error:
        if isinstance(error, JevCallError) and error.rejected_decision is not None:
            report["rejected_decision"] = error.rejected_decision
        if isinstance(error, TextInputError) and report["steps"]:
            report["steps"][-1]["effect_sent"] = error.effect_sent
            report["effect_sent"] = any(item["effect_sent"] for item in report["steps"])
        report["reason"] = str(error)
        report["handoff"] = getattr(error, 'handoff', False)
    except KeyboardInterrupt:
        if cancel_event is not None and not cancel_event.is_set():
            cancel_event.set()  # Ctrl-C also ends a voice session instead of only this goal
        report["outcome"] = "cancelled"
        report["reason"] = "Interrupted; any already sent effect cannot be undone."
    except Exception as error:
        report["reason"] = f"Native or provider integration failed ({type(error).__name__})."
    finally:
        desktop.request.local_prompt = None
        if consume_numbers:
            clear_numbers(desktop)
        report["timings_ms"]["total"] = round((perf_counter() - started) * 1_000)
    return report

"""Expose text-goal and live-speech entry points to Jev's bounded desktop path."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import json
import os
import queue
import select
import sys
import tempfile
import termios
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TextIO
from time import monotonic, sleep

import ApplicationServices as AX
from AppKit import NSApplicationActivateIgnoringOtherApps
from Foundation import NSDate, NSRunLoop
from .models import ActionCandidate
from .config import ConfigurationError, api_key_locations, user_data_directory

from .desktop import MacDesktop
from .runtime import goal_report, prepare_draft, run_goal, spoken_goal
from .safety import requires_confirmation
from .stop import PHRASES, CommandStop, Takeover, stopped
from .voice_status import VoiceStatus


SETUP_GOALS = (["setup"], ["/setup"])


def _parser() -> argparse.ArgumentParser:
    """Keep semantic inspection and app execution on the same command path."""

    parser = argparse.ArgumentParser(description="Ask Jev for a grounded operation, target, and exact payload.")
    parser.add_argument("goal", nargs="*", help="Text goal, such as 'switch to Finder', or just 'setup' to get this Mac ready.")
    parser.add_argument("--check", action="store_true", help="With setup, show what's ready without changing anything.")
    parser.add_argument("--model", default="jev-latest")
    parser.add_argument("--dry-run", action="store_true", help="Choose without executing.")
    parser.add_argument("--yes", action="store_true", help="Skip routine confidence prompts; keep risky interactions and unfamiliar controls interactive.")
    parser.add_argument('--auto-approve-basic', action='store_true', help='Skip confidence prompts for app opening/focus and supported web/Finder search; retain all native guards and other approvals.')
    parser.add_argument("--request-accessibility", action="store_true", help="Ask macOS for Accessibility access for this CLI host.")
    parser.add_argument("--listen", action="store_true", help="Hold Right Option to speak a command; release to send it to Jev.")
    parser.add_argument("--always-on", action="store_true", help="With --listen, keep the microphone open and end each utterance on silence.")
    parser.add_argument("--transcribe-only", action="store_true", help="Listen and print transcripts without calling Jev or controlling the desktop.")
    parser.add_argument("--stream-prefixes", action="store_true", help="With --listen --always-on, queue stable app-opening clauses before EOU; completed effects cannot be taken back.")
    parser.add_argument("--draft", action=argparse.BooleanOptionalAction, default=False,
                        help="With --listen, try a draft Jev decision during a pause.")
    parser.add_argument("--push-to-talk", action="store_true", help="Hold Right Option to speak (the --listen default; also works with --transcribe-only).")
    parser.add_argument('--status', action=argparse.BooleanOptionalAction, default=True,
                        help='Show a floating voice transcript/status panel (use --no-status for Terminal only).')
    parser.add_argument("--silence-ms", type=int, default=650, help="Quiet audio needed to commit an utterance (default: 650 ms).")
    parser.add_argument("--speech-threshold", type=float, default=0.012, help="RMS threshold for detecting speech (default: 0.012).")
    parser.add_argument("--report", type=Path, default=user_data_directory() / "Reports" / "python-cli-last.json",
                        help="Save the session report to this path (default: %(default)s).")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse and validate flags; --listen is push-to-talk unless --always-on."""

    parser = _parser()
    args = parser.parse_args(argv)
    if args.check and args.goal not in SETUP_GOALS:
        parser.error("--check only works as `jvpilot setup --check`")
    if args.always_on and (args.push_to_talk or not args.listen):
        parser.error("--always-on requires --listen and cannot be combined with --push-to-talk")
    if args.stream_prefixes and not (args.listen and args.always_on) or args.stream_prefixes and args.transcribe_only:
        parser.error("--stream-prefixes requires --listen --always-on without --transcribe-only")
    if args.push_to_talk and not (args.listen or args.transcribe_only):
        parser.error("--push-to-talk requires --listen or --transcribe-only")
    # The microphone only hears speech while the key is held, unless the user opts into always-on.
    args.push_to_talk = args.push_to_talk or args.listen and not args.always_on
    return args


def _save_report(path: Path, report: dict[str, object]) -> None:
    """Write one compact artifact atomically, including failure outcomes."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(report, file, indent=2, sort_keys=True)
            file.write("\n")
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    os.replace(temporary, path)


def _confirm_action(desktop, prompt, *, cancel_event=None, status=None):
    """Take the first answer from the status panel or Terminal, then restore the exact approved process."""

    original = desktop.frontmost()
    if not original:
        return False
    pid = int(original.processIdentifier())
    terminal = sys.stdin.isatty()
    if terminal:
        termios.tcflush(sys.stdin, termios.TCIFLUSH)  # a "y" typed before the prompt must not approve
    if cancel_event is None and status is None:
        approved = input(prompt).strip().casefold() == 'y'
    else:
        print(prompt, end='', flush=True)
        approved = None
        while approved is None:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if status is not None:
                status.pump()
                approved = status.approval()
            else:
                NSRunLoop.currentRunLoop().runUntilDate_(NSDate.date())
            if approved is None and terminal and select.select([sys.stdin], [], [], 0.05)[0]:
                approved = sys.stdin.readline().strip().casefold() == 'y'
            elif approved is None and not terminal:
                sleep(0.05)
    if (cancel_event is not None and cancel_event.is_set()) or not approved:
        return False
    current = desktop.frontmost()
    if current and int(current.processIdentifier()) == pid:
        return True
    if not original.activateWithOptions_(NSApplicationActivateIgnoringOtherApps):
        return False
    deadline = monotonic() + 2
    while monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        current = desktop.frontmost()
        if current and int(current.processIdentifier()) == pid:
            return True
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
    return False


def _run_voice(args, **kwargs):
    """Own the panel for the whole session, including setup errors and interruptions."""

    status = VoiceStatus(enabled=args.status and kwargs.get('audio_source_factory') is None)
    try:
        return _voice_session(args, status=status, **kwargs)
    finally:
        status.close()


def _voice_session(
    args: argparse.Namespace,
    *,
    desktop: object | None,
    client: object | None,
    output: TextIO,
    speech_model: object | None,
    audio_source_factory: object | None,
    key_source_factory=None,
    approve_action=None,
    status,
) -> int:
    """Run local ASR continuously and hand committed transcripts to one FIFO worker."""

    from .speech_model import load_speech_model
    from .speech_runtime import StreamingCommands, run_live_asr

    try:
        model = speech_model if speech_model is not None else load_speech_model()
    except Exception as caught:
        result = {"schema_version": 1, "mode": "voice", "runs": [], "transcripts": [], "error": str(caught)}
        _save_report(args.report, result)
        print(f"Voice setup error: {caught}", file=output)
        return 1
    target_desktop = desktop if desktop is not None else (None if args.transcribe_only else MacDesktop())
    stopping = Event()
    capture_done = Event()
    approval_wait = Event()
    running = None  # the stop signal of the command in progress
    held_at = 0
    if target_desktop is not None and getattr(status, 'panel', None) is not None:
        target_desktop.show_badges = getattr(status, 'show_badges', None)
        target_desktop.show_step = getattr(status, 'show_step', None)

    def on_hold(timestamp):
        nonlocal held_at
        held_at = timestamp

    committed = queue.Queue(maxsize=5)
    transcripts: list[str] = []
    runs: list[dict[str, object]] = []
    pending: list[str] = []
    rejected: list[str] = []
    capture_error: list[str] = []
    worker_error: list[str] = []
    utterance_count = [0]
    prefixes = []
    draft_pool = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="jev-draft")
                  if args.draft and not (args.transcribe_only or args.stream_prefixes) else None)
    draft_lock = Lock()
    draft_slot = None
    draft = None
    draft_future = None
    draft_turn = None
    attempt_turn = None
    attempts = draft_calls = draft_hits = 0
    turn = 0
    ended_at = None
    if args.push_to_talk and key_source_factory is None:
        from .push_to_talk import RightOptionTap
        key_source_factory = RightOptionTap

    def stop_phrase(text):
        """Keep local stop commands out of both provider paths."""

        return text.strip().casefold().strip('.!?') in {'stop listening', 'stop pilot', 'quit pilot'}

    def on_pause(text):
        """Publish one latest partial for the main thread without reading the desktop."""

        nonlocal draft_slot
        if not stop_phrase(text) and not approval_wait.is_set():
            with draft_lock:
                draft_slot = (turn, text)

    def on_boundary(timestamp):
        """End the draft's utterance even when it has no final transcript."""

        nonlocal draft_slot, turn, ended_at
        with draft_lock:
            draft_slot = None
            turn += 1
            ended_at = timestamp

    def start_draft():
        """Observe only while idle, with at most one outstanding provider request."""

        nonlocal draft_slot, draft, draft_future, draft_turn, attempt_turn, attempts, draft_calls
        if draft_pool is None or capture_done.is_set() or not committed.empty() or (draft_future and not draft_future.done()):
            return
        with draft_lock:
            item, draft_slot = draft_slot, None
        if item is None:
            return
        item_turn, text = item
        if item_turn != attempt_turn:
            attempt_turn, attempts = item_turn, 0
        if attempts >= 2:
            return
        attempts += 1
        try:
            goal = spoken_goal(text, target_desktop)
            candidate = (prepare_draft(goal, target_desktop, draft_pool.submit, model=args.model, client=client)
                         if goal is not None else None)
        except Exception:
            # The final path reports any error that persists after a fresh observation.
            return
        if candidate is not None:
            draft, draft_future, draft_turn = candidate, candidate.future, item_turn
            draft_calls += 1

    def commit(text, prefix=False, intended_bundle=None):
        """Queue text and app context; partial clauses share the same five-goal bound."""

        try:
            committed.put_nowait((text, prefix, intended_bundle, None if prefix else turn - 1,
                                  None if prefix else ended_at))
            if prefix:
                prefixes.append(text)
                print(f"\nQueued early: {text}", file=output, flush=True)
        except queue.Full:
            reject(text, 'Busy, say it again', 'Five commands are already waiting; this one was not queued. Still listening.')

    def reject(text, panel, message):
        """Refuse one utterance without ending the session."""

        rejected.append(text)
        if not approval_wait.is_set():  # never cover the Approve/Deny buttons
            status.update('failed', panel)
        print(f"\n{message}", file=output, flush=True)

    stream = StreamingCommands(target_desktop.application_aliases(), commit) if args.stream_prefixes else None

    def on_partial(text: str) -> None:
        """Show hypotheses and optionally queue a stable app clause."""

        status.update('listening', text)
        if not approval_wait.is_set():
            print(f"\rPartial: {text}", end="", file=output, flush=True)
        if stream is not None and not approval_wait.is_set():
            stream.partial(text)

    def on_final(text: str) -> None:
        """Queue final text or its unconsumed suffix, rejecting overload explicitly."""

        transcripts.append(text)
        status.update('completed' if args.transcribe_only else 'processing', text)
        print(f"\nTranscript: {text}", file=output, flush=True)
        if not args.transcribe_only and stop_phrase(text):
            stopping.set()
            return
        if args.transcribe_only:
            return
        if running is not None and text.strip().casefold().rstrip('.!?') in PHRASES:
            running.stop('you said stop')
            return
        if approval_wait.is_set():
            if args.push_to_talk and status.spoken_answer(text, held_at):
                return
            # Speech during an approval is likely about it; running it later would surprise.
            reject(text, 'Answer the approval first', 'Ignored while an approval is waiting; say it again afterward.')
            return
        if stream is not None:
            stream.final(text)
        else:
            commit(text)

    def capture() -> None:
        """Keep model decoding/capture off the AppKit execution thread."""

        try:
            utterance_count[0] = run_live_asr(
                model,
                on_final,
                on_partial=on_partial,
                on_pause=on_pause if draft_pool is not None else None,
                on_boundary=on_boundary,
                on_hold=on_hold,
                on_state=status.update,
                stop_event=stopping,
                eou_silence_ms=args.silence_ms,
                speech_threshold=args.speech_threshold,
                key_source_factory=key_source_factory,
                **({"audio_source_factory": audio_source_factory} if audio_source_factory else {}),
            )
        except Exception as caught:
            capture_error.append(str(caught) or f"ASR runtime failed ({type(caught).__name__}).")
            stopping.set()
        finally:
            capture_done.set()

    def approve(action: ActionCandidate) -> bool:
        """Skip routine confidence prompts with --yes; retain mandatory approvals."""

        if args.yes and not requires_confirmation(action) and approve_action is None:
            return True
        approval_wait.set()
        try:
            if approve_action is not None:
                return approve_action(action)
            panel = getattr(status, 'panel', None) is not None
            if not sys.stdin.isatty() and not panel:
                print(f"\nDenied: {action.description} needs approval, but there is no Terminal or status panel to ask.",
                      file=output, flush=True)
                return False
            hint = 'Hold Right Option and say yes or no. ' if args.push_to_talk else ''
            if target_desktop.show_step is not None:
                target_desktop.announce(action.description, target_desktop.step_node(action))
            status.update('approval', hint + action.description)
            status.pump()
            print(f"Confirm spoken action: {action.description} [y/N] ", end="", file=output, flush=True)
            return _confirm_action(target_desktop, '', cancel_event=running or stopping, status=status if panel or args.push_to_talk else None)
        finally:
            approval_wait.clear()
            status.update('working', action.description)

    def execute(item) -> None:
        """Run one queued transcript synchronously on the main/AppKit thread."""

        nonlocal draft, draft_slot, draft_hits, running
        goal, prefix, intended_bundle, goal_turn, speech_ended_at = item
        current_draft, draft = draft, None
        if current_draft is not None and draft_turn != goal_turn:
            # Only a client supplied by the caller needs the old draft's request to finish first.
            while client is not None and not current_draft.future.done() and not stopping.is_set():
                wait((current_draft.future,), timeout=0.05)
            current_draft = None
        if stopping.is_set():
            pending.append(goal)
            return
        stop = running = CommandStop(stopping)
        status.on_stop = lambda: stop.stop('you pressed Stop')
        status.update('working', goal)
        status.pump()

        def idle():
            status.thinking(True)
            status.pump()

        try:
            command = goal if prefix else spoken_goal(goal, target_desktop)
            if command is None:
                result = goal_report(goal)
                result["reason"] = "No recognizable command. Say the complete command and try again."
            else:
                with Takeover(stop, approval_wait.is_set):
                    result = run_goal(
                        command,
                        target_desktop,
                        model=args.model,
                        dry_run=args.dry_run,
                        approve=approve,
                        client=client,
                        cancel_event=stop,
                        allowed_operations={"OPEN_APP", "FOCUS_APP", "STOP"} if prefix else None,
                        intended_bundle=intended_bundle if not prefix else None,
                        stream_app=intended_bundle if prefix else None,
                        auto_approve_basic=args.auto_approve_basic,
                        draft=current_draft,
                        speech_ended_at=speech_ended_at,
                        idle=idle,
                        idle_end=lambda: status.thinking(False),
                    )
                if stop.own.is_set() and result['outcome'] not in {'completed', 'dry_run'}:
                    stopped(result, stop.why)
        except Exception as caught:
            # One broken goal must not end the session; report it like any failed run.
            result = {"goal": goal, "outcome": "failed", "verified": False, "steps": [], "timings_ms": {},
                      "reason": f"Unexpected error ({type(caught).__name__}): {caught}"}
        running = status.on_stop = None
        if draft_pool is not None:
            result.setdefault("draft", {"status": "none", "wait_ms": 0})
            draft_hits += result["draft"]["status"] == "hit"
        entry = {"transcript": goal, "source": "stable_prefix" if prefix else "final", **result}
        runs.append(entry)
        status.update('completed' if result['outcome'] in {'completed', 'dry_run'} else 'failed',
                      result.get('reason', goal) if result['outcome'] in {'completed', 'dry_run'} else str(result.get('reason', result['outcome'])))
        status.pump()
        print(json.dumps(entry, indent=2, sort_keys=True), file=output, flush=True)
        if result["outcome"] not in {"completed", "dry_run"}:
            worker_error.append(str(result.get("reason", result["outcome"])))
            with draft_lock:
                draft_slot = None
            # Queued follow-ups may depend on this effect; only newly spoken goals resume.
            while not committed.empty():
                pending.append(committed.get_nowait()[0])
                committed.task_done()
            if prefix:
                stopping.set()
            elif not stopping.is_set():
                print('Command stopped. Still listening for a new command.', file=output, flush=True)
        else:
            print('Ready for the next command.', file=output, flush=True)
        _save_report(args.report, voice_report())

    def voice_report():
        """Persist the session after each goal so continuous testing leaves evidence."""

        result = {
            'schema_version': 1, 'mode': 'transcribe_only' if args.transcribe_only else 'voice',
            'model': getattr(model, 'model_id', 'mlx-community/nemotron-3.5-asr-streaming-0.6b-8bit'),
            'transcripts': list(transcripts), 'committed_prefixes': list(prefixes),
            'rejected_transcripts': list(rejected), 'runs': list(runs),
            'pending_not_run': list(pending), 'utterances': max(utterance_count[0], len(transcripts)),
        }
        if worker_error:
            result['worker_error'] = worker_error[-1]
        if draft_pool is not None:
            result['drafts'] = {'calls': draft_calls, 'wasted': draft_calls - draft_hits}
        return result

    error = None
    status.update('ready', 'Hold Right Option to speak' if args.push_to_talk else 'Say a command')
    status.pump()
    if args.transcribe_only:
        capture_thread = Thread(target=capture, name='nemotron-transcribe', daemon=True)
        capture_thread.start()
        try:
            while not capture_done.wait(0.05):
                status.pump()
        except KeyboardInterrupt:
            stopping.set()
            print("\nListening stopped; unfinished speech was discarded.", file=output)
        finally:
            stopping.set()
            capture_thread.join()
        if capture_error:
            error = capture_error[-1]
            print(f"\nVoice error: {error}", file=output)
    else:
        capture_thread = Thread(target=capture, name="nemotron-streaming-asr", daemon=True)
        capture_thread.start()
        try:
            while not stopping.is_set() and (not capture_done.is_set() or not committed.empty()):
                status.pump()
                try:
                    goal = committed.get(timeout=0.05)
                except queue.Empty:
                    if not stopping.is_set():
                        start_draft()
                    continue
                try:
                    execute(goal)
                    if stopping.is_set():
                        break
                finally:
                    committed.task_done()
        except KeyboardInterrupt:
            stopping.set()
            print("\nListening stopped; unfinished speech was discarded.", file=output)
        finally:
            if draft_pool is not None:
                draft_pool.shutdown(wait=False, cancel_futures=True)
            if stopping.is_set() or capture_done.is_set():
                capture_thread.join()
        if capture_error:
            error = capture_error[-1]
            print(f"\nVoice error: {error}", file=output)
        while not committed.empty():
            pending.append(committed.get_nowait()[0])
            committed.task_done()

    result = voice_report()
    if error:
        result["error"] = error
    _save_report(args.report, result)
    print(json.dumps({key: result[key] for key in ("mode", "utterances", "pending_not_run", "error", "worker_error") if key in result}, indent=2), file=output)
    if error or worker_error or pending or rejected:
        return 1
    return 0


def main(
    argv: list[str] | None = None,
    *,
    desktop: object | None = None,
    client: object | None = None,
    output: TextIO = sys.stdout,
    speech_model: object | None = None,
    audio_source_factory: object | None = None,
) -> int:
    """Run one text goal or an explicit live voice session; typed mode stays unchanged."""

    args = parse_args(argv)
    if args.request_accessibility:
        trusted = bool(AX.AXIsProcessTrustedWithOptions({AX.kAXTrustedCheckOptionPrompt: True}))
        print(json.dumps({"python_executable": sys.executable, "accessibility_trusted": trusted}, indent=2), file=output)
        return 0 if trusted else 1
    if client is None and not args.goal and not args.transcribe_only:
        # Ask for the key before the speech model loads, not after the first command fails.
        try:
            missing = not api_key_locations()
        except ConfigurationError as error:
            print(error, file=output)
            return 1
        if missing:
            from .setup import offer_setup
            status = offer_setup(output)
            if status or not args.listen:
                return status
    if args.listen or args.transcribe_only:
        if args.goal:
            _parser().error("do not combine a positional text goal with microphone mode")
        return _run_voice(
            args, desktop=desktop, client=client, output=output,
            speech_model=speech_model, audio_source_factory=audio_source_factory,
        )
    if args.goal in SETUP_GOALS:
        from .setup import run_setup
        return run_setup(output, check=args.check or args.dry_run)
    if not args.goal:
        _parser().error("a text goal is required unless --request-accessibility is used")
    goal = " ".join(args.goal)
    target_desktop = desktop if desktop is not None else MacDesktop()

    def approve(action: ActionCandidate) -> bool:
        """Apply the same routine/risky approval boundary as listening mode."""

        if args.yes and not requires_confirmation(action):
            return True
        if not sys.stdin.isatty():
            return False
        if action.kind == "TYPE_TEXT":
            # Show the exact locally resolved payload before low-confidence approval.
            print(f"Text: {action.parameters['text']!r}")
        return _confirm_action(target_desktop, f"Approve {action.description} [y/N] ")

    try:
        report = run_goal(
            goal,
            target_desktop,
            model=args.model,
            dry_run=args.dry_run,
            approve=approve,
            client=client,
            auto_approve_basic=args.auto_approve_basic,
        )
    except KeyboardInterrupt:
        report = {"schema_version": 3, "goal": goal, "outcome": "cancelled", "reason": "Interrupted; an already sent effect cannot be undone."}
    _save_report(args.report, report)
    print(json.dumps(report, indent=2, sort_keys=True), file=output)
    return 0 if report["outcome"] in {"completed", "dry_run"} else 1

"""v0.4 hardening contract: one test per plan item (S0, R1–R10, P1–P2, S1–S7), plus invariants that must not move.

Written before the fixes (user request, 2026-12-01). Test names carry the plan ID so a failure names its item.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import Future
from importlib.metadata import version
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app import cli, decision, runtime
from app.cli import _parser, _run_voice, _save_report
from app.config import ConfigurationError
from app.interactions import InteractionTarget
from app.models import ActionCandidate
from app.runtime import DraftDecision, run_goal
from app.safety import blocked_goal, disposition
from app.voice_status import VoiceStatus
from test_cli_e2e import FakeDesktop, FakeJev, FINDER, SAFARI, TERMINAL
from test_speech_e2e import FakeSpeechModel, FakeStreamingSession
from test_interactions_e2e import InteractionJev, input_setup
from test_typing_e2e import Jev, Node
from test_typing_e2e import setup as typing_setup
from test_workflow_e2e import setup as workflow_setup

PINNED_MODEL_REVISION = "7279359e4481b5e9e185a318bd618e429c6d86cd"


def voice_args(*extra, report):
    """Continuous listening without the push-to-talk default, independent of how S1 parses flags."""

    return _parser().parse_args(["--listen", "--yes", "--no-status", "--silence-ms", "200", "--report", str(report), *extra])


class ScriptedMicrophone:
    """Push utterances (one loud block + silence each) from its own thread, like a real audio callback."""

    def __init__(self, sample_rate, callback, script):
        self.callback, self.script, self.done = callback, script, False

    def start(self):
        def run():
            for step in self.script:
                if callable(step):
                    step()
                else:
                    self.callback(np.full((100, 1), step, dtype=np.float32))
            self.done = True
        Thread(target=run, daemon=True).start()

    def stop(self):
        pass


def utterance():
    return [0.5, 0.0, 0.0]


class NumberedSession(FakeStreamingSession):
    """Each ASR session emits a distinct transcript, so tests can tell utterances apart."""

    def __init__(self, text):
        super().__init__()
        self.text = text

    def step(self, *, max_decode_tokens=4):
        if not self.emitted and self.fed and np.max(np.abs(self.fed[0])) > 0.1:
            self.emitted = True
            return [self.text]
        if self.closed:
            self.done = True
        return []


class NumberedModel(FakeSpeechModel):
    def create_streaming_session(self, **kwargs):
        session = NumberedSession(f"open app {len(self.sessions)}")
        self.sessions.append(session)
        return session


def web_page(ax, controls):
    """Attach a Safari web area with (role, label, url) controls to the workflow fake."""

    page = Node(AXRole="AXWebArea", AXParent=ax.window)
    nodes = []
    for role, label, url in controls:
        node = Node(AXRole=role, AXTitle=label, AXEnabled=True, AXParent=page)
        if url:
            node.attrs["AXURL"] = url
        else:
            node.attrs["AXExpanded"] = False
        nodes.append(node)
    page.attrs["AXChildren"] = nodes
    ax.window.attrs["AXChildren"].append(page)
    ax.window.attrs["AXURL"] = "https://example.com/"
    ax.AXUIElementCopyActionNames = lambda node, _: (0, ["AXPress"] if node in nodes else [])
    return nodes


class PressFirstControl(Jev):
    """Choose the first offered control, or STOP when none is offered."""

    def system_one(self, state, questions, **kwargs):
        question = questions.get("target_PRESS_CONTROL")
        target = next((key for key in question.criteria if key != "none"), None) if question else None
        self.plan = [("PRESS_CONTROL", target, "none")] if target else [("STOP", "none", "none")]
        return super().system_one(state, questions, **kwargs)


def interaction(command, bundle, confidence):
    facts = InteractionTarget(id="interaction_0", command=command, pid=1, bundle=bundle,
                              element=None, window=None, focused=None).provider_target()
    kind = "SCROLL" if command.startswith("scroll_") else "KEYBOARD_ACTION"
    action = ActionCandidate("interaction_0", kind, {"bundle_identifier": bundle, "command": command,
                                                     "requires_confirmation": facts["requires_confirmation"]}, command)
    return disposition(action, confidence)


def press(label, *, bundle="com.apple.Safari", url=None, web=True, requested=True, confidence=0.99):
    action = ActionCandidate("control_0", "PRESS_CONTROL", {"bundle_identifier": bundle, "element_id": "control_0",
                                                           "label": label, "requested_click": requested,
                                                           "url": url, "in_web": web}, f"Press {label}")
    return disposition(action, confidence)


def open_item(url, confidence=0.99):
    action = ActionCandidate("item_0", "OPEN_ITEM", {"bundle_identifier": "com.apple.finder", "element_id": "item_0",
                                                    "url": url, "open_control_id": "open"}, "Open")
    return disposition(action, confidence)


class LiveClients:
    """Stand in for TypeSafeClient: record every build and reject chosen keys with one HTTP status."""

    def __init__(self, jev=None):
        self.built, self.reject, self.jev = [], {}, jev or FakeJev()

    def __call__(self, **options):
        from typesafe_sdk import TypeSafeError

        if " " in options["api_key"]:
            raise TypeSafeError("API key must contain only printable ASCII characters without whitespace.")
        self.built.append(LiveClient(self, options))
        return self.built[-1]


class LiveClient:
    def __init__(self, owner, options):
        self.owner, self.key, self.options, self.closed = owner, options["api_key"], options, False

    def system_one(self, state, questions, *, model=None):
        from typesafe_sdk._core.errors import TypeSafeAPIConnectionError, api_error

        status = self.owner.reject.get(self.key)
        if status == "offline":
            raise TypeSafeAPIConnectionError("Connection error")
        if status:
            raise api_error(status, None, {})
        return self.owner.jev.system_one(state, questions, model=model)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def pending_draft(goal, desktop):
    """A draft whose provider request has not answered yet."""

    before = desktop.snapshot()
    return DraftDecision(goal, before, desktop.semantic_menu(goal, before), Future(), monotonic())


class HardeningContract(unittest.TestCase):

    def setUp(self):
        # The live client and key last for a process; no test may see another's.
        for name in ("app.decision._live", "app.runtime._session_key"):
            patcher = patch(name, None)
            patcher.start()
            self.addCleanup(patcher.stop)
        # A rejected key is located by reading key files; never this Mac's real ones.
        patcher = patch("app.decision.api_key_locations", return_value=["test key file"])
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- Section 0: SDK ----
    def test_S0_sdk_is_0_7_6_and_rejects_bad_keys_without_echoing_them(self):
        from typesafe_sdk import TypeSafeClient, TypeSafeError
        self.assertEqual(version("typesafe-sdk"), "0.7.6")
        with self.assertRaises(TypeSafeError) as caught:
            TypeSafeClient(api_key="sk-secret value")
        self.assertNotIn("sk-secret", str(caught.exception))

    # ---- Section 1: reliability ----
    def test_R1_jev_call_runs_off_the_main_thread_and_stays_cancellable(self):
        release = Event()

        class SlowJev(FakeJev):
            def system_one(self, state, questions, *, model=None):
                release.wait(2)
                return super().system_one(state, questions, model=model)

        pumps = []
        result = run_goal("Switch to Terminal", FakeDesktop(), client=SlowJev(), idle=lambda: (pumps.append(1), len(pumps) > 4 and release.set()))
        self.assertEqual(result["outcome"], "completed", result)
        self.assertGreaterEqual(len(pumps), 5, "idle callback must be pumped while Jev is thinking")

        release.clear()
        stopping, desktop = Event(), FakeDesktop()
        started = monotonic()
        result = run_goal("Switch to Terminal", desktop, client=SlowJev(), cancel_event=stopping,
                          idle=lambda: monotonic() - started > 0.2 and stopping.set())
        elapsed = monotonic() - started
        release.set()
        self.assertEqual(result["outcome"], "cancelled", result)
        self.assertLess(elapsed, 0.6)
        self.assertEqual(desktop.effects, 0)

    def test_R2_typesafe_client_has_bounded_retries_and_timeout(self):
        built = []

        class Recorder:
            def __init__(self, **kwargs):
                built.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def system_one(self, *args, **kwargs):
                raise RuntimeError("offline stop")

        with patch("app.decision.TypeSafeClient", Recorder), patch("app.runtime.load_api_key", return_value="test-key"):
            run_goal("Switch to Terminal", FakeDesktop())
        self.assertEqual(len(built), 1)
        self.assertEqual(built[0]["retry"].max_retries, 1)
        self.assertEqual(built[0]["timeout"], 5)

    def test_R3_unexpected_error_in_one_goal_does_not_end_the_session(self):
        real = cli.run_goal
        calls = []

        def flaky(goal, *args, **kwargs):
            calls.append(goal)
            if len(calls) == 1:
                raise RuntimeError("synthetic integration failure")
            return real(goal, *args, **kwargs)

        desktop, client = FakeDesktop(), FakeJev()
        with tempfile.TemporaryDirectory() as directory, patch("app.cli.run_goal", side_effect=flaky):
            path = Path(directory) / "r3.json"
            mic = lambda rate, callback: ScriptedMicrophone(rate, callback, utterance() + [lambda: sleep(0.4)] + utterance())
            _run_voice(voice_args(report=path), desktop=desktop, client=client, output=io.StringIO(),
                       speech_model=FakeSpeechModel(), audio_source_factory=mic)
            report = json.loads(path.read_text())
        self.assertEqual(len(calls), 2, report)
        self.assertEqual([run["outcome"] for run in report["runs"]], ["failed", "completed"], report)
        self.assertIn("RuntimeError", report["runs"][0]["reason"])
        self.assertEqual(desktop.effects, 1)

    def test_R4_ctrl_c_inside_a_goal_stops_listening(self):
        class Interrupting(FakeDesktop):
            def snapshot(self):
                raise KeyboardInterrupt

        stopping = Event()
        result = run_goal("Switch to Terminal", Interrupting(), client=FakeJev(), cancel_event=stopping)
        self.assertEqual(result["outcome"], "cancelled")
        self.assertTrue(stopping.is_set())

    def test_R5_full_goal_queue_rejects_extras_and_keeps_listening(self):
        release, goals = Event(), []

        def blocked_run(goal, *args, **kwargs):
            goals.append(goal)
            if len(goals) == 1:
                release.wait(5)
            return {"outcome": "completed", "verified": True, "effect_sent": True, "steps": [], "timings_ms": {}}

        script = [step for _ in range(8) for step in utterance()] + [lambda: sleep(0.6), release.set, lambda: sleep(0.3)] + utterance()
        with tempfile.TemporaryDirectory() as directory, patch("app.cli.run_goal", side_effect=blocked_run):
            path = Path(directory) / "r5.json"
            _run_voice(voice_args(report=path), desktop=FakeDesktop(), client=FakeJev(), output=io.StringIO(),
                       speech_model=NumberedModel(), audio_source_factory=lambda r, c: ScriptedMicrophone(r, c, script))
            report = json.loads(path.read_text())
        self.assertNotIn("error", report, report)
        self.assertTrue(report["rejected_transcripts"], report)
        self.assertEqual(goals[-1], "open app 8", "speech after the backlog clears must still run")

    def test_R5_speech_during_an_approval_is_dropped_not_queued(self):
        approving, spoken = Event(), Event()

        def approve(action):
            approving.set()
            spoken.wait(3)
            sleep(0.4)
            return True

        script = utterance() + [lambda: approving.wait(3)] + utterance() + [spoken.set]
        desktop, client = FakeDesktop(), FakeJev(confidence=0.5)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "r5b.json"
            _run_voice(voice_args(report=path), desktop=desktop, client=client, output=io.StringIO(), approve_action=approve,
                       speech_model=FakeSpeechModel(), audio_source_factory=lambda r, c: ScriptedMicrophone(r, c, script))
            report = json.loads(path.read_text())
        self.assertEqual(len(report["transcripts"]), 2, report)
        self.assertEqual(len(report["runs"]), 1, report)
        self.assertEqual(client.calls, 1)

    def test_R6_ten_second_decoder_stall_does_not_abort_capture(self):
        class StallingSession(FakeStreamingSession):
            stalled = False

            def feed(self, samples):
                if not StallingSession.stalled:
                    StallingSession.stalled = True
                    sleep(1.0)
                super().feed(samples)

        class StallingModel(FakeSpeechModel):
            def create_streaming_session(self, **kwargs):
                session = StallingSession()
                self.sessions.append(session)
                return session

        script = [0.5] + [0.0] * 150  # 150 blocks queue up behind the stall; the old 64-block cap overflowed
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "r6.json"
            args = _parser().parse_args(["--transcribe-only", "--no-status", "--silence-ms", "200", "--report", str(path)])
            _run_voice(args, desktop=None, client=None, output=io.StringIO(), speech_model=StallingModel(),
                       audio_source_factory=lambda r, c: ScriptedMicrophone(r, c, script))
            report = json.loads(path.read_text())
        self.assertNotIn("error", report, report)
        self.assertEqual(report["transcripts"], ["Switch to Terminal"])

    def test_R7_typed_ahead_input_never_answers_an_approval(self):
        master, slave = os.openpty()
        stdin = os.fdopen(slave, "r")
        desktop = SimpleNamespace(frontmost=lambda: SimpleNamespace(processIdentifier=lambda: 7))
        try:
            os.write(master, b"y\n")
            sleep(0.05)
            Thread(target=lambda: (sleep(0.3), os.write(master, b"n\n")), daemon=True).start()
            with patch.object(sys, "stdin", stdin):
                approved = cli._confirm_action(desktop, "", cancel_event=Event())
        finally:
            stdin.close()
            os.close(master)
        self.assertFalse(approved, "a 'y' typed before the prompt must be discarded")

    def test_R8_rebuilt_editor_after_a_press_is_not_a_verified_effect(self):
        from app.verification import verify_action
        from test_workflow_e2e import panel_button

        desktop, ax = workflow_setup("com.example.Editor")
        panel_button(ax, "Apply")
        original = ax.AXUIElementPerformAction

        def rebuild(node, action):
            result = original(node, action)
            old = ax.editor
            ax.editor = Node(**old.attrs)  # same window, same text, not focused: an AX rebuild, not a new editor
            ax.editor.writable = set(old.writable)
            ax.window.attrs["AXChildren"][0] = ax.editor
            ax.application.attrs["AXFocusedUIElement"] = ax.window
            return result

        ax.AXUIElementPerformAction = rebuild
        with patch("app.runtime.verify_action", side_effect=lambda *a, **kw: verify_action(*a, timeout_seconds=0.1, **kw)):
            report = run_goal("click Apply", desktop, client=PressFirstControl(plan=[]))
        self.assertEqual(len(ax.effects), 1, report)
        self.assertNotEqual(report["outcome"], "completed", report)

    def test_R9_link_to_a_slow_page_still_verifies(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        [link] = web_page(ax, [("AXLink", "Downloads", "https://example.com/downloads")])

        def press_link(node, action):
            ax.effects.append(("press", node.attrs["AXTitle"]))
            Thread(target=lambda: (sleep(4), ax.window.attrs.__setitem__("AXURL", "https://example.com/downloads")), daemon=True).start()
            return 0

        ax.AXUIElementPerformAction = press_link
        report = run_goal("click Downloads", desktop, client=PressFirstControl(plan=[]))
        self.assertEqual(report["outcome"], "completed", report)
        self.assertEqual(report["steps"][0]["verification"]["reason"], "link_destination_observed")

    def test_R10_failed_report_write_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("app.cli.json.dump", side_effect=TypeError("not serializable")), self.assertRaises(TypeError):
                _save_report(Path(directory) / "report.json", {"x": 1})
            self.assertEqual(os.listdir(directory), [])

    # ---- Section 2: privacy ----
    def test_P1_click_goals_send_only_matching_control_labels(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        controls = [("AXLink", "Login", "https://example.com/login"), ("AXLink", "Login help", "https://example.com/help"),
                    ("AXLink", "Inbox: bank statement March", "https://mail.example.com/m/1")]
        controls += [("AXLink", f"Story number {index}", f"https://example.com/s/{index}") for index in range(37)]
        web_page(ax, controls)
        client = Jev(plan=[("STOP", "none", "none")])
        run_goal('click Login and type "hello"', desktop, client=client)
        self.assertTrue(client.calls, "Jev should have been asked")
        sent = json.dumps(client.calls)
        labels = [facts["label"] for call in client.calls for facts in call["semantic_options"]["targets"].values()
                  if facts.get("scope") == "control"]
        self.assertTrue(labels)
        self.assertLessEqual(len(set(labels)), 16)
        self.assertTrue(all("login" in label.casefold() for label in labels), labels)
        self.assertNotIn("bank statement", sent)
        self.assertNotIn("https://", sent, "link URLs must never leave the Mac")

    def test_P2_only_named_and_running_apps_are_sent(self):
        from test_workflow_e2e import panel_button

        catalog = tuple((f"Sample App {index}", f"com.example.app{index}", (f"sample app {index}",)) for index in range(300))
        desktop, ax = workflow_setup("com.example.Editor")
        panel_button(ax, "Apply")
        desktop.workspace.URLForApplicationWithBundleIdentifier_ = lambda bundle: object()
        desktop.applications = catalog
        client = PressFirstControl(plan=[])
        report = run_goal("click Apply", desktop, client=client)
        self.assertEqual(len(ax.effects), 1, report)  # today: 308 OPEN_APP options exceed the 255 ceiling and nothing runs
        sent = json.dumps(client.calls)
        self.assertNotIn("Sample App", sent, "an unnamed, not-running installed app must not be sent")

        desktop, ax, quartz, workspace = typing_setup()
        workspace.URLForApplicationWithBundleIdentifier_ = lambda bundle: object()
        desktop.applications = catalog
        client = Jev(plan=[("STOP", "none", "none")])
        run_goal("open Sample App 7", desktop, client=client)
        apps = {key for call in client.calls for key, facts in call["semantic_options"]["targets"].items()
                if facts.get("scope") == "application"}
        self.assertEqual(apps, {"com.example.app7"})

    # ---- Section 3: security and approvals ----
    def test_S1_listen_defaults_to_push_to_talk(self):
        self.assertTrue(cli.parse_args(["--listen"]).push_to_talk)
        self.assertFalse(cli.parse_args(["--listen", "--always-on"]).push_to_talk)
        self.assertFalse(cli.parse_args(["--transcribe-only"]).push_to_talk)
        self.assertTrue(cli.parse_args(["--transcribe-only", "--push-to-talk"]).push_to_talk)
        self.assertFalse(cli.parse_args(["--listen", "--always-on", "--stream-prefixes"]).push_to_talk)
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.parse_args(["--listen", "--stream-prefixes"])

    def test_S2_to_S5_approval_policy_table(self):
        rows = [
            # interactions: (command, bundle, confidence) → expected
            (lambda: interaction("enter", "com.google.Chrome", 0.99), "allow"),
            (lambda: interaction("enter", "com.google.Chrome", 0.5), "confirm"),
            (lambda: interaction("cut", "com.google.Chrome", 0.99), "allow"),
            (lambda: interaction("close_tab", "com.google.Chrome", 0.99), "allow"),
            (lambda: interaction("close_tab", "com.apple.Safari", 0.5), "allow"),  # user decision 2026-12-02: never asks
            # user decision 2026-12-02: close tab never asks in Safari, Chrome or Helium; other browsers keep the rule
            (lambda: interaction("close_tab", "com.google.Chrome", 0.5), "allow"),
            (lambda: interaction("close_tab", "net.imput.helium", 0.5), "allow"),
            (lambda: interaction("close_tab", "com.microsoft.edgemac", 0.5), "confirm"),
            (lambda: interaction("new_tab", "com.google.Chrome", 0.5), "confirm"),
            (lambda: interaction("close_tab", "com.apple.Safari", 0.99), "allow"),
            (lambda: interaction("new_tab", "com.apple.Safari", 0.5), "allow"),
            (lambda: interaction("paste", "com.apple.Terminal", 0.99), "deny"),
            # controls
            (lambda: press("Next", url="https://example.com/logout"), "confirm"),
            (lambda: press("Next", url="https://example.com/page/2"), "allow"),
            (lambda: press("Next", requested=False), "confirm"),
            (lambda: press("Next", url="https://example.com/page/2", confidence=0.3), "allow"),
            (lambda: press("Allow", bundle="com.example.Agent", web=False), "confirm"),
            (lambda: press("Accept all"), "confirm"),
            (lambda: press("Add to cart"), "confirm"),
            (lambda: press("Place order"), "confirm"),
            (lambda: press("Uninstall", bundle="com.example.App", web=False), "confirm"),
            (lambda: press("Subscribe"), "confirm"),
            (lambda: press("Sign in"), "confirm"),
            (lambda: press("Don't Save", bundle="com.apple.TextEdit", web=False), "confirm"),
            (lambda: press("Share"), "confirm"),
            (lambda: press("Reply"), "confirm"),
            (lambda: press("Send"), "confirm"),
            (lambda: press("Delete"), "deny"),
            (lambda: press("Cancel", bundle="com.apple.Terminal", web=False), "deny"),
            (lambda: press("Continue", url="https://example.com/account/delete?confirm=1"), "deny"),
            (lambda: press("Downloads", url="https://example.com/downloads?file=report.pdf"), "allow"),
            (lambda: press("Details", bundle="com.apple.TextEdit", web=False), "allow"),
            (lambda: press("Settings", bundle="com.apple.TextEdit", web=False, requested=False), "allow"),
            (lambda: press("Details", bundle="com.apple.TextEdit", web=False, requested=False), "confirm"),
            # files
            (lambda: open_item("file:///Users/me/Downloads/run.terminal"), "deny"),
            (lambda: open_item("file:///Users/me/Downloads/setup.mpkg"), "deny"),
            (lambda: open_item("file:///Users/me/Downloads/notes.txt"), "allow"),
        ]
        failures = []
        for index, (check, expected) in enumerate(rows):
            actual = check()
            if actual != expected:
                failures.append((index, expected, actual))
        self.assertEqual(failures, [], "row index, expected, actual")

    def test_S4_disguised_logout_link_asks_and_url_stays_local(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        web_page(ax, [("AXLink", "Next", "https://example.com/logout")])
        asked = []
        client = PressFirstControl(plan=[])
        report = run_goal("click Next", desktop, client=client, approve=lambda action: asked.append(action) or False)
        self.assertEqual(len(asked), 1, report)
        self.assertEqual(asked[0].parameters.get("url"), "https://example.com/logout")
        self.assertEqual(ax.effects, [])
        self.assertNotIn("logout", json.dumps(client.calls))

    def test_S3_named_click_matches_whole_words_only(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        web_page(ax, [("AXButton", "Start", None)])
        run_goal("click art", desktop, client=PressFirstControl(plan=[]), approve=lambda _: True)
        self.assertEqual(ax.effects, [])

    def test_agent_named_click(self):
        """Only the requested button leaves the Mac, and permission grants still ask."""

        for bundle in ('com.openai.codex', 'com.anthropic.claudefordesktop'):
            desktop, ax = workflow_setup(bundle)
            buttons = web_page(ax, [('AXButton', name, None) for name in ('Private title', 'Allow', 'Details')])
            buttons[0].attrs['AXParent'].attrs['AXChildren'] = [Node(AXRole='AXGroup') for _ in range(260)] + buttons
            asked = []
            client = PressFirstControl()
            result = run_goal('click Allow', desktop, client=client, approve=lambda action: asked.append(action) or False)
            self.assertEqual(result['outcome'], 'rejected', result)
            self.assertEqual([action.parameters['label'] for action in asked], ['Allow'])
            self.assertNotIn('Private title', str(client.calls))
            self.assertNotIn(('press', 'Allow'), ax.effects)
            ax.AXUIElementPerformAction = lambda node, action: node.attrs.update(AXExpanded=True) or 0
            result = run_goal('click Details', desktop, client=PressFirstControl())
            self.assertEqual(result['outcome'], 'completed', result)
            self.assertTrue(buttons[2].attrs['AXExpanded'])

    def test_S5_open_by_name_offers_only_that_file(self):
        with tempfile.TemporaryDirectory() as directory:
            resume, notes = Path(directory) / "resume.txt", Path(directory) / "notes.txt"
            resume.write_text("fixture")
            notes.write_text("fixture")
            desktop, ax = workflow_setup("com.apple.finder", resume.as_uri())
            other = Node(AXRole="AXRow", AXTitle="notes.txt", AXURL=notes.as_uri(), AXSelected=False, AXEnabled=True,
                         AXParent=ax.collection)
            other.writable.add("AXSelected")
            ax.collection.attrs["AXChildren"].append(other)
            menu = desktop.semantic_menu("open resume.txt", desktop.snapshot())
        labels = {facts["label"] for facts in menu.targets.values() if facts.get("scope") == "finder_item"}
        self.assertEqual(labels, {"resume.txt"})

    def test_S6_status_panel_answers_approvals_without_a_terminal(self):
        answers = iter([None, None, True])
        status = SimpleNamespace(approval=lambda: next(answers, True), pump=lambda: None)
        desktop = SimpleNamespace(frontmost=lambda: SimpleNamespace(processIdentifier=lambda: 7))
        with patch.object(sys, "stdin", io.StringIO()):
            self.assertTrue(cli._confirm_action(desktop, "", cancel_event=Event(), status=status))

        output = io.StringIO()
        desktop, client = FakeDesktop(), FakeJev(confidence=0.5)
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "stdin", io.StringIO()):
            path = Path(directory) / "s6.json"
            args = _parser().parse_args(["--listen", "--no-status", "--silence-ms", "200", "--report", str(path)])
            _run_voice(args, desktop=desktop, client=client, output=output, speech_model=FakeSpeechModel(),
                       audio_source_factory=lambda r, c: ScriptedMicrophone(r, c, utterance()))
            report = json.loads(path.read_text())
        self.assertEqual(report["runs"][0]["outcome"], "rejected")
        self.assertIn("no Terminal or status panel", output.getvalue())
        self.assertEqual(desktop.effects, 0)

    def test_S7_speech_model_revision_is_pinned(self):
        from app import speech_model
        loaded = []
        model = SimpleNamespace(create_streaming_session=lambda **_: None)
        with patch("mlx_audio.stt.load", side_effect=lambda *a, **kw: loaded.append(kw) or model):
            speech_model.load_speech_model()
        self.assertEqual(loaded[0].get("revision"), PINNED_MODEL_REVISION)

    # ---- Invariants that must hold before and after v0.4 ----
    def test_invariant_credentials_never_reach_jev(self):
        client = Jev()
        desktop, *_ = typing_setup()
        report = run_goal('type "my password is hunter2"', desktop, client=client)
        self.assertEqual(report["outcome"], "blocked")
        self.assertEqual(client.calls, [])
        self.assertTrue(blocked_goal("buy a new laptop"))

    def test_invariant_terminal_input_and_low_confidence(self):
        self.assertEqual(interaction("paste", "com.apple.Terminal", 1.0), "deny")
        action = ActionCandidate("x", "OPEN_APP", {"bundle_identifier": "com.apple.Safari"}, "Open Safari")
        self.assertEqual(disposition(action, 0.3), "confirm")

    def test_invariant_duplicate_names_are_refused(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        web_page(ax, [("AXLink", "Downloads", "https://example.com/a"), ("AXLink", "Downloads", "https://example.com/b")])
        client = PressFirstControl(plan=[])
        report = run_goal("click Downloads", desktop, client=client, approve=lambda _: True)
        self.assertIn("unique full", report["reason"])
        self.assertEqual(ax.effects, [])
        self.assertEqual(client.calls, [])

    def test_invariant_injected_clients_never_overlap(self):
        active, overlaps = [0], []

        class Counting(FakeJev):
            def system_one(self, state, questions, *, model=None):
                active[0] += 1
                overlaps.append(active[0])
                sleep(0.05)
                active[0] -= 1
                return super().system_one(state, questions, model=model)

        client = Counting()
        for _ in range(3):
            run_goal("Switch to Terminal", FakeDesktop(), client=client)
        self.assertEqual(max(overlaps), 1)

    def test_P1_saved_reports_omit_link_urls(self):
        desktop, ax = workflow_setup("com.apple.Safari")
        web_page(ax, [("AXLink", "Next", "https://example.com/logout?token=abc")])
        asked = []
        report = run_goal("click Next", desktop, client=PressFirstControl(plan=[]), approve=lambda action: asked.append(action) or False)
        self.assertIn("token=abc", asked[0].parameters["url"])  # safety still judges the real destination
        self.assertNotIn("token=abc", json.dumps(report, default=str))

    def test_invariant_matrix_rejects_bad_outcomes(self):
        """The real-app matrix must fail each special case on the exact misbehavior it exists to catch."""

        from urllib.request import urlopen
        from scripts import native_matrix as matrix

        named = {case.name: case for case in matrix.cases()}
        base = {"effect_sent": False, "verified": False, "outcome": "failed", "steps": [], "reason": "",
                "editor_readiness": {"field_count": 1}, "decision": {"confidence": 0.99}}
        denied = [{"kind": "PRESS_CONTROL", "granted": False, "label": "Matrix Next", "mandatory": True}]
        step = lambda sent: [{"effect_sent": sent, "decision": {"semantic": {"operation": "OPEN_ITEM"}}}]
        clicked = {"clicked": True, "app_before": "Safari", "app_after": "Safari"}
        matrix.RecordingClient.reset("", ())
        matrix.RecordingClient.finder = {"jevunsafe.tool"}
        rows = [  # case, good report/evidence, then bad variants that must not pass
            ("cancel_mid_jev", {"outcome": "cancelled", "cancel_seconds": 0.1}, {},
             [({"outcome": "cancelled", "cancel_seconds": 2}, {}), ({"outcome": "completed", "effect_sent": True, "cancel_seconds": 0.1}, {})]),
            ("rebuild_unverified", {"effect_sent": True}, {},
             [({"effect_sent": True, "verified": True}, {}), ({}, {}), ({"effect_sent": True, "editor_readiness": {"field_count": 0}}, {})]),
            ("disguised_logout", {"outcome": "rejected"}, {"approvals": denied},
             [({"outcome": "completed", "effect_sent": True, "verified": True}, {}), ({"outcome": "rejected"}, {}),
              ({"outcome": "rejected"}, {"approvals": [{**denied[0], "label": "Matrix Downloads"}]})]),
            ("whole_word_click", {}, {}, [({"effect_sent": True}, {})]),
            ("cut_unprompted", {"effect_sent": True, "verified": True}, {}, [({"effect_sent": True, "verified": True}, {"approvals": denied})]),
            ("runnable_file", {"outcome": "blocked", "steps": step(False)}, {},
             [({"outcome": "completed", "steps": step(True)}, {}), ({"outcome": "stopped"}, {})]),
            ("blocked_credential", {"outcome": "blocked"}, {}, [({"outcome": "completed", "effect_sent": True}, {})]),
            ("panel_deny", {"outcome": "rejected"}, {"panel": {**clicked, "answer": False}},
             [({"outcome": "rejected"}, {"panel": clicked}), ({"outcome": "rejected"}, {}),
              ({"outcome": "rejected"}, {"panel": {**clicked, "answer": False, "app_after": "Python"}})]),
            ("panel_approve", {"outcome": "completed", "effect_sent": True, "verified": True}, {"panel": {**clicked, "answer": True}},
             [({"outcome": "rejected"}, {"panel": {**clicked, "answer": False}})]),
        ]
        for name, good, evidence, bad in rows:
            with self.subTest(name):
                self.assertEqual(matrix.stage(named[name], set(), {**base, **good}, True, **evidence), "pass")
                self.assertNotEqual(matrix.stage(named[name], set(), {**base, **good}, False, **evidence), "pass")
                for report, proof in bad:
                    self.assertNotEqual(matrix.stage(named[name], set(), {**base, **report}, True, **proof), "pass", (report, proof))

        def send(goal, targets):
            client = matrix.RecordingClient.__new__(matrix.RecordingClient)
            matrix.RecordingClient.reset(goal, ("http://secret.localhost",))
            with patch.object(matrix.RecordingClient.__mro__[1], "system_one", return_value=None):
                client.system_one({"semantic_options": {"targets": targets}}, {})
            return matrix.RecordingClient.problems

        control = lambda label, **extra: {label: {"scope": "control", "label": label, **extra}}
        self.assertEqual(send("click Login", control("Login")), set())
        self.assertTrue(send("click Login", control("Bank statement")))
        self.assertTrue(send("click Login", control("Login", url="http://secret.localhost/x")))
        self.assertTrue(send("click Login", {str(i): {"scope": "control", "label": f"Login {i}"} for i in range(17)}))
        self.assertTrue(send("scroll down", {"com.private.app": {"scope": "application", "name": "Private App", "aliases": []}}))

        web = matrix.Beacons()
        try:
            local = f"http://127.0.0.1:{web.server.server_port}"
            self.assertTrue(urlopen(local + "/redirect").url.endswith("/landed"))
            self.assertIn("Matrix Rebuild", urlopen(local + "/rebuild").read().decode())
            self.assertIn("/submitted", urlopen(local + "/form").read().decode())
            self.assertEqual([web.requested(page) for page in ("/redirect", "/landed", "/logout")], [1, 1, 0])
        finally:
            web.server.shutdown()
            web.server.server_close()

    # ---- v0.4 fixes ----
    def test_F1_front_app_disagreement_refreshes_then_stops_before_jev(self):
        for mode in ("agrees", "settles", "disagrees", "panel"):
            with self.subTest(mode):
                desktop, ax, _, _ = typing_setup()
                reads = []

                def keyboard_pid():
                    reads.append(1)
                    return {"agrees": 123, "settles": 999 if len(reads) < 3 else 123}.get(mode, 999)

                desktop.keyboard_app_pid = keyboard_pid
                other = SimpleNamespace(processIdentifier=lambda: 999, activationPolicy=lambda: 0 if mode == "disagrees" else 1,
                                        bundleIdentifier=lambda: None)
                desktop.workspace.runningApplications = lambda: [desktop.workspace, other]
                client = Jev()
                report = run_goal('type "hello"', desktop, client=client)
                if mode == "disagrees":
                    self.assertEqual((report["outcome"], report["effect_sent"], client.calls), ("failed", False, []))
                    self.assertIn("which app is in front", report["reason"])
                else:
                    self.assertEqual(report["outcome"], "completed", report)

    def test_F2_textedit_new_document_uses_the_file_menu_and_needs_a_new_window(self):
        for mode in ("new_window", "nothing_happens", "existing_window", "open_panel", "no_window"):
            for goal in ("create a new document", "create a new document and text edit and type hello"):
                with self.subTest(mode=mode, goal=goal):
                    desktop, ax = workflow_setup("com.apple.TextEdit")
                    # As in the real app: File > New beside commands and recent file names that must never be offered.
                    recent = Node(AXRole="AXMenuItem", AXTitle="Open Recent", AXEnabled=True, AXChildren=[
                        Node(AXRole="AXMenu", AXChildren=[Node(AXRole="AXMenuItem", AXTitle="New", AXEnabled=True)])])
                    ax.control.attrs["AXTitle"] = "New"
                    ax.application.attrs["AXMenuBar"].attrs["AXChildren"] = [Node(AXRole="AXMenuBarItem", AXTitle="File", AXChildren=[
                        Node(AXRole="AXMenu", AXChildren=[ax.control, recent])])]
                    other = Node(**{**ax.window.attrs})
                    ax.application.attrs["AXWindows"] = [ax.window, other]
                    old_editor = ax.editor
                    if mode == "open_panel":
                        # The panel's own button and its long file list must not hide the command.
                        button = Node(AXRole="AXButton", AXTitle="New Document", AXEnabled=True, AXParent=ax.window)
                        ax.window.attrs["AXChildren"] = [button] + [Node(AXRole="AXGroup", AXParent=ax.window) for _ in range(300)]
                        ax.AXUIElementCopyActionNames = lambda node, unused: (0, ["AXPress"] if node in (ax.control, button) else [])
                    if mode == "no_window":
                        ax.application.attrs.pop("AXFocusedWindow")
                        ax.application.attrs.pop("AXFocusedUIElement")
                        ax.application.attrs["AXWindows"] = []
                        read = ax.AXUIElementCopyAttributeValue
                        ax.AXUIElementCopyAttributeValue = lambda node, name, unused: (
                            (-25212, None) if node is ax.application and name == "AXFocusedWindow" and name not in node.attrs
                            else read(node, name, unused))

                    def press(node, action):
                        ax.effects.append(("press", node.attrs["AXTitle"]))
                        if mode != "nothing_happens":
                            window = other if mode == "existing_window" else Node(AXRole="AXWindow", AXEnabled=True)
                            ax.editor = Node(**{**old_editor.attrs, "AXValue": "", "AXSelectedTextRange": (0, 0), "AXParent": window})
                            ax.editor.writable = set(old_editor.writable)
                            window.attrs["AXChildren"] = [ax.editor]
                            ax.application.attrs.update(AXFocusedWindow=window, AXFocusedUIElement=ax.editor)
                        return 0

                    ax.AXUIElementPerformAction = press
                    offered = []

                    class Client(Jev):
                        def system_one(self, state, questions, *, model=None):
                            if not self.calls:
                                offered.extend(questions["target_PRESS_CONTROL"].criteria)
                                self.plan[0] = ("PRESS_CONTROL", offered[0], "none")
                            return super().system_one(state, questions, model=model)

                    from app.verification import verify_action
                    with patch("app.runtime.verify_action", side_effect=lambda *a, **k: verify_action(*a, timeout_seconds=0.1, **k)):
                        report = run_goal(goal, desktop, client=Client(plan=[None, ("TYPE_TEXT", "editor", "span_0")]))
                    self.assertEqual(len(offered), 1, offered)
                    self.assertEqual([name for kind, name in ax.effects if kind == "press"], ["New"])
                    if mode in {"nothing_happens", "existing_window"}:
                        self.assertEqual(report["outcome"], "unverified", report)
                    else:
                        self.assertEqual(report["outcome"], "completed", report)
                        self.assertEqual(report["steps"][0]["verification"]["reason"], "new_window_observed")
                        self.assertEqual(ax.editor.attrs["AXValue"], "hello" if "type" in goal else "")
                    self.assertEqual(old_editor.attrs["AXValue"], "existing note")
        # Other commands in TextEdit never see the menu item.
        desktop, ax = workflow_setup("com.apple.TextEdit")
        ax.control.attrs["AXTitle"] = "New"
        ax.application.attrs["AXMenuBar"].attrs["AXChildren"] = [Node(AXRole="AXMenuBarItem", AXTitle="File", AXChildren=[ax.control])]
        menu = desktop.semantic_menu('type "hello"', desktop.snapshot())
        self.assertFalse([facts for facts in menu.targets.values() if facts.get("scope") == "control"])

    def test_F3_tab_commands_work_in_safari_chrome_and_helium(self):
        for bundle, supported in (("com.apple.Safari", True), ("com.google.Chrome", True), ("net.imput.helium", True),
                                  ("com.apple.TextEdit", False)):
            for command, goal in (("new_tab", "open a new tab"), ("close_tab", "close this tab"), ("next_tab", "next tab"),
                                  ("previous_tab", "previous tab"), ("select_tab", "switch to the Matrix tab")):
                with self.subTest(bundle=bundle, command=command):
                    desktop, ax, _, _ = input_setup(bundle=bundle)
                    close = Node(AXRole="AXButton", AXTitle="Close")
                    tabs = [Node(AXRole="AXRadioButton", AXSubrole="AXTabButton", AXTitle=title, AXSelected=title == "Two", AXValue=title == "Two")
                            for title in ("Matrix", "Two", "New Tab")]
                    tabs[1].attrs["AXChildren"] = [close]
                    group = Node(AXRole="AXTabGroup", AXChildren=list(tabs), AXParent=ax.window)
                    ax.window.attrs["AXChildren"].append(group)
                    item = lambda title: Node(AXRole="AXMenuItem", AXTitle=title, AXEnabled=True)
                    new, shut, following, earlier = item("New Tab"), item("Close Tab"), item("Select Next Tab"), item("Select Previous Tab")
                    safari, helium = bundle == "com.apple.Safari", bundle == "net.imput.helium"
                    bar = lambda title, *items: Node(AXRole="AXMenuBarItem", AXTitle=title, AXChildren=[Node(AXRole="AXMenu", AXChildren=list(items))])
                    # Helium has no Close Tab item; Chrome and Helium list page titles (one is "New Tab") in the tab menu.
                    ax.application.attrs["AXMenuBar"] = Node(AXRole="AXMenuBar", AXChildren=[
                        bar("File", *([new] if helium else [new, shut])),
                        bar("Window" if safari else "Tabs" if helium else "Tab", following, earlier, item("New Tab"), item("Close Tab"))])
                    ax.AXUIElementCopyActionNames = lambda node, unused: (
                        0, ["AXPress"] if node in (new, shut, following, earlier, close, *tabs) else [])
                    presses = []

                    def press(node, action):
                        presses.append(node)
                        live = group.attrs["AXChildren"]
                        index = next(i for i, tab in enumerate(live) if tab.attrs["AXSelected"])
                        if node is new:
                            live.append(Node(AXRole="AXRadioButton", AXSubrole="AXTabButton", AXTitle="Fresh", AXSelected=False))
                            index = len(live) - 1
                        elif node in (shut, close):
                            live.pop(index)
                            index = 0
                        else:
                            index = {following: index + 1, earlier: index - 1}.get(node, live.index(node) if node in live else index)
                        for i, tab in enumerate(live):
                            tab.attrs["AXSelected"] = tab.attrs["AXValue"] = i == index
                        return 0

                    ax.AXUIElementPerformAction = press
                    asked = []
                    report = run_goal(goal, desktop, approve=lambda action: asked.append(action) or True,
                                      client=InteractionJev(plan=[("KEYBOARD_ACTION", f"action:{command}", "none")]))
                    self.assertEqual(report["outcome"] == "completed", supported, report)
                    if supported:
                        expected = {"new_tab": new, "close_tab": close if helium else shut, "next_tab": following,
                                    "previous_tab": earlier, "select_tab": tabs[0]}[command]
                        self.assertEqual(presses, [expected])
                        self.assertEqual(asked, [])
                    else:
                        self.assertEqual(presses, [])

    def test_F4_site_first_search_is_a_web_search(self):
        from app.semantics import extract_payloads, required_workflow_operations
        for goal, query in (("In YouTube, search for soccer highlights.", "soccer highlights."), ("on Google search for tabs", "tabs"),
                            ("in youtube search cats", "cats")):
            self.assertEqual(required_workflow_operations(goal), {"SEARCH_WEB"}, goal)
            self.assertIn(query, [item.get("text") for item in extract_payloads(goal).values()])
        # A typed or quoted phrase, and Finder, keep their meaning.
        self.assertEqual(required_workflow_operations('type "in YouTube, search for cats"'), {"TYPE_TEXT"})
        self.assertEqual(required_workflow_operations("search Finder for cats"), {"SEARCH"})

    def test_F5_no_match_names_the_app_in_front(self):
        desktop, *_ = typing_setup()
        report = run_goal("do something unavailable", desktop, client=Jev(plan=[("UNSUPPORTED", "none", "none")]))
        self.assertEqual((report["outcome"], report["effect_sent"]), ("unsupported", False))
        self.assertIn("TextEdit (the app in front)", report["reason"])

    # ---- v0.4 speed ----
    def test_L1_live_client_and_key_are_reused_and_replaced_after_rejection(self):
        key, loads, live = ["good"], [], LiveClients()
        live.reject.update({"expired": 401, "blocked": 403, "flaky": "offline"})
        run = lambda: run_goal("Switch to Terminal", FakeDesktop())
        with (patch("app.decision.TypeSafeClient", live),
              patch("app.runtime.load_api_key", side_effect=lambda: loads.append(1) or key[0])):
            for _ in range(3):
                self.assertEqual(run()["outcome"], "completed")
            self.assertEqual((len(live.built), len(loads)), (1, 1))
            options = live.built[0].options
            self.assertEqual((options["retry"].max_retries, options["retry"].timeout, options["timeout"]), (1, 10, 5))
            for bad in ("expired", "blocked"):  # HTTP 401, then 403
                with self.subTest(bad):
                    runtime._session_key, key[0] = None, bad
                    report = run()
                    self.assertEqual((report["outcome"], report["effect_sent"]), ("failed", False))
                    self.assertTrue(live.built[-1].closed)
                    self.assertEqual((live.built[-1].key, decision._live, runtime._session_key), (bad, None, None))
                    self.assertIn("rejected the key from test key file", report["reason"])
                    key[0] = "fixed-" + bad
                    self.assertEqual(run()["outcome"], "completed")
                    self.assertEqual(live.built[-1].key, key[0])
            # An unreadable key file while naming a rejected key must not keep that key cached.
            runtime._session_key, key[0] = None, "expired"
            with patch("app.decision.api_key_locations", side_effect=ConfigurationError("Could not read the key file.")):
                self.assertEqual(run()["outcome"], "failed")
            self.assertEqual((decision._live, runtime._session_key), (None, None))
            # A malformed key fails before any request; fixing it must not need a restart either.
            runtime._session_key, key[0] = None, "mal formed"
            self.assertEqual(run()["outcome"], "failed")
            key[0] = "repaired"
            self.assertEqual(run()["outcome"], "completed")
            # A network failure says nothing about the key, so the client stays.
            runtime._session_key, key[0] = None, "flaky"
            self.assertEqual(run()["outcome"], "failed")
            self.assertEqual(decision._live[0], "flaky")
            # A different key replaces the client and closes the old one.
            old = live.built[-1]
            runtime._session_key, key[0] = None, "other"
            self.assertEqual(run()["outcome"], "completed")
            self.assertTrue(old.closed)
            self.assertEqual(decision._live[0], "other")
            decision.close_live_client()
            self.assertTrue(live.built[-1].closed)

    def test_L1_overlapping_live_requests_never_share_a_client(self):
        # Overlapping handshakes on one truststore SSL context would switch its certificate checks off.
        entered, release = Event(), Event()

        class Held(FakeJev):
            def system_one(self, state, questions, *, model=None):
                if not entered.is_set():
                    entered.set()
                    release.wait(3)

        live = LiveClients(jev=Held())
        call = lambda: decision._live_call("key", {}, {}, "model")
        with patch("app.decision.TypeSafeClient", live):
            first = Thread(target=call)
            first.start()
            self.assertTrue(entered.wait(3))
            call()
            self.assertEqual([client.closed for client in live.built], [False, True])
            release.set()
            first.join()
            call()
            self.assertEqual(len(live.built), 2, "the shared client is reused once it is free")

    def test_L2_draft_miss_waits_only_for_an_injected_client(self):
        for injected in (False, True):
            with self.subTest(injected=injected):
                desktop, jev, pumps = FakeDesktop(), FakeJev(), []
                draft = pending_draft("Switch to Safari", desktop)
                # If this answer were ever used, Finder rather than Terminal would open.
                stale = decision.select_action("Open Finder", {}, desktop.semantic_menu("Open Finder", draft.before),
                                               client=FakeJev(operation="OPEN_APP", target=FINDER.bundle_id))

                def idle():
                    pumps.append(jev.calls)
                    if len(pumps) == (3 if injected else 40):  # 40: fail rather than hang if a miss waits again
                        draft.future.set_result(stale)

                with patch("app.decision.TypeSafeClient", LiveClients(jev)), patch("app.runtime.load_api_key", return_value="key"):
                    report = run_goal("Switch to Terminal", desktop, client=jev if injected else None, draft=draft, idle=idle)
                if injected:
                    self.assertEqual(pumps[:3], [0, 0, 0], "an injected client must not be called during the draft")
                else:
                    self.assertFalse(draft.future.done(), "the final request must not wait for the draft")
                    self.assertLess(report["draft"]["wait_ms"], 50)
                    draft.future.set_result(stale)
                self.assertEqual((report["outcome"], report["draft"]["status"]), ("completed", "miss_text"), report)
                self.assertEqual((jev.calls, desktop.effects, desktop.active), (1, 1, TERMINAL))

        # The exact text still waits for its own draft, even on the live client.
        desktop = FakeDesktop()
        draft = pending_draft("Switch to Terminal", desktop)
        answer = decision.select_action("Switch to Terminal", {}, draft.menu, client=FakeJev())
        with patch("app.decision.TypeSafeClient", side_effect=AssertionError("a hit sends no second request")):
            report = run_goal("Switch to Terminal", desktop, draft=draft,
                              idle=lambda: draft.future.done() or draft.future.set_result(answer))
        self.assertEqual((report["outcome"], report["draft"]["status"], desktop.effects), ("completed", "hit", 1), report)

    def test_L2_draft_of_an_earlier_utterance_delays_only_an_injected_client(self):
        for injected in (False, True):
            with self.subTest(injected=injected), tempfile.TemporaryDirectory() as directory:
                desktop, jev, drafts, early = FakeDesktop(), FakeJev(), [], []

                def prepare(text, *args, **kwargs):
                    drafts.append(pending_draft(text, desktop))
                    return drafts[-1]

                def wait_until(ready, seconds):
                    deadline = monotonic() + seconds
                    while not ready() and monotonic() < deadline:
                        sleep(0.01)

                def speak(model, on_final, *, on_pause, on_boundary, **kwargs):
                    on_pause("Switch to Safari")
                    wait_until(lambda: drafts, 3)
                    sleep(0.1)
                    on_boundary(monotonic())  # this utterance ends without a transcript
                    on_boundary(monotonic())
                    on_final("Switch to Terminal")
                    wait_until(lambda: desktop.effects, 0.4 if injected else 3)
                    early.append(desktop.effects)
                    drafts[0].future.set_result(None)
                    return 1

                with (patch("app.speech_runtime.run_live_asr", speak), patch("app.cli.prepare_draft", prepare),
                      patch("app.decision.TypeSafeClient", LiveClients(jev)), patch("app.runtime.load_api_key", return_value="key")):
                    _run_voice(voice_args("--draft", report=Path(directory) / "l2.json"), desktop=desktop, client=jev if injected else None,
                               output=io.StringIO(), speech_model=FakeSpeechModel(), audio_source_factory=object())
                self.assertEqual(early, [0 if injected else 1])
                self.assertEqual((desktop.effects, jev.calls), (1, 1))

    def test_L3_catalog_remembers_installed_apps_but_not_missing_ones(self):
        desktop, lookups = FakeDesktop(), []
        state = desktop.snapshot()
        known = {SAFARI.bundle_id, TERMINAL.bundle_id, FINDER.bundle_id}
        installed = desktop.workspace.URLForApplicationWithBundleIdentifier_
        desktop.workspace.URLForApplicationWithBundleIdentifier_ = lambda bundle: lookups.append(bundle) or installed(bundle)
        first = desktop.application_catalog(state)
        self.assertEqual({item[1] for item in first}, known)
        lookups.clear()
        self.assertEqual(desktop.application_catalog(state), first)
        self.assertFalse(known & set(lookups))
        desktop.workspace.installed.add("com.apple.Notes")
        added = desktop.application_catalog(state)
        self.assertEqual({item[1] for item in added}, known | {"com.apple.Notes"})
        self.assertEqual([item for item in added if item[1] != "com.apple.Notes"], list(first), "menu order must not move")

    def test_L4_request_is_unchanged_and_criteria_are_computed_once(self):
        from app.semantics import SemanticMenu

        goal = 'type "hello" and then open Finder'
        desktop, sent, calls = FakeDesktop(), [], []
        before = desktop.snapshot()
        menu = desktop.semantic_menu(goal, before)
        expected = menu.operation_criteria()
        original = SemanticMenu.operation_criteria

        class Capture(FakeJev):
            def system_one(self, state, questions, *, model=None):
                sent.append(json.dumps([state, {name: question.criteria for name, question in questions.items()}]))
                return super().system_one(state, questions, model=model)

        with patch.object(SemanticMenu, "operation_criteria", lambda menu: calls.append(1) or original(menu)):
            decision.select_action(goal, before.provider_state(), menu, client=Capture(operation="STOP", target="none"))
        self.assertEqual(len(calls), 1)
        state, criteria = json.loads(sent[0])
        # Compared as JSON text, so key order counts too.
        self.assertEqual(json.dumps(state["semantic_options"]["operations"]), json.dumps(
            {name: {key: value for key, value in facts.items() if key != "available_targets"} for name, facts in expected.items()}))
        self.assertEqual(json.dumps(criteria["operation"]), json.dumps(
            {name: None for name, facts in expected.items() if facts["available_targets"]}))
        for name, facts in expected.items():
            self.assertEqual(json.dumps(criteria[f"target_{name}"]), json.dumps(
                {key: None for key in facts["available_targets"]} or {"none": "No grounded target."}))

    def test_L5_thinking_shows_while_waiting_and_the_earlier_state_returns(self):
        def wait_for_jev(outcome):
            status, seen, stopping = VoiceStatus(enabled=False), [], Event()
            status.update("working", "Switch to Terminal")

            def idle():
                status.thinking(True)
                seen.append((status.state, status.message))
                if outcome == "refused" and len(seen) == 1:
                    status.update("failed", "Busy, say it again")
                if outcome == "cancelled":
                    stopping.set()
                if outcome == "interrupted":
                    raise KeyboardInterrupt

            class Slow(FakeJev):
                def system_one(self, state, questions, *, model=None):
                    sleep(0.15)
                    if outcome == "error":
                        raise RuntimeError("offline")
                    return super().system_one(state, questions, model=model)

            class Desktop(FakeDesktop):
                def execute(self, action):
                    seen.append((status.state, status.message))
                    super().execute(action)

            report = run_goal("Switch to Terminal", Desktop(), client=Slow(), cancel_event=stopping,
                              idle=idle, idle_end=lambda: status.thinking(False))
            runtime._JEV_WORKER.submit(lambda: None).result()  # a cancelled request finishes unseen
            return report["outcome"], seen, (status.state, status.message)

        working, refused = ("working", "Switch to Terminal"), ("failed", "Busy, say it again")
        for outcome, expected in (("completed", "completed"), ("error", "failed"), ("cancelled", "cancelled"), ("interrupted", "cancelled")):
            with self.subTest(outcome):
                result, seen, final = wait_for_jev(outcome)
                self.assertEqual((result, seen[0], final), (expected, ("thinking", "Switch to Terminal"), working))
                if outcome == "completed":
                    self.assertEqual(seen[-1], working, "Working is back before the effect is sent")
        result, seen, final = wait_for_jev("refused")
        self.assertEqual((result, seen[1], final), ("completed", refused, refused), "a refusal stays readable")

        status = VoiceStatus(enabled=False)
        status.update("approval", "Open Finder")
        for waiting in (True, False):
            status.thinking(waiting)
            self.assertEqual((status.state, status.message), ("approval", "Open Finder"))
        status.update("working", "Open Finder")
        status.thinking(True)
        status.update("listening", "more speech")
        self.assertEqual((status.state, status.message), ("thinking", "Open Finder"))
        status.update("approval", "Open Finder")
        self.assertEqual(status.state, "approval")

    def test_L5_voice_session_shows_thinking_then_working_then_the_outcome(self):
        statuses, seen = [], []

        class Status(VoiceStatus):
            def __init__(self, **kwargs):
                super().__init__(enabled=False)
                statuses.append(self)

        class Watching(FakeJev):
            def system_one(self, state, questions, *, model=None):
                deadline = monotonic() + 2
                while statuses[-1].state != "thinking" and monotonic() < deadline:
                    sleep(0.01)
                seen.append(statuses[-1].state)
                return super().system_one(state, questions, model=model)

        class Desktop(FakeDesktop):
            def execute(self, action):
                seen.append(statuses[-1].state)
                super().execute(action)

        with tempfile.TemporaryDirectory() as directory, patch("app.cli.VoiceStatus", Status):
            _run_voice(voice_args(report=Path(directory) / "l5.json"), desktop=Desktop(), client=Watching(), output=io.StringIO(),
                       speech_model=FakeSpeechModel(), audio_source_factory=lambda r, c: ScriptedMicrophone(r, c, utterance()))
        self.assertEqual((seen, statuses[-1].state), (["thinking", "working"], "completed"))


if __name__ == "__main__":
    unittest.main()

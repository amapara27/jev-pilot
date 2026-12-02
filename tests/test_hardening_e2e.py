"""v0.5 hardening contract: one test per plan item (S0, R1–R10, P1–P2, S1–S7), plus invariants that must not move.

Written before the fixes (user request, 2026-12-01). Test names carry the plan ID so a failure names its item.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from importlib.metadata import version
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app import cli
from app.cli import _parser, _run_voice, _save_report
from app.interactions import InteractionTarget
from app.models import ActionCandidate
from app.runtime import run_goal
from app.safety import blocked_goal, disposition
from test_cli_e2e import FakeDesktop, FakeJev
from test_speech_e2e import FakeSpeechModel, FakeStreamingSession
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


class HardeningContract(unittest.TestCase):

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
            (lambda: interaction("close_tab", "com.google.Chrome", 0.5), "confirm"),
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

    # ---- Invariants that must hold before and after v0.5 ----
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


if __name__ == "__main__":
    unittest.main()

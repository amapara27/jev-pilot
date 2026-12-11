"""Exercise jvpilot setup through the CLI with a fake home, key, TypeSafe, macOS and speech model."""

from __future__ import annotations

import builtins
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import getpass
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from typesafe_sdk import TypeSafeError

from app import setup
from app.cli import main
from app.config import ConfigurationError, api_key_locations, load_api_key, save_api_key
from app.decision import JevCallError, _provider_error
from app.runtime import run_goal
from test_cli_e2e import FakeDesktop, FakeJev
from test_speech_e2e import FakeMicrophone, FakeSpeechModel


KEY = "fixture-key-aaaa1111"
OTHER_KEY = "fixture-key-bbbb2222"


class ProviderFailure(TypeSafeError):
    """Carry only the status; the message quotes a key to prove setup never prints it."""

    def __init__(self, status=None):
        Exception.__init__(self, f"provider text quoting {KEY} {OTHER_KEY}")
        self.status = status
        self.request_id = None
        self.body = None


class World:
    """One fake Mac: home, terminal answers, TypeSafe, permissions and model cache."""

    def __init__(self, home, *, tty=True, granted=True, cached=True, checkout=None):
        self.home, self.tty = Path(home), tty
        self.file = self.home / "Library/Application Support/Jev Pilot/.env"
        self.granted = dict.fromkeys(("accessibility", "microphone", "monitoring"), granted)
        self.cached = cached
        self.checkout = checkout or self.home / "not-a-checkout"
        self.answers, self.keys, self.responses = [], [], []
        self.asked, self.tested, self.events = [], [], []
        self.heard = False
        self.download = Mock(side_effect=lambda: (self.events.append("download"), setattr(self, "cached", True)))

    def client(self, *, api_key, **kwargs):
        def system_one(*args, **kwargs):
            self.tested.append(api_key)
            response = self.responses.pop(0) if self.responses else None
            if response is not None:
                raise response
        fake = SimpleNamespace(system_one=system_one)
        return Mock(__enter__=lambda _: fake, __exit__=lambda *_: False)

    def take(self, queue):
        if not queue:
            raise AssertionError("setup asked an unexpected question")
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def hidden(self, prompt):
        self.asked.append(prompt)
        return self.take(self.keys)

    def typed(self, prompt=""):
        return self.take(self.answers)

    def ask_macos(self, name, result=False):
        self.events.append(name)
        return result

    def run(self, *argv, environment=None, client=None, **kwargs):
        """Return status and every byte written to any stream."""

        output, streams = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            for item in (
                patch.dict(os.environ, environment or {}, clear=True),
                patch("app.config.Path.home", return_value=self.home),
                patch("app.config.repository_root", return_value=self.checkout),
                patch("sys.stdin", SimpleNamespace(isatty=lambda: self.tty, readline=lambda: "\n")),
                patch.object(builtins, "input", self.typed),
                patch.object(getpass, "getpass", self.hidden),
                patch.object(setup, "TypeSafeClient", self.client),
                patch.object(setup, "AX", SimpleNamespace(
                    AXIsProcessTrusted=lambda: self.granted["accessibility"], kAXTrustedCheckOptionPrompt="prompt",
                    AXIsProcessTrustedWithOptions=lambda _: self.ask_macos("accessibility prompt"))),
                patch.object(setup, "Quartz", SimpleNamespace(
                    CGPreflightListenEventAccess=lambda: self.granted["monitoring"],
                    CGRequestListenEventAccess=lambda: self.ask_macos("monitoring prompt"))),
                patch.object(setup, "_microphone_access", lambda: 3 if self.granted["microphone"] else 0),
                patch.object(setup, "_hear", lambda: self.ask_macos("microphone", self.heard)),
                patch.object(setup, "subprocess", SimpleNamespace(run=lambda command, **_: self.events.append(command[-1]))),
                patch.object(setup, "_host_app", lambda: "Terminal"),
                patch.object(setup, "_model_cached", lambda: self.cached),
                patch.object(setup, "_download_model", self.download),
                # Pressing Enter at once keeps permission waits instant.
                patch.object(setup.select, "select", lambda readers, *_: (readers, [], [])),
                redirect_stdout(streams), redirect_stderr(streams),
            ):
                stack.enter_context(item)
            status = main(list(argv), output=output, client=client, **kwargs)
        return status, output.getvalue() + streams.getvalue()


class SetupEndToEnd(unittest.TestCase):
    """Each scenario starts from a fresh fake home; no real key file, permission or network is touched."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / "Library/Application Support").mkdir(parents=True)

    def world(self, **kwargs):
        return World(self.home, **kwargs)

    def saved(self, world, text):
        world.file.parent.mkdir(parents=True, exist_ok=True)
        world.file.write_text(text)

    def assertNoKey(self, text):
        for key in (KEY, OTHER_KEY):
            self.assertNotIn(key, text)

    def test_new_user_finishes_every_step_and_rerun_skips_all_of_them(self):
        world = self.world(cached=False)
        world.keys, world.answers = [f"  {KEY}\n"], [""]
        status, text = world.run("setup")
        self.assertEqual(status, 0, text)
        self.assertTrue(text.rstrip().endswith("You're ready. Start with: jvpilot --listen"), text)
        self.assertEqual(world.file.read_text(), f"TYPESAFE_API_KEY={KEY}\n")
        self.assertEqual(world.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(world.file.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(world.tested, [KEY])
        self.assertEqual(world.download.call_count, 1)
        self.assertNoKey(text + "".join(world.asked))

        # Nothing is queued, so any question on the rerun fails the test.
        again = self.world()
        status, text = again.run("/setup")
        self.assertEqual(status, 0, text)
        self.assertEqual((again.asked, again.events), ([], []))
        self.assertIn(str(again.file), text)
        self.assertNoKey(text)

    def test_bad_pastes_are_refused_without_a_request_and_then_rejected_keys_retry(self):
        world = self.world()
        bad = ["two words here", "kéy-with-accents", "short", f"TYPESAFE_API_KEY={KEY}", f'"{KEY}"', "abcdefgh${HOME}"]
        world.keys = [*bad, OTHER_KEY, KEY]
        world.responses = [ProviderFailure(401), None]
        status, text = world.run("setup")
        self.assertEqual(status, 0, text)
        self.assertEqual(text.count("That doesn't look like a key"), len(bad))
        self.assertIn("TypeSafe rejected this key", text)
        self.assertEqual(world.tested, [OTHER_KEY, KEY])
        self.assertEqual(world.file.read_text(), f"TYPESAFE_API_KEY={KEY}\n")
        self.assertNoKey(text)

    def test_unreachable_typesafe_retries_then_saves_only_on_request(self):
        for error, message in ((ProviderFailure(), "Couldn't reach TypeSafe, check your internet."),
                               (ProviderFailure(503), "HTTP 503"), (OSError(KEY), "OSError")):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as home:
                world = World(home)
                world.keys, world.answers = [KEY], ["y", "n", ""]
                world.responses = [error, error]
                status, text = world.run("setup")
                self.assertEqual(status, 1)
                self.assertIn(message, text)
                self.assertFalse(world.file.exists(), "Enter must not save an untested key")
                self.assertEqual(world.tested, [KEY, KEY])
                self.assertNoKey(text)

        world = self.world()
        world.keys, world.answers, world.responses = [KEY], ["n", "y"], [ProviderFailure()]
        status, text = world.run("setup")
        self.assertEqual(status, 1)
        self.assertIn("NOT TESTED", text)
        self.assertNotIn("You're ready", text)
        self.assertEqual(world.file.read_text(), f"TYPESAFE_API_KEY={KEY}\n")
        # The next run tests the saved key and finishes without asking for it.
        status, text = self.world().run("setup")
        self.assertEqual(status, 0, text)

    def test_rejected_saved_key_is_replaced_after_confirmation_and_other_lines_survive(self):
        before = f"# mine\r\nA=1\n\nexport TYPESAFE_API_KEY='{OTHER_KEY}' # old\nnot a setting\nB=\"two words\""
        for answer, replaced in (("n", False), ("", True)):
            with self.subTest(answer=answer):
                world = self.world()
                self.saved(world, before)
                before_bytes = world.file.read_bytes()
                world.keys, world.answers, world.responses = [KEY], [answer], [ProviderFailure(403)]
                status, text = world.run("setup")
                self.assertEqual(status, 0 if replaced else 1, text)
                self.assertIn("TypeSafe rejected this key", text)
                self.assertNoKey(text)
                if not replaced:
                    self.assertEqual(world.file.read_bytes(), before_bytes)
                    self.assertEqual(world.asked, [])
                else:
                    self.assertEqual(world.file.read_bytes().decode(),
                                     f"# mine\r\nA=1\n\nnot a setting\nB=\"two words\"\nTYPESAFE_API_KEY={KEY}\n")
                    self.assertEqual(world.file.stat().st_mode & 0o777, 0o600)
                    self.assertEqual([item.name for item in world.file.parent.iterdir()], [".env"])

    def test_failed_save_leaves_the_file_and_error_text_clean(self):
        world = self.world()
        self.saved(world, f"A=1\nTYPESAFE_API_KEY={OTHER_KEY}\n")
        before = world.file.read_bytes()
        with patch("app.config.Path.home", return_value=self.home):
            with self.assertRaises(ConfigurationError) as caught:
                save_api_key(KEY + " # would be cut")  # a value .env would change must not replace the good file
            self.assertNoKey(str(caught.exception))
            with patch("app.config.os.replace", side_effect=OSError("disk")), self.assertRaises(OSError) as caught:
                save_api_key(KEY)
            self.assertNoKey(str(caught.exception))
        self.assertEqual(world.file.read_bytes(), before)
        self.assertEqual([item.name for item in world.file.parent.iterdir()], [".env"])

    def test_override_is_named_without_showing_any_key(self):
        checkout = self.home / "checkout"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text("[project]\n")
        (checkout / ".env").write_text(f"TYPESAFE_API_KEY={OTHER_KEY}\n")
        for label, environment, root in (("environment variable", {"TYPESAFE_API_KEY": OTHER_KEY}, None),
                                         (str(checkout / ".env"), {}, checkout)):
            with self.subTest(label=label):
                world = self.world(checkout=root)
                self.saved(world, f"TYPESAFE_API_KEY={KEY}\n")
                status, text = world.run("setup", environment=environment)
                self.assertEqual(status, 0, text)
                self.assertIn(label, text)
                self.assertIn("is used instead of the one saved", text)
                self.assertNoKey(text)

                # Saving under a rejected override must not claim the Mac is ready.
                world = self.world(checkout=root)
                world.file.unlink()
                world.keys, world.answers, world.responses = [KEY], ["y"], [ProviderFailure(401), None]
                status, text = world.run("setup", environment=environment)
                self.assertEqual(status, 1, text)
                self.assertIn("Remove the old key from", text)
                self.assertIn("is used instead of the one saved", text)
                self.assertNoKey(text)

    def test_check_changes_nothing(self):
        for key, granted, cached, expected in ((False, False, False, 1), (True, True, True, 0)):
            with self.subTest(key=key):
                world = self.world(tty=False, granted=granted, cached=cached)
                if key:
                    self.saved(world, f"TYPESAFE_API_KEY={KEY}\n")
                before = sorted((str(path), path.stat().st_mtime_ns) for path in self.home.rglob("*"))
                status, text = world.run("setup", "--check")
                self.assertEqual(status, expected, text)
                self.assertEqual(sorted((str(path), path.stat().st_mtime_ns) for path in self.home.rglob("*")), before)
                self.assertEqual((world.tested, world.events, world.asked, world.download.call_count), ([], [], [], 0))
                self.assertEqual(text.count("[x]"), 5 if key else 0)
                self.assertNotIn("You're ready", text)  # an untested key is not proof
                self.assertNoKey(text)
        for argv in (["--check"], ["open", "Safari", "--check"], ["--listen", "--check"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.world().run(*argv)

    def test_ctrl_c_and_eof_stop_cleanly_at_every_question(self):
        for error in (KeyboardInterrupt(), EOFError()):
            for stage in ("key", "untested", "download"):
                with self.subTest(error=type(error).__name__, stage=stage), tempfile.TemporaryDirectory() as home:
                    world = World(home, cached=False)
                    world.keys = [error] if stage == "key" else [KEY]
                    world.answers = [error]
                    world.responses = [ProviderFailure()] if stage == "untested" else []
                    status, text = world.run("setup")
                    self.assertEqual(status, 1)
                    self.assertIn("Setup stopped", text)
                    self.assertEqual(world.file.exists(), stage == "download", "finished steps are kept, unfinished ones aren't")
                    self.assertNoKey(text)

    def test_without_a_terminal_nothing_hangs(self):
        world = self.world(tty=False)
        status, text = world.run("setup")
        self.assertEqual(status, 1)
        self.assertIn("Open Terminal and run `jvpilot setup`", text)
        for argv in ([], ["--listen"]):
            model = Mock(side_effect=AssertionError("the speech model must not load"))
            with patch("app.speech_model.load_speech_model", model):
                status, text = world.run(*argv)
            self.assertEqual(status, 1)
            self.assertIn("no TypeSafe key", text)
        self.assertEqual((world.asked, world.events), ([], []))

    def test_key_entry_refuses_a_terminal_that_would_echo_it(self):
        def echoing(prompt):
            import warnings
            warnings.warn("cannot hide", getpass.GetPassWarning)
            return KEY

        world = self.world()
        world.hidden = echoing
        status, text = world.run("setup")
        self.assertEqual(status, 1)
        self.assertIn("can't hide", text)
        self.assertFalse(world.file.exists())

    def test_permissions_open_the_right_pane_and_name_the_app(self):
        world = self.world(granted=False)
        self.saved(world, f"TYPESAFE_API_KEY={KEY}\n")
        status, text = world.run("setup")
        self.assertEqual(status, 1)
        panes = [event.partition("?")[2] for event in world.events if "?" in event]
        self.assertEqual(panes, ["Privacy_Accessibility", "Privacy_ListenEvent"])
        self.assertEqual([event for event in world.events if "?" not in event],
                         ["accessibility prompt", "microphone", "monitoring prompt"])
        self.assertIn("only silence came back", text)  # silence is reported as unknown, not as success
        self.assertIn("quit and reopen Terminal, then run `jvpilot setup` again", text)
        self.assertNotIn("You're ready", text)

        world = self.world()
        world.granted["accessibility"] = False
        world.ask_macos = lambda *_: world.granted.update(accessibility=True)
        status, text = world.run("setup")
        self.assertEqual(status, 0, text)  # the switch flipping during the wait finishes the step

        world = self.world()
        world.granted["microphone"], world.heard = False, True
        status, text = world.run("setup")
        self.assertEqual(status, 0, text)  # real audio proves access even when macOS's answer is unclear

    def test_denied_microphone_opens_settings_without_recording(self):
        world = self.world()
        self.saved(world, f"TYPESAFE_API_KEY={KEY}\n")
        hear = Mock()
        real = setup._microphone_step

        def denied(say, app):
            with patch.object(setup, "_microphone_access", return_value=2), patch.object(setup, "_hear", hear):
                return real(say, app)

        with patch.object(setup, "_microphone_step", denied):
            status, _ = world.run("setup")
        self.assertEqual(status, 1)
        hear.assert_not_called()
        self.assertTrue(world.events[-1].endswith("Privacy_Microphone"))

    def test_permission_wait_is_bounded_to_two_minutes(self):
        clock = iter([0, 60, 119, 121])
        with patch.object(setup, "monotonic", lambda: next(clock)), \
             patch.object(setup.select, "select", return_value=([], [], [])) as waits:
            self.assertFalse(setup._wait(lambda: False))
        self.assertEqual(waits.call_count, 2)

    def test_model_failure_or_refusal_keeps_the_key(self):
        for answer, failure in (("n", None), ("y", RuntimeError("network"))):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as home:
                world = World(home, cached=False)
                world.keys, world.answers = [KEY], [answer]
                if failure:
                    world.download.side_effect = failure
                status, text = world.run("setup")
                self.assertEqual(status, 1)
                self.assertEqual(world.download.call_count, int(failure is not None))
                self.assertIn("Download the speech model", text)
                self.assertTrue(world.file.exists())

    def test_model_step_uses_the_loaders_pin_cache_and_never_loads_it(self):
        from app.speech_model import DEFAULT_MODEL, DEFAULT_REVISION
        with patch("mlx_audio.utils.snapshot_download") as snapshot, patch("mlx_audio.stt.load") as load:
            self.assertTrue(setup._model_cached())
            snapshot.return_value = "/fake"
            setup._download_model()
            load.assert_not_called()
        check, download = snapshot.call_args_list
        for call in (check, download):
            self.assertEqual((call.args[0], call.kwargs["revision"]), (DEFAULT_MODEL, DEFAULT_REVISION))
        self.assertTrue(check.kwargs["local_files_only"])
        self.assertEqual(check.kwargs["allow_patterns"], download.kwargs["allow_patterns"])
        with patch("mlx_audio.utils.snapshot_download", side_effect=OSError("incomplete")):
            self.assertFalse(setup._model_cached())

    def test_only_the_exact_word_is_setup(self):
        report = self.home / "report.json"
        for goal in (["setup", "my", "desk"], ["setup my desk"], ["Setup"], ["set", "up"], ["/setup", "now"]):
            with self.subTest(goal=goal), patch("app.setup.run_setup") as run:
                desktop, client = FakeDesktop(), FakeJev(operation="UNSUPPORTED", target="none")
                main([*goal, "--report", str(report)], desktop=desktop, client=client, output=io.StringIO())
                run.assert_not_called()
                self.assertEqual(json.loads(report.read_text())["goal"], " ".join(goal))
        for goal in ("setup", "/setup"):
            with self.subTest(goal=goal), patch("app.setup.run_setup", return_value=0) as run:
                desktop, client = FakeDesktop(), FakeJev()
                self.assertEqual(main([goal], desktop=desktop, client=client, output=io.StringIO()), 0)
                run.assert_called_once()
                self.assertEqual((client.calls, desktop.effects, desktop.observations), (0, 0, 0))

    def test_listen_offers_setup_before_the_speech_model_loads(self):
        order = []
        world = self.world()
        world.answers = ["n"]
        model = Mock(side_effect=lambda: order.append("model"))
        with patch("app.speech_model.load_speech_model", model):
            status, text = world.run("--listen", "--no-status")
        self.assertEqual((status, order), (1, []))
        self.assertIn("Run `jvpilot setup` when you're ready", text)

        world.answers, world.keys = [""], [KEY]
        with patch("app.cli._run_voice", side_effect=lambda *_, **__: order.append("listen") or 0):
            status, text = world.run("--listen", "--no-status")
        self.assertEqual((status, order), (0, ["listen"]), text)
        self.assertEqual(world.file.read_text(), f"TYPESAFE_API_KEY={KEY}\n")
        # With a key saved, listening starts without any question.
        with patch("app.cli._run_voice", return_value=0) as voice:
            self.assertEqual(world.run("--listen")[0], 0)
        voice.assert_called_once()

    def test_bare_command_offers_setup_only_without_a_key(self):
        world = self.world()
        world.answers, world.keys = ["y"], [KEY]
        self.assertEqual(world.run()[0], 0)
        with self.assertRaises(SystemExit):  # unchanged: a goal is still required
            world.run()

    def test_transcribe_only_and_injected_clients_need_no_key(self):
        with patch("app.cli._run_voice", return_value=0) as voice:
            self.assertEqual(self.world(tty=False).run("--transcribe-only")[0], 0)
            self.assertEqual(self.world(tty=False).run("--listen", "--transcribe-only")[0], 0)
            self.assertEqual(self.world(tty=False).run("--listen", client=FakeJev())[0], 0)
        self.assertEqual(voice.call_count, 3)
        report = self.home / "voice.json"
        status, text = self.world(tty=False).run(
            "--listen", "--always-on", "--silence-ms", "200", "--dry-run", "--report", str(report), client=FakeJev(),
            desktop=FakeDesktop(), speech_model=FakeSpeechModel(), audio_source_factory=FakeMicrophone)
        self.assertEqual(status, 0, text)

    def test_runtime_rejection_names_the_location_and_setup(self):
        world = self.world()
        self.saved(world, f"TYPESAFE_API_KEY={KEY}\n")
        with patch.dict(os.environ, {}, clear=True), patch("app.config.Path.home", return_value=self.home), \
             patch("app.config.repository_root", return_value=self.home / "none"):
            self.assertEqual(load_api_key(), KEY)
            self.assertEqual(api_key_locations(), [str(world.file)])
            for status in (401, 403):
                client = Mock(system_one=Mock(side_effect=ProviderFailure(status)))
                report = run_goal("Switch to Terminal", FakeDesktop(), client=client)
                self.assertEqual(report["outcome"], "failed")
                self.assertIn(str(world.file), report["reason"])
                self.assertIn("jvpilot setup", report["reason"])
                self.assertNoKey(json.dumps(report))
            with patch.dict(os.environ, {"TYPESAFE_API_KEY": OTHER_KEY}):
                error = _provider_error(ProviderFailure(401))
                self.assertIsInstance(error, JevCallError)
                self.assertIn("environment variable", str(error))
                self.assertNoKey(str(error))
            self.assertNotIn("setup", str(_provider_error(ProviderFailure(500))))


if __name__ == "__main__":
    unittest.main()

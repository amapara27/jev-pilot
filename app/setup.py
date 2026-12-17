"""Guide a new user through the key, macOS permissions and the speech model; safe to rerun."""

from __future__ import annotations

from functools import partial
import getpass
import os
from pathlib import Path
import re
import select
import subprocess
import sys
from time import monotonic, sleep
from typing import Callable, TextIO
import warnings

import ApplicationServices as AX
from AppKit import NSWorkspace
from Foundation import NSBundle, NSClassFromString
import Quartz
from typesafe_sdk import Choice, RetryPolicy, TypeSafeClient, TypeSafeError

from .config import user_data_directory, KEY_NAME, ConfigurationError, api_key_locations, load_api_key, save_api_key, user_key_file
from .speech_model import DEFAULT_MODEL, DEFAULT_REVISION
from .speech_runtime import AudioInputError, SoundDeviceAudioSource


PERMISSION_WAIT_SECONDS = 120
REOPEN = "If it's already on, quit and reopen {app}, then run `jvpilot setup` again."


def run_setup(output: TextIO = sys.stdout, *, check: bool = False) -> int:
    """Run each unfinished step, or with check only report what is ready."""

    say = partial(print, file=output, flush=True)
    if not check and not sys.stdin.isatty():
        say("Setup asks questions, so it needs a terminal. Open Terminal and run `jvpilot setup`.")
        say(f"Without one, put your key in the {KEY_NAME} environment variable or {user_key_file()}.")
        say("To see what's ready: jvpilot setup --check")
        return 1
    app = _host_app()
    try:
        if check:
            left = _check(say, app)
        else:
            directory = user_data_directory()
            if directory.is_symlink():
                raise ConfigurationError("Use a private directory for Jev Pilot settings.")
            if directory.exists():
                directory.chmod(0o700)
            say("Setting up Jev Pilot. Finished steps are skipped, and Control-C stops at any time.")
            # A list, not `or`: one unfinished step must not stop the later ones.
            left = [item for item in (
                _key_step(say), _accessibility_step(say, app), _microphone_step(say, app),
                _input_monitoring_step(say, app), _model_step(say),
            ) if item]
    except (KeyboardInterrupt, EOFError):
        say("\nSetup stopped. Finished steps are kept; run `jvpilot setup` to continue.")
        return 1
    except (ConfigurationError, OSError) as error:
        say(f"\nSetup could not continue: {error}")
        return 1
    if left:
        say("\nStill to do:")
        for item in left:
            say(f"  - {item}")
        say("Run `jvpilot setup` " + ("to finish." if check else "again when you're ready to finish."))
        return 1
    say("\nEverything is in place, but --check doesn't test the key. Start with: jvpilot --listen" if check
        else "\nYou're ready. Start with: jvpilot --listen")
    return 0


def offer_setup(output: TextIO) -> int:
    """Replace a late missing-key failure with an offer to fix it now."""

    say = partial(print, file=output, flush=True)
    if not sys.stdin.isatty():
        say(f"Jev Pilot has no TypeSafe key yet and can't ask for one here. Open Terminal and run `jvpilot setup`, "
            f"or set {KEY_NAME} in the environment or {user_key_file()}.")
        return 1
    try:
        accepted = _yes(say, "Jev Pilot isn't set up yet (no TypeSafe key). Set it up now?")
    except (KeyboardInterrupt, EOFError):
        accepted = False
    if not accepted:
        say("\nOK. Run `jvpilot setup` when you're ready.")
        return 1
    return run_setup(output)


def _check(say, app: str) -> list[str]:
    """Report each step from local, read-only facts."""

    left = []

    def line(done: bool, name: str, detail: str, todo: str) -> None:
        say(f"[{'x' if done else ' '}] {name}: {detail}")
        if not done:
            left.append(todo)

    locations = api_key_locations()
    line(bool(locations), "TypeSafe key", f"found in {locations[0]} (not tested)" if locations else "not set", "Add your TypeSafe key.")
    if locations:
        _warn_override(say, locations)
    trusted = bool(AX.AXIsProcessTrusted())
    line(trusted, "Accessibility", "on" if trusted else "off", f"Turn on Accessibility for {app}.")
    access = _microphone_access()
    line(access == 3, "Microphone", {0: "not confirmed yet", 1: "blocked by this Mac's settings", 2: "off", 3: "on"}.get(access, "can't tell without opening it"),
         f"Allow the microphone for {app}.")
    monitoring = bool(Quartz.CGPreflightListenEventAccess())
    line(monitoring, "Input Monitoring", "on" if monitoring else "off", f"Turn on Input Monitoring for {app}.")
    cached = _model_cached()
    line(cached, "Speech model", "downloaded" if cached else "not downloaded", "Download the speech model.")
    return left


def _key_step(say) -> str | None:
    """Test the key in use; otherwise ask for one and test it before saving."""

    say("\n1. TypeSafe key")
    user_file = str(user_key_file())
    locations = api_key_locations()
    if locations:
        say(f"Found a key in {locations[0]}. Testing it...")
        result, message = check_key(load_api_key())
        say("The key works." if result == "works" else message)
        _warn_override(say, locations)
        if result == "works":
            return None
        unfinished = (f"Fix the TypeSafe key in {locations[0]}: TypeSafe rejected it." if result == "rejected"
                      else f"Test the TypeSafe key in {locations[0]}: it couldn't be checked.")
        question = f"Replace the key saved in {user_file}?" if user_file in locations else f"Save a new key in {user_file}?"
        if not _yes(say, question, default=result == "rejected" and locations[0] == user_file):
            return unfinished
    else:
        say("You need a key from your TypeSafe account. Nothing shows while you paste it.")

    while True:
        key = _hidden_key(say)
        if not key:
            return unfinished if locations else "Add your TypeSafe key."
        if not plausible_key(key):
            say("That doesn't look like a key. Copy just the key, with no spaces or quotes, and paste it again.")
            continue
        result, message = check_key(key)
        while result == "unchecked":
            say(message)
            if not _yes(say, "Try again?"):
                break
            result, message = check_key(key)
        if result == "rejected":
            say(message + " Check it and paste it again.")
            continue
        if result == "unchecked" and not _yes(say, "Save it without testing it?", default=False):
            return unfinished if locations else "Add your TypeSafe key."
        break
    save_api_key(key)
    say(f"{'The key works. Saved' if result == 'works' else 'Saved, but NOT TESTED,'} in {user_file}.")
    locations = api_key_locations()
    _warn_override(say, locations)
    if locations[0] != user_file:
        return f"Remove the old key from {locations[0]} so the saved one is used."
    return None if result == "works" else "Test the saved TypeSafe key: it couldn't be checked."


def _warn_override(say, locations: list[str]) -> None:
    """Explain why a saved key isn't the one in use."""

    if str(user_key_file()) in locations[1:]:
        say(f"Note: the key in {locations[0]} is used instead of the one saved in {user_key_file()}.")


def plausible_key(key: str) -> bool:
    """Catch bad pastes, and characters a .env value would change, before any request."""

    return not key.startswith(KEY_NAME) and bool(re.fullmatch(r"[!-~]{8,512}", key)) and not set(key) & set("\"'`#$\\")


def check_key(key: str) -> tuple[str, str]:
    """Send one tiny request; return works, rejected or unchecked plus a safe message."""

    rejected = "rejected", "TypeSafe rejected this key."
    try:
        client = TypeSafeClient(api_key=key, retry=RetryPolicy(max_retries=1, timeout=10), timeout=5)
    except TypeSafeError:
        return rejected
    try:
        with client as open_client:
            open_client.system_one({"check": "setup"}, {"ready": Choice(instructions="Choose yes.", criteria={"yes": None, "no": None})},
                                   model="jev-latest")
    except TypeSafeError as error:
        # Provider error text may quote the request, so only the status number is shown.
        status = getattr(error, "status", None)
        if status in {401, 403}:
            return rejected
        if status is not None:
            return "unchecked", f"TypeSafe couldn't check this key right now (HTTP {status})."
        return "unchecked", "Couldn't reach TypeSafe, check your internet."
    except Exception as error:
        return "unchecked", f"Couldn't check this key with TypeSafe ({type(error).__name__})."
    return "works", ""


def _accessibility_step(say, app: str) -> str | None:
    """Ask macOS for Accessibility and wait for the switch."""

    say("\n2. Accessibility (lets Jev Pilot read and control apps)")
    if AX.AXIsProcessTrusted():
        say("Already on.")
        return None
    AX.AXIsProcessTrustedWithOptions({AX.kAXTrustedCheckOptionPrompt: True})
    return _wait_for_switch(say, app, "Accessibility", "Privacy_Accessibility", AX.AXIsProcessTrusted)


def _microphone_step(say, app: str) -> str | None:
    """Open the microphone once so macOS asks; denied access can look like plain silence."""

    say("\n3. Microphone (your speech stays on this Mac)")
    access = _microphone_access()
    if access == 3:
        say("Already allowed.")
        return None
    if access not in {1, 2}:
        say(f"macOS may ask to let {app} use the microphone. Click Allow, then say a word or two.")
        try:
            heard = _hear()
        except AudioInputError as error:
            say(str(error))
            return f"Check the microphone, and that {app} is allowed to use it."
        access = _microphone_access()
        if access == 0 and not heard:
            say("Waiting for your answer (press Enter to move on)...")
            _wait(lambda: _microphone_access() != 0)
            access = _microphone_access()
        if access == 3 or heard and access not in {1, 2}:
            say("Allowed.")
            return None
        if access not in {1, 2}:
            say("The microphone opened but only silence came back, so this can't tell whether macOS allowed it.")
            return "Make sure the microphone works: run `jvpilot --transcribe-only` and say something."
    return _wait_for_switch(say, app, "Microphone", "Privacy_Microphone", lambda: _microphone_access() == 3)


def _input_monitoring_step(say, app: str) -> str | None:
    """Ask for the permission that lets Right Option work as the talk key."""

    say("\n4. Input Monitoring (lets Right Option work as the talk key)")
    if Quartz.CGPreflightListenEventAccess():
        say("Already on.")
        return None
    Quartz.CGRequestListenEventAccess()
    return _wait_for_switch(say, app, "Input Monitoring", "Privacy_ListenEvent", Quartz.CGPreflightListenEventAccess)


def _model_step(say) -> str | None:
    """Download now so the first spoken command doesn't wait."""

    say("\n5. Speech model (turns speech into text on this Mac)")
    if _model_cached():
        say("Already downloaded.")
        return None
    if not _yes(say, "Download it now? It's about 700 MB and can take several minutes."):
        say("OK. It downloads the first time you listen.")
        return "Download the speech model (or let the first `jvpilot --listen` do it)."
    try:
        _download_model()
    except Exception as error:
        say(f"The download didn't finish ({type(error).__name__}). Your other steps are saved.")
        return "Download the speech model."
    say("Downloaded.")
    return None


def _model_cached() -> bool:
    """Look only on disk, with the file patterns the loader itself requests."""

    try:
        from mlx_audio.utils import DEFAULT_ALLOW_PATTERNS, snapshot_download
        snapshot_download(DEFAULT_MODEL, revision=DEFAULT_REVISION, allow_patterns=DEFAULT_ALLOW_PATTERNS, local_files_only=True)
        return True
    except Exception:
        return False


def _download_model() -> None:
    """Use the loader's own download step, which never puts the model in memory."""

    from mlx_audio.utils import get_model_path
    get_model_path(DEFAULT_MODEL, revision=DEFAULT_REVISION)


def _microphone_access() -> int | None:
    """Read macOS's answer without opening the device: 0 not asked, 1 restricted, 2 denied, 3 allowed."""

    try:
        NSBundle.bundleWithPath_("/System/Library/Frameworks/AVFoundation.framework").load()
        return int(NSClassFromString("AVCaptureDevice").authorizationStatusForMediaType_("soun"))
    except Exception:
        return None


def _hear() -> bool:
    """Open the microphone for a second; any nonzero sample proves real audio."""

    heard = []
    source = SoundDeviceAudioSource(16_000, lambda samples: heard.append(bool(samples.any())))
    try:
        source.start()
        sleep(1)
    finally:
        source.stop()
    return any(heard)


def _host_app() -> str:
    """Name the app macOS lists in Privacy settings: the one hosting this shell."""

    # macOS sets this for launched apps and their shells; TERM_PROGRAM is wrong inside tmux and editor forks.
    bundle = os.environ.get("__CFBundleIdentifier")
    url = NSWorkspace.sharedWorkspace().URLForApplicationWithBundleIdentifier_(bundle) if bundle else None
    return Path(str(url.path())).stem if url else "your terminal app (such as Terminal)"


def _wait_for_switch(say, app: str, name: str, pane: str, ready: Callable[[], object]) -> str | None:
    """Open the right settings pane and wait up to two minutes."""

    say(f"Opening System Settings > Privacy & Security > {name}. Switch on {app}.")
    subprocess.run(["/usr/bin/open", f"x-apple.systempreferences:com.apple.preference.security?{pane}"], check=False)
    say("Waiting up to 2 minutes (press Enter to move on)...")
    if _wait(ready):
        say("Done.")
        return None
    say(REOPEN.format(app=app))
    return f"Turn on {name} for {app}. {REOPEN.format(app=app)}"


def _wait(ready: Callable[[], object]) -> bool:
    """Poll until ready, two minutes pass, or Enter is pressed."""

    deadline = monotonic() + PERMISSION_WAIT_SECONDS
    while not ready():
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        if select.select([sys.stdin], [], [], min(1, remaining))[0]:
            sys.stdin.readline()
            return bool(ready())
    return True


def _hidden_key(say) -> str:
    """Read the key without echo, refusing terminals that can't hide it."""

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("Paste your key and press Enter (or just Enter to skip): ").strip()
        except getpass.GetPassWarning:
            say("This terminal can't hide what you type, so setup won't ask for the key here.")
            return ""


def _yes(say, question: str, *, default: bool = True) -> bool:
    """Ask a yes/no question where Enter takes the capitalized answer."""

    say(f"{question} [{'Y/n' if default else 'y/N'}] ", end="")
    answer = input().strip().casefold()
    return default if not answer else answer in {"y", "yes"}

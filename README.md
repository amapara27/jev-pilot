# Jev Pilot

<p align="center">
  <img src="https://raw.githubusercontent.com/amapara27/jev-pilot/main/docs/assets/jev-pilot.webp" alt="Jev Pilot logo with a voice waveform and cursor inside a terminal window" width="720">
</p>

Control your Mac with spoken commands. Jev Pilot listens through your microphone, transcribes speech locally, asks Jev to choose a grounded action, and checks the result before continuing.

It works with what's on screen, not a fixed list of apps: say what you want, and Jev picks from the buttons, menus, boxes and fields the front window actually shows. Start listening in Terminal, speak commands in the apps you want to control, and keep talking while the session remains open.

## What you can do

- Open or switch to installed apps, including familiar names such as Chrome and VS Code.
- Visit websites and search Google or YouTube, including in a named browser.
- Dictate into the focused text field and explicitly ask to press Enter.
- Create a note in Apple Notes or a document in TextEdit, then dictate its contents.
- Copy, cut, paste, undo, and redo in text fields.
- Delete the word before the caret, insert a new paragraph, and select all text.
- Click uniquely named native buttons and Safari links and buttons.
- Open, switch, and close tabs in Safari, Chrome and Helium; go back or forward; reload; zoom in, out, or reset.
- Scroll up or down, or jump to the top or bottom of a page.
- Search in Finder and scroll Finder's file list.
- Enter full screen or minimize the current window or a named running app.
- Press buttons, tick boxes, pick menu items, move sliders and clear fields in most apps by describing them: “pause the video”, “check the remember me box”, “sort by date modified”.
- Find text on a page and scroll to it, and copy text, links or page addresses from one app into another.
- Follow up on the last command: “do that again”, “no, the second one”, “the next one”, “undo that”.
- Ask Claude or Codex something, and place windows side by side.
- Stop one command midway and keep listening, or run many commands in one session.

### Desktop agents and window layout

Open the intended chat in Claude or Codex before you start.

| Say | What happens |
|---|---|
| “Ask Claude to explain this function” | Types “explain this function” in the current chat and asks before sending. |
| “Switch to Codex and type review the tests” | Leaves the prompt in the message box as a draft. |
| “Switch to Codex, type review the tests, and send” | Checks the prompt and asks before pressing Enter. |
| “Click Allow” | Looks for a unique button in the front window and asks before granting permission. |
| “Put Claude on the left and Codex on the right” | Places the two running apps on the primary display, one at a time. |
| “Put this window on the left” | Uses the left half of the current display. |
| “Move this to my other monitor” | Centers the window on the other display when two displays are connected. |

Agent prompts need a single recognizable, empty message box. Say the full button label for agent clicks. Jev Pilot uses the current conversation and includes the spoken prompt in the request to Jev. Check the conversation and text before approving. Denying a send leaves the draft in place. After Enter, Jev Pilot checks that the same box cleared. This cannot confirm delivery to the service. If the result is unclear, check the chat before trying again.

Window placement requires a movable, resizable window outside full screen. If a later step fails, earlier changes stay in place.

More complex workflows can stop when Jev Pilot cannot find or verify a required control.

## Install

You need an Apple Silicon Mac, [uv](https://docs.astral.sh/uv/getting-started/installation/), and a TypeSafe account with a Jev API key. Internet access is needed for Jev decisions and the initial speech-model download. Speech transcription runs locally after the model is cached.

Install it from PyPI with:

```sh
uv tool install --python 3.12 jvpilot
uv tool update-shell
```

Restart Terminal if needed for the `jvpilot` command to appear on your PATH. To install from a source checkout, see [Local development](#local-development).

Then run:

```sh
jvpilot setup
```

Setup asks for your TypeSafe key (hidden while you paste it) and tests it with one small request before saving, helps you turn on each macOS permission, and offers to download the speech model. It skips whatever is already done, so you can run it again at any time, for example to replace a key TypeSafe rejects or after a permission change makes you reopen Terminal. `jvpilot setup --check` shows what's ready without changing anything.

When it says you're ready, go to [Start and stop listening](#start-and-stop-listening).

### Set up by hand instead

If you skip the model download in setup, the first listening run downloads the Nemotron speech model automatically. This can take several minutes. Later runs reuse the cached model.

Create the configuration directory:

```sh
mkdir -p "$HOME/Library/Application Support/Jev Pilot"
```

Create `~/Library/Application Support/Jev Pilot/.env` with your key:

```text
TYPESAFE_API_KEY=your_key_here
```

Keep this file private. You can also set `TYPESAFE_API_KEY` in your shell. The environment variable takes precedence, followed by a source checkout's `.env`, then the user configuration file above. Installed use does not load `.env` files from the current directory or `site-packages`.

#### Grant macOS permissions

Allow **Microphone** access for the Terminal/Python host macOS identifies when you first listen. If access was denied, check **System Settings → Privacy & Security → Microphone**.

Desktop controls also need **Accessibility** access. Request it with:

```sh
jvpilot --request-accessibility
```

Enable the identified host under **System Settings → Privacy & Security → Accessibility**. Restart that host if needed, then rerun the command until it reports `accessibility_trusted: true`. Opening or switching apps alone does not require Accessibility; most other controls do.

The first Finder command asks once to let the host **control Finder** (Automation). Jev Pilot only asks Finder which folder its front window shows, so undo can rename a file back or remove a new empty folder. If you decline, Finder commands still work but can't be undone.

## Start and stop listening

In Terminal, start a session with:

```sh
jvpilot --listen --auto-approve-basic
```

This skips routine confidence prompts for app opening/switching, website navigation, and supported site searches. Other approvals and safety checks stay active. Run `jvpilot --listen` to keep those routine prompts too.

To skip routine confidence prompts for other supported commands as well, use:

```sh
jvpilot --listen --yes
```

Approval is only asked for higher-risk actions, even with `--yes`:

- sharing selected text with an app or site,
- pressing Enter in Claude or Codex, including sending an agent prompt;
- a control whose label or link destination sends, commits, grants, removes or signs in or out, such as Send, Submit, Pay, Checkout, Allow, Accept, Add to cart, Uninstall, Don't Save, Share, Sign in or Sign out;
- a control you didn't name, and any web-page control you didn't name;
- any action Jev is unsure about (low confidence), except opening a Safari tab or closing a tab in Safari, Chrome or Helium.

Cutting text, pressing Enter outside Claude and Codex and closing tabs follow the usual confidence checks. Opening a Safari tab or closing a tab in Safari, Chrome or Helium never asks. A named click such as “click the ESPN video” is pressed without asking unless it matches the list above. A link's destination is checked on your Mac, so a harmless-looking “Next” link that goes to a logout page still asks. Safety blocks and result checks stay active. Password, payment, purchase and deletion requests, Terminal input, and opening apps, scripts, installers or aliases to them are refused.

Then:

1. Hold **Right Option** and say a command, such as **“open Safari.”**
2. Release Right Option to send it. An Option shortcut (Option plus another key) cancels that utterance.
3. Wait for **“Ready for the next command.”**
4. Hold the key again for the next command without restarting the listener.

Push-to-talk is the default, so the microphone only feeds commands while you hold the key. Enable **Input Monitoring** for your terminal under **System Settings → Privacy & Security → Input Monitoring** if prompted, then restart the terminal. To listen continuously and end each utterance after a short pause (about 650 ms) instead, add `--always-on`. `--stream-prefixes` needs `--always-on`. `--transcribe-only` listens continuously unless you add `--push-to-talk`.

`jvpilot --listen --draft` lets Jev start choosing an action during a pause. The listener waits for the exact final transcript and rechecks the target before acting. Use `--no-draft` to compare with decisions made after transcription.

A floating panel shows the transcript, action progress, result, and approval state without taking keyboard focus. Use `--no-status` for Terminal-only feedback.

When a prompt appears, click **Approve** or **Deny**, or answer `y/N` in Terminal. In push-to-talk mode you can also start a fresh **Right Option** hold and say **“yes”** or **“no.”** Earlier holds, other speech and answers spoken in always-on mode cannot approve an action. With `--no-status` and no Terminal to ask, the action is denied. After a command fails or is declined, the listener stays active; speak a fresh command after the result. Queued follow-up commands behind a failure are discarded. If five commands are already waiting, a new one is refused (“Busy, say it again”) and listening continues.

Stop by saying **“stop listening,” “stop pilot,”** or **“quit pilot.”** You can also press **Control-C** in Terminal. Stopping cancels pending work before its next action; it cannot undo an action already sent. Run the start command again for a new session.

To stop only the command in progress, say **“stop”**, click **Stop** on the panel, or just use the mouse or keyboard yourself. Jev Pilot sends nothing further, tells you what it had already done, and keeps listening.

## Example commands

| What you want | Say |
|---|---|
| Open an installed app | “open Cursor” · “open Notes” · “open Music” |
| Switch apps | “switch to Chrome” · “switch to Finder” |
| Visit a website | “go to YouTube” · “go to stripe dot com” |
| Choose a browser | “open example.com in Chrome” |
| Search Google | “google best ramen near me” |
| Search YouTube | “search for Messi soccer videos on YouTube” · “in YouTube, search for lofi hip hop” |
| Search in a named browser | “search YouTube for lofi hip hop in Safari” |
| Dictate into the focused field | “type hello world” |
| Dictate, then press Enter | “type hello world and hit enter” |
| Create and fill a note | “create a new note in Notes and type hello world” |
| Create and fill a document | “create a new document in TextEdit and type hello world” |
| Select text | “select all” |
| Edit text by voice | “delete the last word” · “new paragraph” |
| Click in Safari, Chrome or Helium | “click Downloads” · “click login” |
| Search a site | “search GitHub for MLX” · “search Reddit for mechanical keyboards” · “find Flask on PyPI” |
| Use a control in any app | “pause the video” · “skip ahead ten seconds” · “pick Canada from the country menu” · “make this bold” · “switch to list view” · “turn on do not disturb” |
| Find on a page | “find the refund policy” · “scroll until you see pricing” · “find the sign up button and click it” |
| Choose a result | “open the second result” |
| Fill a field | “type hello in the Email field” |
| Choose by number | “show numbers” followed by “click 14” or “type hello in 4” · “hide numbers” |
| Work with selected text | “search Google for this error” · “copy this into a new note” · “ask Claude to explain this selection” |
| Teach a pronunciation | “learn Code X means Codex” |
| Switch by title | “switch to the Jev Pilot window in VS Code” · “open the authentication conversation in Codex” |
| Edit a sentence | “replace Tuesday with Wednesday” · “select the last sentence” |
| Get local suggestions | “what can I say here?” |
| Edit with the clipboard | “copy” · “cut” · “paste” |
| Copy between apps | “copy this and paste it in TextEdit” · “copy the refund policy paragraph into my note” · “copy the link to the first result” |
| Undo or redo | “undo” · “redo” (the single word works in the app in front until Jev Pilot has done something to undo) |
| Follow up | “do that again” · “no, the second one” · “no, I meant Pricing” · “the next one” · “undo that” · “take that back” |
| Browser tabs | “open a new tab” · “go to the next tab” · “go to the previous tab” · “switch to the GitHub tab” · “close this tab” |
| Browser history | “go back” · “go forward” · “reload the page” |
| Zoom a page | “zoom in” · “zoom out” · “reset zoom” |
| Scroll | “scroll down” · “scroll up a lot” · “scroll to the top” · “scroll to the bottom” |
| Search in Finder | “search Finder for invoices” |
| Enter full screen | “maximize this window” · “maximize Safari” |
| Minimize a window | “minimize this window” · “minimize Safari” |
| Stop one command | “stop” · “cancel” |
| Stop the session | “stop listening” |

Text commands need an editable field; select-all also needs existing text. Typing inserts at the caret or replaces selected text. “Maximize” means enter full screen. Use short, explicit requests and name the app for document workflows. If a command is misheard, wait for its result, then say “undo that” or speak a fresh instruction. Sent messages and committing presses such as Submit can't be undone.

“Delete the last word” removes the word immediately before a collapsed caret, including trailing spaces, while preserving text after it. It requires native text-replacement and selection support. “New paragraph” inserts two line breaks in a writable multiline editor. Replacement needs one exact match in the editor. Sentence selection uses punctuation and line breaks.

Search templates cover Google, YouTube, GitHub, MDN, PyPI, Maps, Amazon, Reddit and Wikipedia. Result numbers count accessible heading links in page order. Pages that use other layouts may return no match.

During a listening session, duplicate matches offer numbers when the Mac can locate them. Say “show numbers” to label up to 99 visible controls, including unnamed buttons. Pick a number within a minute. A changed target or page invalidates the choice. Use the status panel for onscreen badges.

Pronunciations are stored in macOS preferences and apply to command targets. After teaching “Code X,” saying “switch to Code X, type Code X” still writes “Code X.” If the speech model joins “open” to a name, Pilot checks for a unique installed app using your learned pronunciations too. If it hears an unknown word such as “Cod” for “cut,” it asks you to repeat the command.

Window switching requires a running app and a readable window title. Conversation switching depends on the chat sidebar exposing its titles and selection or an observable title change.

## How it works

<p align="center">
  <img src="https://raw.githubusercontent.com/amapara27/jev-pilot/main/docs/assets/how-it-works.svg" alt="How Jev Pilot works: you speak, speech is transcribed on your Mac, Jev Pilot looks at the screen, Jev picks an action, a safety check runs, the action happens in the app, and the result is checked before looping back for more steps or getting ready for the next command." width="820">
</p>

1. **Listen:** your speech is turned into text locally. Releasing Right Option marks the end of a command (or a pause, with `--always-on`).
2. **Look:** Jev Pilot reads what's on screen through macOS Accessibility, the same interface screen readers use. It sees the open apps, text fields, menus and scrollable areas.
3. **Decide:** Jev receives your command and a short list of the actions currently possible, then picks one. It can only choose from that list.
4. **Check and act:** local safety rules can block the action or ask for your approval. Jev Pilot then performs the action and confirms that the app actually changed before taking another step.

Common commands (opening apps, typing, tabs, scrolling, site searches) take a fast path with exact checks. Anything else goes to a general loop that offers Jev every control in the front window and its menu bar, up to six steps per command. Finding text and copying between apps happen on your Mac without asking Jev.

Nothing is retried blindly. If a result can't be confirmed, Jev Pilot stops and tells you. For module-level detail, see [the architecture guide](docs/ARCHITECTURE.md).

## Speed

From the end of a command (releasing Right Option) to the action happening in the app took a median of 0.71 seconds (90th percentile 1.0 s) across 44 test commands on an Apple Silicon Mac in December 2026. Jev's decision is about 0.1 seconds of that; the rest is reading the screen, acting, and confirming the result. The status panel shows **Thinking** while Jev decides.

Jev Pilot keeps its connection to TypeSafe open between commands, so a follow-up within about 30 seconds skips setting up a new connection. In testing this cut a Jev request from 144 ms to 92 ms (median), and the Jev step in the full voice test from 145 ms to 107 ms. With `--draft`, a partial transcript that turns out wrong no longer delays the final request.

## Cost

Jev Pilot itself is free, and speech transcription on your Mac costs nothing. The only cost is TypeSafe's charge for Jev decisions, which is based on input tokens (the text sent to Jev).

In a 31-command test session, each command made 2–4 Jev calls and used about 9,800 input tokens on average. Simple commands such as "Open Notes" used about 8,000, and two-step commands such as "create a new document in TextEdit and type…" used about 18,500. At TypeSafe's listed rate of about $0.042 per million input tokens, with output tokens free, that works out to:

| Usage | Approximate Jev cost |
| --- | --- |
| One command | $0.0004 (about 2,400 commands per dollar) |
| 100 commands a day | $1.25 a month |
| 500 commands a day | $6 a month |

For comparison, paid plans for HeyClicky, a subscription desktop assistant, cost $20–100 a month as of November 2026. Those plans include features Jev Pilot doesn't have, such as answering questions about your screen. TypeSafe's rates can change, so check your TypeSafe account for current pricing. Each session report records the input and output tokens for every Jev call, so you can check your own usage.

## Limits and privacy

Menus must expose supported English labels. Web clicks scan up to 2,048 elements within three seconds. An incomplete scan can still prevent a named click. Tab commands (new, close, next, previous and named) are tested in Safari, Chrome and Helium. History, reload and zoom controls are tested in Safari; other browsers vary. Quitting apps, creating Terminal windows, submitting Terminal commands, and choosing a Music playlist are not supported. Secure, read-only, or unreadable text fields cannot be edited. Apps that draw their own controls without exposing them to Accessibility, such as many games, can't be controlled.

An `unsupported` result means no suitable action was available. An `unverified` result means an action may have happened, but Jev Pilot could not confirm it. Check the app before repeating a command, especially note creation or typing.

Speech is transcribed on your Mac, and Jev Pilot takes no screenshots. Each Jev request sends TypeSafe your command text, the apps it could use and the labels of controls in the front window (only word-matching labels for click commands). Found and copied text, link destinations, file paths and clipboard contents stay on your Mac. Session reports saved on your Mac contain transcripts and dictated text.

**Do not speak passwords, API keys, access tokens, or other credentials.** Spoken commands are sent to TypeSafe and saved in local session reports, and they are not redacted. See [Privacy](docs/PRIVACY.md) for exactly what is sent, saved and why each permission is needed.

## Troubleshooting

- **Something isn't set up:** run `jvpilot setup --check`, then `jvpilot setup` to fix what it lists.
- **Check speech without desktop actions:** run `jvpilot --transcribe-only`, speak a few phrases, then press Control-C. This does not call Jev or require an API key or Accessibility access.
- **Commands split too early:** increase the pause, for example `jvpilot --listen --always-on --auto-approve-basic --silence-ms 900`. Lower it for faster turn-taking.
- **Quiet speech is missed:** lower `--speech-threshold` slightly from its default `0.012`; raise it if background noise triggers utterances.
- **Desktop controls are unavailable:** check Accessibility for the same Terminal/Python host used to listen. The app must expose the relevant control or editable field.
- **An app opens but a workflow stops:** check the result before trying again. Opening, creation, focus, and typing are separate steps.
- **A command reports `unverified`:** check the app before repeating it. Scrolling needs a scrollable area that macOS Accessibility exposes, and some apps don't expose one.
- **Share a failure:** the latest session report is saved after each command to `~/Library/Application Support/Jev Pilot/Reports/python-cli-last.json`. Use `--report .build/my-session.json` to choose another path. Remove private transcript or dictation content before sharing.

## Roadmap

- **A small local planner model (v1.5):** a model under 7B parameters, trained for this and running on your Mac, to plan longer and unusually worded requests. Jev and the safety checks would still choose and check every step.
- **Apple Shortcuts:** “run my Morning shortcut”.
- **Voice-played games:** chess move entry on sites such as Lichess, mental-math drills, and quizzes such as Wordle, by voice.

See [CHANGELOG.md](CHANGELOG.md) for what each release added.

## Local development

The runtime is the Python CLI in `app/`. From a source checkout, use uv to create a local environment and install the project in editable mode:

```sh
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e .
jvpilot --listen --auto-approve-basic
```

Jev Pilot's PyPI package and installed command are both named `jvpilot`; `python -m app` is also available. Package version and build settings live in `pyproject.toml`; dependencies are listed in `requirements.txt`.

In each new terminal, run `source .venv/bin/activate` from the checkout before starting the development CLI or running checks.

### Testing a change

Run from the checkout. Pick the smallest group that covers your change.

```sh
python -m scripts.matrix --list             # preview every transcript and expected action
python -m scripts.matrix sanity             # quick regression set
python -m scripts.matrix browser.chrome     # one browser
python -m scripts.matrix text commands      # two categories
python -m scripts.matrix agents.codex.draft # one real-app case
python -m scripts.matrix failed             # failed and unfinished cases from the last run
python -m scripts.matrix                    # everything, including supervised checks
python -m scripts.matrix --generic-loop generic  # general-loop cases
python -m scripts.matrix --find find        # find-on-page cases
python -m scripts.matrix --copy copy        # copy-between-apps cases
python -m scripts.follow_run .              # follow-up and undo cases
```

The categories are `desktop`, `windows`, `commands`, `text`, `finder`, `browser` (Safari, Chrome and Helium), `controls`, `vocabulary`, `safety`, `agents` (Claude and Codex) and `notes`. The extra flags add opt-in sets with their own categories (`generic`, `find`, `copy`); case write-ups for Find and copy are in [docs/testing](docs/testing). Use `--list` with any selection. The sanity set samples established features. It does not certify every integration.

Each case starts at the final transcript, observes the Mac, calls live Jev as needed, and checks native effects independently. Local commands and early refusals must stay local. Vocabulary cases teach a name in temporary preferences before using it. No microphone, audio generation or speech model is involved.

Use an Accessibility-trusted terminal with a TypeSafe key and allow Automation for fixture apps. Leave the Mac alone during automation. The runner changes focus, uses the clipboard and clicks its own approval panel. It restores saved clipboard formats on exit. Browser searches can appear in history. Quit personal Chrome or Helium instances for URL-launch checks so macOS can target the temporary profile. The other-monitor case needs two displays.

Real agent and Notes cases prompt for prepared test data. Use disposable chats and a test Notes account. Drafts and notes can remain and sync. A real send always requires a separate approval. A cleared message box proves only a local change. Missing prerequisites are reported as `required` and keep the run from passing.

Read the first failing stage in the terminal. The checkpoint in `.build/matrix.json` includes expected actions, observations, Jev choices, approvals, verification, independent evidence and timings. The previous run is kept in `.build/matrix.previous.json`. Use `--report PATH` to keep a separate run and supply that path again with `failed`.

Add cases in [scripts/scenarios.py](scripts/scenarios.py) with a stable category ID, transcript, expected route, setup and observable result. Keep expectations fixed during product repairs. CI runs `python -m unittest discover -s tests -v` to check the catalog and replay representative workflows offline. Live desktop results are reported separately.

See [the architecture guide](docs/ARCHITECTURE.md) for implementation details. Restart the listener after changing code.

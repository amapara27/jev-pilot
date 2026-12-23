# Jev Pilot architecture

## Everyday voice controls

### Desktop agents and window layout

`agent_control.py` recognizes explicit Claude and Codex prompts. The app, field, insertion and optional Enter each use the existing Jev decision loop. Only the original prompt span is offered for typing. The scanner requests Electron's `AXManualAccessibility` hint and uses the available tree even if the hint is unsupported. Agent editor and button scans each allow up to 1,536 nodes. The time limits are two seconds for editors and three for explicit clicks. Named agent buttons require an exact unique label. Chat history and native handles stay local.

An agent prompt requires one recognized composer: a text area labelled as a message box (Codex says "Ask ChatGPT" or "Work with ChatGPT"), or a ProseMirror text area inside an application group or fieldset below the main landmark, so editable copies of earlier prompts in the thread never qualify. An empty composer may expose a single newline. Typing starts only from that empty baseline, and verification accepts the exact prompt with an optional trailing paragraph break. A multi-line prompt sets the empty composer's whole AXValue, because an empty ProseMirror ignores AXSelectedText, then places the caret after it once the value lands (Codex leaves it at 0). A conversation switch is verified by a changed window title, a newly selected sidebar item, or Claude's page moving to that chat's exact URL. Enter requires approval even with `--yes`. A send rechecks the verified value, caret, process, window and field. Enter is verified by the same composer becoming empty. Codex remounts its composer after a send, so a new empty composer in the same window counts only once the typed-into element reports invalid. A cleared composer is local evidence only. Changed focus or a newline cannot prove submission. No submission is retried. The matrix exercises installed Claude and Codex separately with supervised chats. A browser fixture or window placement cannot establish agent compatibility.

`window_layout.py` converts usable AppKit display bounds to Accessibility coordinates. Each placement is a separate KEYBOARD_ACTION with a fresh window identity, frame and destination. A pair uses the primary screen. Moving to another display requires exactly two screens. The executor sets AXPosition before AXSize so the old position cannot limit the new height. Tiles leave one point above a bottom Dock to accommodate macOS sizing. The resulting frame must match exactly. A failed second step leaves earlier effects in place.

### Generic loop

`runtime.route()` alone decides who handles a request, before any screen scan: `blocked`, `local`, `click` (a control named with click/tap/press/choose: the old loop first, then the generic loop if it found nothing; in both, only labels the request names leave the Mac), `fast` (old loop) or `generic`. The old loop hands over through an explicit `handoff` flag, set where nothing was found, and only if every effect it sent was verified. Reports carry `route`.

`app/generic.py` handles requests no fast path owns: nothing recognized, a Finder search assumed outside Finder, or a fast path that ended unsupported (or found no app by that name) without sending an effect. Explicit "click/tap/press/choose" requests stay on the fast path, so only word-matching labels leave the Mac for them. Blocked, local, selection and dry-run/streaming requests never reach it.

Each step observes the front window and its menu bar's enabled leaf items in one bounded walk (4,000 nodes, 2 s; the Apple menu is never offered). Elements carry role, label, area and state; native handles, link URLs and text-field contents stay local. Jev answers one request: a verb (press, select, type, clear, increment, decrement, key, open search, open app, done, unsupported), one target per verb and an exact word-aligned transcript span. A window with more than 254 elements is decided area-first. Each step becomes an action of the existing kind (`PRESS_CONTROL`, `TYPE_TEXT`, `KEYBOARD_ACTION`, `SEARCH_WEB`, `OPEN_APP`) for `safety.disposition`: a control the request names by a shared word (or a listed synonym) runs without a prompt, anything else asks, and committing or state-discarding labels always ask. Any change of the target, focus, window, full-screen state or page within 1.5 s verifies the step; no change stops the loop. A verified element is never offered again, and Jev's DONE completes the request (`completion_scope: generic_effects`, weaker than an exact check). At most six steps.

A click with no exact check is proven by an observed change: the control's state, focus, title, address or selected text style, or else the window's visible contents differing from before and then holding still for 0.3 s (`verification.Settled`). Clock and playback times are ignored, and a reading cut short proves nothing. Typing, pasting, links and app switches keep their own stricter checks. If a page lacks the control the request names, the loop waits up to 1.2 s and looks again before choosing another.

Follow-ups (`app/followup.py`): every command records what it changes as it changes it (text it types, a control's earlier value or chosen group member, scroll position, browser commands) and, around the whole command, the app in front, its page and tab count, and a Finder folder's files. `run_goal` keeps the last 10 in memory (`desktop.memory`), never in a report or a Jev request. Undo checks every record is unchanged since, then restores controls and text newest first, then page, tabs, files and the app, confirming each; a sent message or committing press can't be taken back and blocks undo there. "do that again" reruns the last command; "no, the second one" undoes it and reruns it with its position, picked name or typed words swapped. The single word "undo" presses Undo in the app in front when Jev Pilot has nothing of its own to undo.

Steps with a known effect are proven exactly (`generic.proof`): tab count and order, zoom and slider direction, checkbox, selection, emptied field, app in front, site opened, page address after back/forward. Only an unfamiliar button falls back to "something changed".

Each request has its own `models.Request` context on the desktop, so nothing leaks into the next one. Requests made only of tab, page, zoom, scroll and window commands set `commands_only`: their scans skip text fields and page controls, and the scan right before dispatch is not repeated (`guard()` still rechecks app, window and focus).

A request that points at a result by place ("open the first result") waits until the page shows results, acts on the element from that same scan, and opens it without asking unless its label or address is risky. Tab commands are not refused when the page is still changing its address.

Follow-ups continue only into what the previous step opened: new controls the request names (or designates by position), a newly focused field (Finder's rename box lives outside the window tree and is always scanned), Enter right after typing, and at most one search or app launch; after a page change only page controls count. Each step after the first also answers a separate yes/no on whether the request is done. Any generic step below 0.82 confidence asks, even when named. Result links (heading links) get a reading-order `position`; "the second one" designates that result once and completes after it. Pages are scanned after they finish loading (`AXLoaded`) and their element count settles. A stated amount ("ten seconds") steps a slider until covered. The loop stays in the app it started in (or one its own step opened); another app coming forward stops it. Before acting it rechecks the element's role, title, description, link target and front window, so a relabeled control is never pressed. TYPE goes through `NativeText.insert` (secure-ancestry, focus, control-character checks) and is verified by the exact field value; Enter asks wherever the focused field is web content; typing into a terminal is denied. Latency (2026-12-17): every request also asks whether the chosen step finishes the request; after a verified non-typing step with that answer at 0.82+, the loop ends without re-observing or a separate "done?" request. A follow-up with nothing left to choose ends locally. Settling after a page change stops once the designated, new elements hold across two scans. Scrolling sets the area's scroll bar when one is exposed, else posts wheel events. Generic Jev calls run on the Jev worker and pump the caller's panel, so voice Stop works mid-request. SCROLL_UP/DOWN posts wheel events at a page or scroll area (Electron chats expose no scroll bar); the check re-measures the same lowest texts on the page. Labels drop URLs, host names, the home path and the Window menu's window list. A link press counts only if the page, window or app changed. When a fast path stops after verified effects (or finds no target), the loop continues from its history.

### Find

"Find the refund policy" and "scroll until you see pricing" run as the generic loop's first step (`app/find.py`), without asking Jev and without page text leaving the Mac. It reads the front window's text in page order and matches the request's words (plurals folded, close together), not their meaning. "Find X on this page" still opens the browser's find bar, and an unnamed "find" with Finder in front is still a file search.

It reports success only when the words' own box is inside every scroll area around them and the app names that text at that point of the screen. Chromium's first answer about a point can be stale, so it is asked twice. Icon names meant for screen readers do not count as text. Known limit: Accessibility does not report colour, opacity or click-through covers, so text made invisible that way counts as visible.

With no match it goes to the end of the content, passes back through it so late sections can load, pages through lists that keep only visible rows, and tries a panel inside the page. It stops after 20 seconds or on cancel, and puts the page back where it was when it can. "Find X and click it" presses the link or button holding the words; it asks first when the label is risky or several controls match.

### Copy and paste across apps

"Copy the refund policy paragraph and paste it in TextEdit" runs in `app/transfer.py`, without asking Jev; the copied text never leaves the Mac or enters a report. It copies a selection, a paragraph named by its words, a link's address or the page address. Plain "copy", "copy this" and "copy this into a new note" keep their own paths.

Text goes straight from what was read into the named app through `generic._type`, which checks that the box holds exactly its old text plus the new. Two cases borrow the clipboard and put it back: a selection on a web page (Chrome's accessibility text loses paragraph breaks and Safari's is missing, so the app's own Copy is used), and a multi-line box that takes no direct insertion (Command-V). "Copy X" alone leaves X on the clipboard.

It stops without pasting when the app is unknown, a terminal or already in front; when another app comes forward; when paragraphs, links or text boxes match equally well; and for password boxes. It never presses Enter. Text goes at a caret the user placed, otherwise at the end. Only TextEdit gets a new document when none is open.

### Stop and step preview

In a voice session each command has its own stop signal (`app/stop.py`), so stopping one keeps the session listening. It is set by the panel's Stop button, by saying "stop" or "cancel", or by the user taking over: a key press, a click or a deliberate mouse move. Takeover reads macOS's hardware event counters, which need no permission and don't count the keys this app posts. Answering an approval is not taking over. User scrolling is not noticed, because the app's own wheel events count as hardware.

`MacDesktop.execute` is the one place both loops send from. It shows the step on the panel, outlines its target in a click-through window, and checks the stop signal last, so nothing is sent after a stop. A step already sent can't be taken back; the report names what was done. The preview never delays a step.

### Other controls

`NativeInteractions` offers `delete_last_word` and `new_paragraph` through the existing Jev-selected KEYBOARD_ACTION path. Word deletion computes a local UTF-16 range before a collapsed caret, proves the selected range and unchanged editor value before replacing it, and verifies exact remaining text/caret. Paragraph insertion uses the guarded native text writer. Only a standalone delete-last-word request is exempt from the destructive-goal block.

Explicit clicks and result selection use `NativeWorkflows` in Safari, Chrome and Helium. For Chrome and Helium, the scanner requests `AXEnhancedUserInterface` when disabled and rechecks the foreground process after Chromium enables renderer actions. The browser scan stops at 2,048 nodes or three seconds. A named click needs a complete scan. Link destinations stay local. Ordinal results count accessible heading links in page order. A focus change alone cannot verify a press.

`targeting.py` narrows choices to the requested field, window, conversation, result or numbered control. For a named field, Jev first chooses focus if needed. A fresh observation must show the field ready before Jev can choose insertion. The status panel shows up to 99 badges. Each number expires after a minute and binds to native identity, the window, page and geometry. A spoken number names its target, so that control's on-screen label stays local (safety still reads it). Duplicate names require a new choice. The executor rechecks the chosen target and applies the usual approval rules.

`commands.py` applies learned names from macOS preferences to command targets. Help, vocabulary and the number display run locally. Selected-text actions require approval for the named destination and a second read of the source before any Jev decision. The selected content stays out of the decision and report. A placeholder carries the operation through the loop until the native action uses the approved text. Sending to an agent still requires its own approval.

`NativeInteractions` verifies the UTF-16 selection for the last sentence and requires a unique exact match before replacing text. It checks the resulting text and caret. During a push-to-talk approval only a fresh hold started after the prompt can supply a spoken yes or no.

`spoken_goal` checks draft and final transcripts before sending them to the decision loop. It can separate a joined verb and known app name, repair a title separator for a known app, and remove a single trailing sentence period from search and replacement commands. Dictation and agent prompts keep their punctuation. Reports retain the original transcript. An unknown single word stops before a Jev request.

Voice capture bounds idle preroll and finalizes voiced input even if the decoder emits no partial text before capture ends. `VoiceStatus` coalesces decoder-thread updates into a nonactivating AppKit panel rendered on the main thread. Approval and active-action states take precedence over incoming partials. `--no-status` disables the panel. Functional tests start with the committed transcript after speech recognition.

The active runtime is `jvpilot` (also `python -m app`): typed goals or continuous local Nemotron
speech, one factorized Jev request per step, bounded typing preparation, native
app/editor effects, and verified reports. The earlier Swift app was removed (see git history before cf6079a).

```text
goal → sensitive-goal block → native app + bounded AX editor snapshot
  → discovered application/browser/site targets + field targets + exact payload spans
  → one Jev request: operation / target / payload
  → validate each distribution and the combination
  → fresh identity/text/caret check → local safety / approval → fresh check
  → native activation / HTTP URL open / control press / field focus / insertion → outcome verification
  → action history → fresh observation (four typing steps / eight workflow steps)

voice: microphone callback → bounded ordered PCM queue → Nemotron streaming session
  → partial display + optional stable app clause → silence-based EOU suffix → bounded FIFO
  → one goal worker → the same run_goal path → Jev → guarded effect → verification
```

## Responsibilities

| Module | Responsibility |
|---|---|
| `app/cli.py` | Input/options, approval, atomic report output, exit status. |
| `app/runtime.py` | `route()` (blocked/local/click/fast/generic), bounded preparation/insertion flow, fresh checks, safety, timings, reports. |
| `app/generic.py` | The general observe → decide → act → check loop for requests no fast path owns. |
| `app/followup.py` | Records each command's changes; "do that again", corrections, "the next one" and undo. |
| `app/find.py` | Finds words in the front window and brings them into view, locally. |
| `app/transfer.py` | Copies named text, links or addresses into another app, locally. |
| `app/stop.py` | Per-command stop by button, voice or the user taking over. |
| `app/agent_control.py` | Claude and Codex prompts kept literal. |
| `app/window_layout.py` | Window placement against usable display bounds. |
| `app/targeting.py`, `app/commands.py` | Numbered and named targets; local commands and learned names. |
| `app/setup.py` | `jvpilot setup`: key, permissions and speech model, safe to rerun. |
| `app/voice_status.py`, `app/push_to_talk.py` | Status panel and the Right Option hold. |
| `app/desktop.py` | AppKit observation/activation, app/field menus, final native guard before dispatch. |
| `app/app_catalog.py` | Installed bundle discovery, metadata validation and familiar spoken aliases. |
| `app/web_navigation.py` | HTTP URL normalization, search encoding and bounded browser URL observation/matching. |
| `app/text_input.py` | Bounded AX editor discovery, identity continuity, local document/caret facts, UTF-16 replacement, guarded text/focus dispatch. |
| `app/workflows.py` | Bounded Notes/Finder controls, local file identity, guarded menu/query/selection effects. |
| `app/interactions.py` | Explicit command order, focused editor/enabled menu/scroll-range grounding, guarded keys/scrollbar/AX effects and local outcome evidence. |
| `app/semantics.py` | Operation vocabulary, exact goal spans, combination checks, local action resolution. |
| `app/decision.py` | One TypeSafe call with operation, payload and speculative per-operation targets; validate only the chosen head. |
| `app/models.py` | Executable actions and validated semantic decisions. |
| `app/safety.py` | Sensitive-goal blocking and local confidence approval. |
| `app/verification.py` | Verify foreground, focused identity, or exact resulting text/caret; never replay. |
| `app/config.py` | User-data paths and environment/checkout/user `.env` keys parsed as data, excluded from reports. |
| `app/speech_model.py` | Lazily load the pinned MLX-Audio Nemotron model from the local Hugging Face cache. |
| `app/speech_runtime.py` | Capture mono audio, bound backlog, stream one decoder consumer, and commit final text at EOU. |

## Packaging and installed paths

`pyproject.toml` defines distribution `jvpilot` version `1.0.0` with Python >=3.12,
the setuptools build backend and console entry point `app.cli:main`. Only the `app`
package enters the wheel; dependencies come from `requirements.txt` through
setuptools dynamic metadata. Development uses uv (`uv venv`, `uv pip install -e .`); `python -m app` also works.

`user_data_directory()` resolves `~/Library/Application Support/Jev Pilot` without
creating it. API-key precedence is environment, source-checkout `.env`, then user
`.env` in that directory. An explicit `load_api_key(root)` retains that root's
`.env` precedence. The implicit package parent qualifies as a checkout only if
`pyproject.toml` exists; neither an installed site-packages `.env` nor an arbitrary
current-directory `.env` is loaded. No key is copied into reports or package metadata.
Default text/voice reports use `Reports/python-cli-last.json` under user data;
explicit `--report` paths and atomic writes are unchanged. The transcript matrix writes separate repository-local checkpoints.

`.github/workflows/ci.yml` checks the catalog, runs offline pipeline replays and compilation on Apple Silicon, then builds and smoke-tests the installed distribution. CI needs no credentials, microphone or Accessibility permissions. A required `test` check
must be configured in GitHub branch rules; the publishing workflow does not wait
for CI automatically.

`.github/workflows/release.yml` builds distributions on an Ubuntu runner without
importing the macOS runtime or installing its runtime dependencies. Manual dispatch
builds an artifact only; a published GitHub release also requires its tag to equal
`v` plus the package version. A separate dependent publish job downloads that same
artifact and calls `uv publish --trusted-publishing always` using the `pypi`
environment and job-scoped `id-token: write`. The build job has no publishing
identity. Actions are pinned to commit IDs; no long-lived PyPI or TypeSafe key is
needed. Native tests remain local acceptance, separate from this packaging workflow.

## Semantic authority and preparation

Explicit KEYBOARD_ACTION/SCROLL targets are collected only for recognized command
goals; ordinary insertion keeps its native implementation and scanner path.
Command parsing shields quoted and dictated/search text, requiring an explicit
connector for unquoted command tails. Ordered next_command filtering and runtime
checks prevent skipped/repeated shortcuts. Typing remains one insertion, followed
only by explicitly requested commands within the eight-step workflow bound.
Completed TYPE_TEXT is withdrawn, and Enter after insertion requires the same
verified editor/value/caret. A typing span containing an explicit command tail
is rejected; quote those words to insert them literally.

Interaction snapshots retain native window/focus/editor handles and baselines
locally. A bounded 256-node/half-second scan collects enabled English menu
commands and scroll areas, preferring the area containing focus. Only requested English menu branches are scanned, and only leaf items match a command: a submenu parent such as Safari's Edit > Find only opens its submenu. Scroll/window-only goals start at the window, and webpage children are deferred behind browser controls. Traversal tracks AXWebArea descendants so webpage tab groups and chart zoom widgets cannot become browser tab/zoom observations. Window observation remains reserved before the node budget is exhausted. Text commands
require a verifiable focused editor, copy/cut require selection, and select-all
requires text. Browser commands require a known browser and an observed menu, but not a focused editor. Missing AXFocusedUIElement suppresses text/Tab/Escape commands only; menus, grounded scrolling and native window controls remain eligible. Safari named-tab selection uses observed AX tab buttons. Browser/menu/scroll commands bind window/page/tab identity without binding an unrelated editor or caret; text commands retain exact editor/focus checks.
Menu shortcuts invoke AXPress; select-all uses a writable native UTF-16 selection
range or enabled Select All menu, avoiding keyboard-layout assumptions.
Enter/Tab/Shift-Tab/Escape use paired PID-directed Quartz events. Enter never executes in a terminal (`text_input.TERMINALS`: Terminal, iTerm2, cmux, Ghostty, Warp, kitty, WezTerm, Alacritty, Hyper, Tabby). Keyboard
permission preflight and a final PID/window/focus guard precede event dispatch.
Notes selection identity is rechecked independently of editor identity.

After Jev chooses, runtime validation and native execution refresh the facts
that bind the action. App activation refreshes application identities, focused
insertion rebuilds the pinned editor with the scanner's checks, and native
window controls re-read their writable window attribute. Finder search and
interactions still read sibling controls or ranges where those establish
uniqueness or context. Notes retains selection and body discovery. Operations
that depend on broader workflow identity keep a full observation. Verification
continues to observe independently after dispatch.

Directional scrolling sets the observed area's writable AX scrollbar to its current
position plus a 60/200/600-pixel step, converted through the measured scrollable
distance (single AXContents size minus the area's size); areas without that geometry
offer only top/bottom. PID-posted wheel events no longer reach AppKit/WebKit views
(2026-10-25 native matrix), and routed ones move the user's pointer. Top/bottom set
the scrollbar's minimum/maximum. Range, bounds, native scrollbar/window/focus and editor context are
freshly validated. Verification requires movement in the requested direction
or exact boundary position; no event replay. Safari/Finder standard AXScrollBar values use the normalized 0–1 range when min/max are both unsupported or both reported as 0. Unique axis-labelled child scrollbars are accepted. Chrome and Helium expose no scrollbar or offset, so a focused web page scrolls up or down by paired arrow or Page Up/Down keys, offered only when a static text's marker bounds (AXBoundsForTextMarkerRange, valid once AXEnhancedUserInterface is on) can prove the movement; top/bottom and horizontal scrolling are not offered there. Paste reads bounded plain text only locally, checking stable changeCount before/after capture and before dispatch; neither clipboard contents nor native handles enter Jev state or reports. Copy/cut use changeCount plus unchanged/exactly cut editor evidence. TextEdit/Notes
Enter verifies exact newline/caret; selection verifies the complete UTF-16 range.
Paste verifies exact expected insertion and UTF-16 caret; undo/redo require changed editor values. Safari tab selection and closure require same-window native selection/count evidence or confirmed removal of the original window from AXWindows. Next/previous tab requires the adjacent selected tab in the same native tab order, including wraparound; a single unchanged tab cannot prove switching. Lost Accessibility permission/window evidence cannot prove closure. Zoom percentages must change in the requested direction on the same page/tab; reset availability can prove reset-to-default only, with proportional same-element geometry as the other zoom evidence. A successful selection can withdraw its action target, so verification uses another observation of the same native window. Tab creation/reopening needs count growth, history navigation needs a URL change, and reload needs busy/page identity evidence. Focus changes alone never prove these browser actions. Address-bar/find/key focus actions retain their specific focus evidence. Unobservable effects stay
unverified even if the event was sent.

--auto-approve-basic changes only confidence prompts for app activation, HTTP
navigation and supported searches. It cannot bypass blocks, fresh identity checks
or verification. Enter in Claude, Codex or a chat app (`safety.MESSAGING`: Slack, Messages, Discord, WhatsApp, Teams, Telegram, Signal, Messenger, FaceTime) requires approval. Cut, other Enter commands and tab closure follow normal confidence rules, except that Safari new tab and Safari, Chrome and Helium close tab never prompt. Committing labels and destinations always ask, including agent permission grants. Other named clicks follow the existing requested-click policy; a chat or window named by its exact title counts as requested. Terminal Y/N approval restores the exact original NSRunningApplication process with a bounded foreground wait, then runtime repeats all window/editor/text/selection checks; approval never transfers to another target. Continuous voice checkpoints after each run and survives
per-goal failures; queued follow-ups behind a failure are discarded. New utterances
resume with fresh context. Voice approval polls the terminal's input readiness with a 50 ms bound rather than blocking in input(); spoken stop or capture failure cancels a pending prompt without a keyboard answer. The approval reader checks cancellation before restoration; the runtime checks again immediately after approval returns, before recording rejection or validating/dispatching further actions, and records cancelled rather than rejected. Typed-only approval retains its existing input() path. Spoken stop and Control-C cancel before the next effect;
capture errors, overload and failed committed prefixes still stop the session.
The voice report retains failures and the process exit status reflects them.

Installed app discovery runs at desktop construction, reading standard install
folders and nested utility folders without descending into app/framework/helper
packages. Background-only apps are excluded; duplicate bundles merge aliases.
Catalog candidates must still resolve through NSWorkspace at every fresh check.
Running apps and familiar aliases supplement discovery. Ambiguous command-side
app names fail before Jev; literal query/typing words do not authorize app actions.
Speech-prefix aliases come from the same catalog and exclude collisions.

OPEN_WEBSITE selects a browser app and an exact named-site/domain/HTTP span.
SEARCH_WEB selects an exact query, a browser and a site from `SEARCH_SITES` in `web_navigation.py`.
Jev receives native default-browser facts; neither operation needs address-bar
typing or Return. Local normalization rejects credentials, non-HTTP schemes,
invalid domains/ports and control characters. Search uses URL encoding, and
command-like query words stay literal. Finder SEARCH remains separate.
Suffix-site search/find/locate forms propose an exact query span ending before
the site name and its preposition, with optional browser context. Explicit Finder and prior
typing remain shielded. Required effects classify these forms as SEARCH_WEB.
The local resolver and eligible payload Choices reject inclusion of the site
suffix, rather than silently rewriting a model-selected span.
Web-only goals withdraw editor, Finder and control effects from Jev's executable
operation Choice; a mistaken typing answer cannot insert a query into a document.
The executor rechecks foreground identity and browser installation immediately
before NSWorkspace's URL request. One failed/unverified request is never replayed.

Browser URL observation stays local: window AXURL/AXDocument or one unique
AXWebArea URL, with 128 nodes/one second and no arbitrary link/page-text reads.
AXURL's documented CFURL/NSURL values and string-valued browser attributes are supported.
Verification requires the chosen foreground browser and exact normalized URL;
search accepts extra parameters while requiring the same site/path/exact query.
Missing AX permission/URL evidence or redirects remain unverified; OS handoff
alone does not prove navigation, search results or page-load completion.
Read-only native acceptance found 251 installed targets and Safari as the default
browser on 2026-10-11; this host has no AX permission. `.build/web-e2e.json`
proves the offline CLI/voice paths and failure boundaries, not live browser compatibility.

All operations remain visible independently of local verb recognition. Installed
catalog apps plus the current foreground app are targets. TextEdit is in the
catalog. AX fields have a separate `field` scope and request-local identity IDs;
application targets cannot execute TYPE_TEXT. Local parsing proposes exact quote
interiors and unquoted suffix boundaries, not the operation. Limits remain 8192
goal characters and 16 span proposals; overflow fails before provider access.

Each step sends operation, payload and target_OPERATION Choices in one request.
Targets are restricted to each operation's grounded candidates. Only the selected
operation's target head authorizes input; unused answers are ignored, but the
response must have exactly the requested head names. Shared semantic_options retains
operation definitions and executable target facts once. Schema-3 reports retain canonical operation/target/payload
factors. Only currently available operations enter the operation Choice. Withdraw
completed one-shot prerequisites and verified control IDs; withhold typing until
required creation/control preparation verifies. After unique editor preparation,
scope subsequent target menus to that field. Each consumed answer requires known IDs,
exact probability keys, finite [0,1] values,
total within 0.01 of one, valid confidence, and a maximum-probability winner.
Normalize accepted totals to one without changing factor confidence. Record raw
total/count/normalization per factor, including factor-specific rejection details.
Minimum factor confidence drives approval; independent factors are not a joint
probability. Incompatible choices reject the whole decision without fallback effects.

Operation and target question criteria contain allowed IDs with null descriptions;
operation definitions and target facts live once in shared semantic_options.
Compatibility lists exist only in target Choices; withdrawn heads keep `none`.
Shared target facts cover only targets used by currently executable operations,
excluding irrelevant controls/editors for pure web goals. The native catalog/menu
and report metadata remain complete; this does not truncate installed apps.
The payload Choice is the union of executable operations' allowed payloads.
Redundant bundle IDs
and native PID lists are omitted only from provider application facts; local
resolution, identity checks and schema-3 reports retain the complete metadata.
Repeating a 263-app catalog across speculative heads caused HTTP 400 context
overflow. Jev 1.13 permits 64k total input tokens and 32k for state plus the longest
question; each Choice permits 255 options. Apply that bound after removing withheld operations and their target heads. For typing with more than 255 installed application targets, bind the exact named app context (or the current app for unnamed typing) before building choices. Keep the complete catalog locally and preserve the existing smaller-catalog typing choices. Pure web requests withdraw non-web effects; query extraction and URL generation are unchanged. Remaining oversized executable Choice menus fail locally without truncation. Recognized max_tokens_exceeded error codes produce a static
context-limit reason; raw provider bodies remain excluded from reports.
`.build/request-e2e.json` checks serialization growth, unchanged target selection
and safe failures. Live synthetic reproduction rejected the old 362,749-byte
request and accepted the compact 121,189-byte Notes dry run (40,190 input tokens).
`.build/request-limit-reproduction.json` and `.build/live-request-e2e.json` retain
that evidence without establishing native app compatibility.

The later Music foreground report contained 299 targets and rejected both the
Messi suffix-search phrase and Open Safari before effects. The remaining duplicated
compatibility lists and unused target heads were removed. Dense-catalog E2E covers
263 apps plus 36 long controls; opt-in live checks accept that app request and the
exact suffix search. A first live suffix search included the site in the query;
strict local span constraints now make that tuple unavailable. These checks use
synthetic native state, so they establish provider acceptance rather than app behavior.

OPEN_APP/FOCUS_APP are one-action only when no recognized effect remains. Explicit
OPEN_APP_FOR_TEXT/FOCUS_APP_FOR_TEXT request activation followed by fresh editor
observation; FOCUS_FIELD requests one native focus effect followed by another Jev
choice. Typing and workflow prerequisites may carry an exact payload span without inserting
it, or explicitly choose none. A carried span is bound to the preparation sequence
and cannot change before insertion. TYPE_TEXT requires a focused field with a
readable value and valid UTF-16 selection plus an exact span. App-level TYPE_TEXT
is rejected, not corrected into an editor. Scoped SEARCH and
CREATE_NOTE execute only with current native controls. No executor submits Terminal commands; explicit guarded Enter remains separate from insertion.

OPEN/FOCUS_APP_FOR_WORKFLOW, CREATE_NOTE and PREPARE_SEARCH accept a carried future
span, exactly like typing preparation; native parameters for those effects contain
no text. Only TYPE_TEXT/SEARCH dispatch the payload. This fixes the observed live
rejection of OPEN_APP_FOR_WORKFLOW + Notes + span_0. “Open a new note” establishes
the same creation requirement as “create a new note”; quoted payloads are shielded.
Recognized typing/Notes/Finder goals with AX trust false fail before Jev, reporting
python_executable and permission instructions. Plain app activation still works
without AX permission. Microphone permission alone does not authorize AX effects.

Both continue_typing and continue_workflow activation must observe the selected
foreground app and a usable focused Accessibility window, except Finder search
preparation may use an observed enabled Find menu when AXFocusedWindow is absent
with success or AXNoValue. Only PREPARE_SEARCH can execute in this windowless state;
recheck foreground PID, trust and absent window before pressing Find, then require
a real writable query. Never compare nil native handles with CFEqual. Verification polls
within its existing three-second bound, returning immediately when ready. Persistent
AX window errors stop preparation before the next provider request, with a specific
readiness reason; the already-sent activation is not replayed. App-only activation
still needs foreground alone. .build/workflow-readiness-e2e.json covers delayed
window readiness, persistent -25204 errors and ordinary open/focus through the CLI.

Jev receives the last eight compact action outcomes plus verified/remaining
operations. A replaced pressable control in the same app/native window permits at
most two fresh Jev choices before dispatch, within the normal step budget. Never
inherit approval, recover text/caret/file/app drift, or replay a sent effect.

Typing-only runs have at most four steps. Each prerequisite must verify before the
next request; previous verified operations are provided to Jev. A completed
insertion terminates ordinary typing runs; explicit command tails continue without another insertion. STOP
after preparation reports incomplete, and exhausted preparation is incomplete.
Completed preparation effects are never undone. Ordinary app activation does not
finish pending typing. Recognized Notes/Finder workflows have eight steps, with
required operations derived from supported command forms while shielding quoted
and typed payloads. Jev chooses every step. A skipped creation/search prerequisite
is withheld, STOP is incomplete, repeated workflow effects are denied, and one
insertion terminates workflows without explicit keyboard/scroll tails. These are scoped workflows, not general planning.

## Notes and Finder controls

By default `NativeWorkflows` scans at most 256 nodes in the active app within a second,
using visible children and CFEqual identity across adjacent observations. Exact
English New Note, Find and Open menu controls require AXPress and availability;
prefer a unique menu item to a redundant toolbar button. Changed selected-note
identity with one writable body proves creation even before focus. Alternatively
require a newly observed focused empty editor, or an empty body after nonempty
baseline/window change. Bind subsequent focus/typing to that note/editor/window;
the executor rechecks selected note identity. Require empty body/caret (0,0)
before insertion. An indistinguishable old empty note pauses; creation is not replayed.

The scanner also grounds AXPress buttons/menus in other accessible apps, deferring
broad collections behind controls. PRESS_CONTROL verifies target selection/expansion,
a new editor, or changed local document URL. AXPress success alone is not proof.
Bind a uniquely prepared editor through focus/insertion; reject repeated control IDs.
Routine labels need 82%; unknown labels require interactive approval even with
--yes. Destructive labels and Terminal controls are denied. URL/filename-bearing
controls cannot bypass scoped file operations. Control-only runs end on Jev STOP
with verified_actions scope: observable effects, not arbitrary goal completion.

Each dispatched step records bounded post-action reason/readiness, not values,
carets or handles. Poll within three seconds, advance immediately on evidence and
check cancellation each observation. All workflows use the same run_goal loop.

SEARCH focuses only an identified writable Finder query, capped at 4096 characters, sets its exact value and sends paired PID-directed Return after rechecking foreground/window/query; it never rewrites a document or submits Terminal input. Finder prioritizes File → Find before dense window content, accepts supported search text/combobox fields when AXEnabled is unsupported and AXValue is writable, and rejects explicit disabled/error states. PREPARE_SEARCH exposes that field through Find. Query equality verifies query entry plus submission dispatch, not result readiness or opening. SELECT_ITEM
requires a visible selectable item with a resolvable local URL. A direct
“select <name> and open it” request in Finder needs one exact filename before
Jev receives a choice. Deduplicate AX
representations of one URL; disable distinct same-name files. OPEN_ITEM requires
exactly one native collection selection and the current Open menu. File device/inode/size/mtime and
native item/window identity must remain unchanged. Verify the destination's
AXDocument/AXURL, including app changes. Missing identity or destination evidence
pauses; there is no coordinate/path guessing or retry. Known executable/package/
link extensions are blocked. New workflow effects require 82% confidence or
approval; existing app/focus/typing keeps 65%.

## Native text boundary

Ordinary editor discovery retains the focused editor and scans up to 256 nodes.
In Safari, Chrome and Helium, form and number requests extend the scan to 2,048 nodes.
The editor limit is 32 fields within two seconds in the focused window.
Container traversal is depth-first; table/list/outline/browser/collection children
are deferred behind sibling editor panes. Prefer AXVisibleChildren in collections
and scroll areas, falling back to AXChildren when unsupported. Each pending queue
is capped at the scan limit. Inspect a directly focused text role first; a focused
sidebar row/table does not bring its subtree ahead of the window's document pane.
Do not descend into paragraph/attachment children of text fields. AXIdentifier is
a bounded label fallback, allowing Jev to distinguish Note Body Text View from search.
Secure/password roles and
protected ancestors are rejected before reading values. Disabled and read-only
fields are excluded. Native CFEqual identity maps adjacent snapshots; fresh handles
alone execute. Available AXWindow identity must match the observed focused window.
Only the focused editor retains existing document value/selection locally. Prefer AXValue strings; bridge NSAttributedString through string(). If AXValue is unavailable, a successful integer AXNumberOfCharacters=0 proves an empty body. Nonempty fallback requires bounded AXStringForRange over the complete native range and matching UTF-16 length. Oversized/inconsistent/unreadable text and missing/invalid selections still prevent insertion.

Immediately before effects, compare app PID, window/element identity, role/label,
write capabilities, focus, exact value and selection. Repeat after approval and
once more in the native executor. Caret offsets count UTF-16 units, not Python
code points. Split-surrogate selections are rejected. The writer normally replaces the selection via AXSelectedText. For an empty Chrome or Helium textarea it can set AXValue after rechecking the same focused field, empty value and zero caret. Safari, Chrome and Helium single-line web fields with keyboard support can acknowledge AXSelectedText without changing the page, so they use paired Quartz Unicode events. This is also the route for editors without a writable selection. Each batch contains at most
20 UTF-16 units. Quartz takes the string and its UTF-16 length. Keep surrogate
pairs together. Guard foreground PID
and focused native identity between batches without copying document text. Events
are addressed to the selected PID with zero modifiers. No clipboard or Return/Tab
key is used. A failed setter never falls back to keyboard events.

Multiline text requires a writable AXTextArea setter. Single-line fields
and keyboard fallback reject control/multiline characters. Terminal is type-only:
require the focused AXTextArea caret at the exact buffer end with no selection;
reject control characters and Unicode line separators through either dispatch path.
Fields without a verifiable baseline remain unsupported rather than guessed.

Verification requires the complete expected value on the same editor/window and
the collapsed caret at selection start + inserted UTF-16 length. This also handles
replacement with identical text. Substring presence is never sufficient. Partial,
failed, or unverified insertions are not retried; reports distinguish dispatch
that never started from uncertain/partial effects.

## Data, reports, and evidence

Reported failure cases to reproduce: a valid Notes activation followed by a
probability-total rejection must retain the failing factor and raw total; rounding
within 0.01 may normalize without changing confidence, larger errors must reject.
An active Notes window with no field targets must report discovery/readiness
counts so missing editors can be distinguished from missing text/caret/write support.

Provider state contains the goal, compact app/readiness facts, bounded field labels
(up to 240 characters), roles/focus/capabilities, span proposals, and prior verified
operation names. Full Finder item URLs are removed at the TypeSafe request boundary;
Jev chooses opaque IDs using filenames and selection facts; file labels use the
resolved basename rather than potentially path-bearing AX titles. The local semantic menu
retains the URLs and native file identities for resolution, safety and fresh-target
checks. Duplicate filenames remain ambiguous and cannot be selected. Paths explicitly
spoken in the goal still enter the request; selected paths can remain in local reports.
Existing AX document values, selected text, and native handles stay local. Labels may
themselves contain app-provided text. Users must not speak credentials in v0.1; the
word-based safety gate is not a credential-pattern detector or report redaction layer.
Schema-3 reports
contain semantic decisions, exact dictated payloads, per-factor metadata, step
outcomes, aggregate timings, and completion scope. `single_insertion` verifies
one insertion; `selected_action` verifies ordinary activation. `verified_workflow`
requires every recognized workflow effect and every ordered explicit input command; records verified_operations.
None claims arbitrary free-form goal completion. Review reports before sharing.
Rejected combinations include validated choice IDs, factor confidences and
distributions under `rejected_decision`, without raw provider bodies.
`editor_readiness` reports focused-window AX error, field/insertion counts,
excluded/unready field reasons, traversal/deferred collection counts, dropped
pending handles and limits, without document text or labels. The observed Notes
failure had a verified app preparation, then no field targets and an unsupported
application-level TYPE_TEXT; no text was sent. The latest saved report reached
exactly 256 visited nodes with scan_limit_reached=true and no excluded text fields.
Read-only native inspection confirmed a writable Note Body Text View beside the
broad note table. Breadth-first traversal could exhaust its budget in list rows
before reaching a nested body; deferred collection traversal fixes this case.
Regression scenarios cover 170-note trees, both pane orders, visible-children
support or absence, and focus on row/table/window/body.

Typing/app confidence below 0.65 and workflow/interaction confidence below 0.82 require approval. `--yes` approves routine confidence prompts, including known document-creation controls. The shared safety.requires_confirmation predicate keeps unfamiliar control presses and interaction targets requiring confirmation interactive in both text and voice modes. --auto-approve-basic applies only to app activation/navigation/search. Neither bypasses blocks or fresh validation. Synthetic text/voice scenarios in .build/yes-workflow-approvals-e2e.json and .build/yes-risky-approvals-e2e.json cover low-confidence creation/typing, unknown/destructive controls, and mandatory cut/close-tab/generic-Enter approvals.
Sensitive goal wording is blocked before Jev. `--dry-run` still sends bounded
state to TypeSafe but stops before the first effect, including preparation.

### Transcript matrix

`scripts/scenarios.py` groups contracts by capability. A case fixes the transcript, required action sequence, starting state, independent evidence and any special approval or refusal policy. Stable IDs support prefix selection. Add a case when functionality changes, keeping the existing expected behavior independent of the implementation.

`scripts/matrix.py` uses the same `spoken_goal` and `run_goal` path as a committed utterance. Each new step receives fresh desktop state and the history of verified actions. The runner records bounded discovery facts, request choices, selected operations and commands, approval decisions and native verification. Local commands, privacy blocks and denied selection sharing must make zero provider calls. Vocabulary cases use the production preferences API with an isolated suite.

`scripts/fixtures.py` owns the test apps and independent evidence such as page events, accessibility reads and exact text and caret checks. Account-backed cases require supervised preparation. Never automatically send to an agent. A missing prerequisite, timeout, unverified effect or interruption cannot yield a green run. `.build/matrix.json` checkpoints the planned IDs and finished rows so `python -m scripts.matrix failed` can retry only outstanding work. `tests/test_matrix.py` checks the full routing catalog and representative offline replays, including failed real-world editor shapes. Those checks provide no native acceptance evidence.

Opt-in sets sit beside the main catalog and use the same runner: `--generic-loop` (`scripts/generic_loop.py`, 43 requests no fast path owns), `--find` (`scripts/find_cases.py`, 39) and `--copy` (`scripts/copy_cases.py`, 43). The Find and copy sets were written blind, by an agent that hadn't seen the implementation, and are described in `docs/testing/`. `scripts/follow_run.py` runs the 50 follow-up and undo cases (`scripts/follow_cases.py`) as command sequences. `scripts/replay.py` replays a recorded run's Jev answers offline, which checks a prompt or safety change in seconds.

Native discovery reports `text_field_checks` (at most 32 records) with roles,
focus, AXEnabled error/type/Boolean result, and write/focus capabilities; ancestry
failures retain attribute-specific error counts. Existing values, selections,
labels and handles are omitted from these diagnostics. The user’s native Notes
inspection confirmed a focused AXTextArea was discarded because AXEnabled returned
kAXErrorAttributeUnsupported (-25205). Only that specific unsupported attribute
may defer to positive AXSelectedText/AXValue writability or AXEditable=true. Explicit
false/invalid enabled values, NoValue (-25212), and other read errors still reject.
Terminal’s special text-area allowance is not write evidence for this exception.
Secure ancestry, window identity, and exact focused text/caret checks still apply.
Diagnostics mark availability_check=write_support for accepted unsupported cases.
Native true accepts Boolean or integer 1 for AXEnabled/AXEditable. E2E regressions
cover unsupported-enabled focused/unfocused Notes/TextEdit fields, the native
command harness, and read-only/secure/no-write/error rejection. The Notes editor
was reached directly before rejection; scan_limit_reached=true describes remaining
list traversal, not the cause of this editor’s absence. The user confirmed
successful Notes typing after this fix on 2026-10-04.

## Continuous speech boundary

Voice mode is opt-in (`--listen`); `--transcribe-only` exercises microphone and
ASR without an API key, Jev request, Accessibility snapshot, or desktop effect.
The ordinary positional text-goal route remains unchanged. The 8-bit Nemotron
model is loaded lazily on Apple Silicon and its first use downloads to the
standard Hugging Face cache; subsequent recognition is local. The runtime uses
MLX-Audio's `create_streaming_session()` interface, not its separate speaker-
diarization session.

The PortAudio callback copies mono float32 frames into a bounded queue and does
no model work. A single ordered consumer feeds audio and advances the decoder.
A small RMS gate commits an utterance after sustained
silence, flushes one final result, and creates the next decoder session while
capture continues. Input and goal queues are bounded; overflow is an explicit
error, never silent data loss. Final transcripts enter a five-goal FIFO. One
execution worker calls `run_goal()` on the main/AppKit thread. ASR decoding
runs alongside it. A non-success outcome discards queued
follow-ups and records them as not run; listening continues for new goals. Stop/Ctrl-C discards the
current partial utterance and cancels the active run at its next pre-effect
boundary; already-sent native effects cannot be undone.

`--silence-ms` controls the local endpointing threshold. This is a latency/noise
tradeoff, not a learned VAD. The Nemotron session uses its automatic language
selection. Voice runs record the time from the first quiet block or talk-key
release to the first completed dispatch.

`--draft` lets an idle listener observe on the main thread after 150 ms of
quiet and ask Jev in a single background worker. The listener can issue up to
two drafts per utterance. Only a draft for the same utterance and exact final
text can supply the first decision, and only within three seconds. A stale
target restarts the first decision before dispatch. Approval, final target
guards and verification still apply. Draft requests are recorded with hits,
misses and wasted calls. `--no-draft` disables this path.

`--push-to-talk` uses a listen-only Quartz tap with Input Monitoring permission.
Right Option transitions share the audio queue so a chord cancellation cannot
commit the in-progress utterance. Capture retains 300 ms of audio before the
press and feeds up to 150 ms after release. A hold must contain speech energy
to commit. Push-to-talk and draft decisions can run together. The early app
clause experiment is separate from both.

`--listen --stream-prefixes` enables `StreamingCommands`: one explicit known-app
opening/focusing clause followed by a connector must remain unchanged for 400 ms.
It enters the same bounded FIFO before EOU; Jev may only select OPEN_APP/FOCUS_APP
for that exact app (or STOP if already active). No partial typing or file opening.
At EOU, remove only the exact committed prefix and connector and queue its exact
suffix with intended app context. Re-observe that context at dequeue. A changed
committed prefix/boundary stops capture and future effects; sent effects remain.
Offline E2E proves early dispatch/deduplication, not real ASR prefix latency.

## Roadmap

Planned for v1.5: a small planner model (under 7B parameters, trained for this, running locally) that turns a long or oddly worded request into steps from the loop's own verb list. Jev would still choose each target, and safety checks and native verification would run on every step as they do now.

The sections below record earlier native repairs. Their invariants still hold.

## 2026-10-12 reported command repairs

Plain named app requests bind one exact installed name/alias. Notes creation, TextEdit new-document creation and Finder search constrain executable operation/target heads to their app while preserving the full installed catalog locally. Explicit observed control-and-type commands stay in their foreground app. SemanticMenu carries the scope through target pruning and validates it independently; Jev still selects each effect. Plain opening of an already-active app can verify STOP with fresh foreground identity. App quitting and Terminal new-window creation have no executor and cannot substitute generic presses or activation. Existing text insertion and web navigation implementations are unchanged.

The user confirmed web/search/typing/copy, standalone Notes creation, TextEdit create/type, Music play and spoken stop. Reported repair artifacts exercise production routing with synthetic native services; live Jev progression is separate from native acceptance. Music playlist selection is not supported.

## Subsequent native discovery feedback

The user's later logs show new-note creation verified by selection identity, followed by a focused writable body with unreadable value and no TYPE_TEXT choice; Finder had no query/Find target after focus, and Safari scrolling had no interaction targets. These logs establish missing capabilities, not successful repaired native behavior. New E2E scenarios replay nil/attributed/range text, known menu/application-root optional AXSubrole failures and absent Safari focus. Only those structural roles permit generic subrole failure; secure/protected/parent/role errors and text subrole failures retain strict rejection. Protected checks precede all text reads.

When a verified created note's focused body lacks readable text/caret, runtime observes it for up to three seconds before another Jev call. Keep its app/window/editor/selection identity pinned and stop on drift, cancellation or timeout; do not repeat creation. An unfocused body still follows the separate FOCUS_FIELD step. Readiness waiting cannot change or normalize the dictated payload.

The user's maximize preference is full screen. Minimize/fullscreen use readable writable AXMinimized/AXFullScreen on one observed window and verify that original window's resulting state through AXWindows. Named commands may focus a running exact app before the window effect; they cannot target another app's window or launch an unrequested app. Native window attributes are permitted in Terminal/iTerm while keyboard/menu input and submission remain blocked. Ordered explicit window tails follow one verified insertion; quoted command words remain literal.

Reports add bounded value error/type/source, ancestry failure roles, workflow/query discovery and interaction/window capability checks. Document/clipboard text and native handles remain local. Pasteboard text is captured only for explicitly requested paste. Tests write native-*-e2e.json and opt-in live-native-discovery-e2e.json with synthetic native services.

NativeText.application is shared by discovery, dispatch guards and verification.
If a PID-created application's role or focused-window read reports InvalidUIElement,
it may use the system-focused application only after AXUIElementGetPid matches the
requested PID and AXRole is AXApplication. Trust and foreground guards still apply;
other errors do not authorize recovery. Bounded application_resolution diagnostics
record source and AX error codes without native handles. No private AX flags are set.

Finder standard AXScrollBar positions use normalized 0–1 only when both min/max
attributes are unsupported, as with Safari; other errors and invalid values still
reject the target. Bounded scrollbar_checks report attribute errors, value type,
range source and write capability without values. Nontext interaction goals cannot
offer FOCUS_FIELD. Missing scroll areas/ranges remain unsupported; movement and
boundary verification are unchanged. Native-control E2E artifacts replay invalid
application references, windowless Finder search, normalized bars and unavailable
scroll targets through the production runtime with synthetic native effects.

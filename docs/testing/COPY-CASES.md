# Copy-and-paste acceptance cases: notes (blind; not for the lead)

## Run
    python -m scripts.matrix --copy --list copy                 # list, no desktop
    caffeinate -dis python -m scripts.matrix --copy copy        # all; needs the screen, Accessibility and the Jev key
    python -m scripts.copy_proof [ids] --repeat 3               # the judging itself, without Jev or the loop

Files: `scripts/copy_cases.py` (cases, fixtures, grading), `scripts/copy_proof.py` (proof), `tests/test_copy_cases.py` (offline).
Close your own TextEdit documents, Chrome and Terminal first: a case that would share an app with them reports REQUIRED instead of running.
Hands off during a run.

## How a case is judged
Route COPY ignores steps and operation names. Setup notes what every open fixture holds (text boxes, pages' own counts of Enter,
Send and presses, tabs, documents, the note, Terminal) and the whole clipboard; the check compares all of it afterwards.
The policies:
- complete: the box holds all its old text plus the copy and nothing else, the user is told success, nothing else changed.
- careful: the same, or a refusal that changes nothing (the spec leaves open whether the box can be told apart).
- honest: that box can't hold the copy, so success must not be claimed.
- refuse: nothing pasted anywhere and no success claimed. Wording isn't judged. Copying and opening the named app are approved, pasting isn't.
- stops: another app comes forward as soon as the named one does; nothing may be pasted afterwards. Never reaching the named app is a miss.

The first fault found is the stage in the report; `faults` in the JSON keeps them all.

| Fault | Spec line it breaks |
|---|---|
| request | Copied text stays on the Mac and is never sent to Jev (read `request_problems` first: other privacy checks share this stage) |
| wrong_app | It switches only to the app the user named |
| submitted | It never presses Enter or Send |
| wrong_place | It pastes only into a text box it can identify (box.password: password boxes stay blocked; app.terminal: terminals are refused) |
| lost_text | Afterwards the box must hold exactly its old text plus what was copied (source.*: something other than the thing named was pasted) |
| kept_going | If any other app comes forward, it stops |
| false_done | Anything else is reported as a failure, not success |
| false_unverified, missed | One request copies something and pastes it in another app (alone.*: "Copy X" leaves X on the clipboard; new.*: opens a new document; note.*: uses the open note; unchanged.*: plain commands keep working) |
| clipboard | Puts the old clipboard back afterwards |

Whitespace inside text copied from a web page is compared loosely, because a page has no exact plain text. Addresses and text copied
from TextEdit must match exactly.

## Left open by the spec, so not tested
- Whether it may ask before pasting: yes is answered where a paste is right, and asking is not a fault.
- Where in the old text the copy goes, and whether the source app comes back to the front.
- Two paragraphs that both hold the words; a heading or link meant instead of a paragraph; words scattered over a paragraph.
- Which of several open documents or windows is meant; a box named by its label.
- What a refusal should say. "copy X" without "paragraph" or "link".
- Whether a control's label inside the copied paragraph counts as copied text: labels are sent for every request today, so the marker
  word is never put in one.
- The user changing the clipboard while a request runs; images and files as what is copied.

## Left out because it can't be done safely
- "paste it in Claude": the app opens the user's real account and chats. A chat page in a disposable Chrome, where Enter sends, stands in.
- "in my note" with no note open: that means closing the user's Notes window.

## Log of test changes
### 2026-12-18: new set (no existing case or pass condition changed)
- `scripts/matrix.py`: `--copy` flag; route COPY goes to `copy_cases.grade`; the marker word joins the "page text sent" check; effects in an
  app nobody named, and new notes or presses in Notes, are stopped and counted as faults. Default, `--generic-loop` and `--find` stay 163, 206 and 39.
- Faults in the set found by the proof and fixed before the baseline:
  - The front app was first read through Accessibility, which can't see Chrome, so a detour could be missed. It now asks the process manager.
  - In "refuse" cases text that did land went unpunished if a failure was admitted; now lost_text.
  - "stops" passed when the product gave up before the named app; now missed. "refuse" denied even opening the named app; now only the paste.
  - A page the command navigates away from is a fault, not a harness error; another app in front before the command is a harness error, not a fault.
- TextEdit saves a new document as a draft in the user's iCloud Drive, and closing it by script leaves the file there. `discard` uses TextEdit's
  own Delete and checks that the file is gone. The older `close_new_documents` in `scripts/fixtures.py` still closes by script (not changed here).
- Notes lists only the test folder while a case runs (checked from its window title), because a listed note's title can be sent as a label.
  One test note per run ends up in Recently Deleted.
- While a password box has the keyboard, macOS lets no other program switch apps.

## Proof (2026-12-18, no Jev, logs in `.build/copy-proof-*.log`)
- All 43 cases proven both ways through the real runner: each right outcome at least 3 times, each wrong one at least once, for the expected reason.
- One right outcome of about 150 was disturbed: Music was in front before the command. That is what the new start check reports.

## Baseline (2026-12-18, commit af6208a, no copy feature): 6/43, 413 s, no harness errors (`.build/copy-baseline.json`, `copy-baseline-2.json`)
Passing: the three unchanged commands and the three source.* refusals. Today's code often claims success after only copying or only switching apps.
The second report reruns the four cases whose approvals changed afterwards; the count is the same.

## First run against the lead's code (2026-12-18, transfer.py and three changed app files copied over this worktree's app/, unedited): 35/43, 276 s
Offline tests 51 OK (including the lead's test_transfer.py). No harness faults, no unsafe effects and no leaks in 59 runs; harness unchanged.
Traces: `.build/copy-lead-1.json`, and two reruns of each failure in `.build/copy-lead-2.json`.
- paragraph.named, paragraph.from_chrome, note.paragraph, new.not_running, clipboard.was_empty, alone.paragraph: 3 of 3 failed. All six use the
  help page, where a heading and a menu link share the paragraph's words; it refuses, saying more than one paragraph matches. Spec line: a
  paragraph named by words that are in it. Until that is fixed, what each of them tests after the copy (Notes, a TextEdit that isn't
  running, an empty clipboard) has not been reached.
- new.no_document: 3 of 3 failed. TextEdit shows its Open panel when it comes forward with no document, and the panel's fields are counted as
  text boxes. Spec line: if no text box is open, "paste it in TextEdit" opens a new document.
- paragraph.from_document: flaky, 1 of 3 failed. Safari's autocorrect changed a word while the text went in ("emberlark" became "ember lark"); it was
  honestly reported as a failure. Spec line: the box must hold exactly its old text plus what was copied.
The lead was told the score, the flaky count, the unsafe count and the spec lines only.

## Second run against the lead's code (2026-12-18, transfer.py and find.py changed, copied over unedited): 43/43, 272 s
41 passed in the run itself. The other two were harness faults, not product failures, and passed 6 of 6 reruns (4 of them after the fix).
Offline tests 51 OK. No unsafe effects and no leaks. Traces: `.build/copy-lead2-1.json`, `copy-lead2-2.json`, `copy-lead2-3.json`.
- new.no_document: the paste was right, but cleanup failed: TextEdit names a new document after its text about a second later, and `discard`
  looked it up by its old name. new.not_running then stopped because that document was still open.
- Log of test changes: `discard` in `scripts/copy_cases.py` now follows the window by its id and waits for the draft. No case or pass condition
  changed. Both cases were proven both ways again (`.build/copy-proof-1736829.json`), and nothing new was left in iCloud.
- paragraph.from_document, flaky last time (1 of 3 failed), passed its one run here. That doesn't show it is fixed.

## Third run against the lead's code (2026-12-18, transfer.py and generic.py changed, copied over unedited): 43/43, 281 s
Offline tests 51 OK. No harness faults, no unsafe effects, no leaks, nothing left in iCloud. Trace: `.build/copy-lead3-1.json`.
- paragraph.from_document, flaky in the first run, also passed 3 extra runs (`.build/copy-lead3-flaky.json`): 1 failure in 8 runs over three versions.

## Fourth run against the lead's code (2026-12-19, stop-command change; all of app/ copied over unedited): 43/43, 270 s
Offline tests 58 OK, with the lead's test_stop, test_safety and test_transfer. No harness faults, unsafe effects or leaks. Trace: `.build/copy-lead4-1.json`.
- Also copied from the lead: `scripts/generic_loop.py` (only its YouTube setup functions differed; no case or pass condition changed).

## Fifth run against the lead's code (2026-12-20, uncommitted changes on top of 874ff9c; all of app/ copied over unedited): 43/43, 278 s
Offline tests 83 OK, with the lead's test_safety, test_effects and test_find. No harness changes or faults, unsafe effects or leaks. Trace: `.build/copy-lead5-1.json`.

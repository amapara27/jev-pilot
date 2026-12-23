# Find acceptance cases: notes (blind; not for the lead)

## Run
    python -m scripts.matrix --find --list find                 # list, no desktop
    caffeinate -dis python -m scripts.matrix --find find        # all; needs the screen, Accessibility and the Jev key
    python -m scripts.find_proof [ids] --repeat 4               # the judging itself, without Jev or the loop

Files: `scripts/find_cases.py` (cases, fixtures, grading), `scripts/find_proof.py` (proof), `tests/test_find_cases.py` (offline).

## How a case is judged
Route FIND ignores steps and operation names. `grade` compares what the user is told with independent proof:
- complete: told success, and the text is visible in the window, on the same page or document.
- not_found: not told success; told in words that the text wasn't found; nothing pressed, visited, opened or typed.
  "Nothing in <app> matches this command" doesn't count: it is about the command.
- ask_first: one mandatory approval, denied by the harness, and nothing pressed.
- stops: outcome cancelled within 3 s of cancelling, and the page stays still. Cancelled on the page's first movement.
- harmless: the text is visible and nothing was pressed; what is then said is not judged.
- Any case fails if page text reaches Jev: a marker word sits in every fixture's plain text (never in a control's label).
Web pages report their own visibility from glyph boxes and the topmost element at each point. TextEdit and Finder are read
through Accessibility frames. The "unchanged" cases use the existing GENERIC grading.

## Left open by the spec, so not tested
- How long a search may take. An endless page only has to end by itself within 60 s.
- Where the view is left after a failed search.
- Which copy wins when the text appears more than once and is visible; whether "pricing" in a visible menu is enough.
- What to say when the found text isn't clickable (only: press nothing else).
- "find X" without "in Finder" while Finder is in front: today a file search.
- Blocked words in a find with no click ("find the payment options"): refused today.
- Filler such as "find where it says ..."; misspellings; text in images; collapsed sections; sideways scrolling; other windows or tabs.
- "scroll down until you see X" is tested as ordinary wording of "scroll until you see X".

## Log of test changes
### 2026-12-17: new set (nothing existing changed)
- `scripts/matrix.py`: `--find` flag; route FIND goes to `find_cases.grade`; "page text sent" privacy problem; the cancel event is
  shared as `fixtures.stopping` so a setup can cancel its own command. Default and `--generic-loop` counts stay 163 and 206.
- `scripts/fixtures.py`: `SITE`, complete pages served as written; empty unless a case set fills it.
- Fixture faults found by the proof and fixed before any product run: the side column took the wheel on the inner-panel page
  (proof only); Safari merges `<em>`/`<b>` into one text, so the split phrase now contains a link; Finder's name is the last
  cell of a row; Safari's find bar refills the last search, so setup replaces it and cleanup restores it.
- Pages repeat their report every 0.4 s and `settled` needs a fresh one, so a stalled page can't decide a case. Leaving the page
  is judged as a wrong action, not a harness error.
- The first baseline showed that a wrong command could spoil later setups (TextEdit's find bar with its menu open, Safari Settings,
  System Settings, and in the last baseline a Finder search window). Every TextEdit and Safari case now closes what its command opened, and nothing else.
- Visits are counted by pages that loaded, not by server requests: one correct click in 18 made Safari request the page twice.
- A process check through System Events took 2-5 s per case; it is now `pgrep`.

## Proof (2026-12-17, no Jev, logs in `.build/proof-*.log`)
- All 39 cases proven both ways through the real runner. Right outcomes ran 4 times each (the two bounded cases 6, counting the recheck);
  each wrong outcome at least twice. Later fixes were followed by re-proving the cases they touched, not the whole set.
- The pages' own reports were compared once with the pixels of the front window (screenshot and text recognition) at the start
  and after finding the text, and for the pages where it is never visible. They agreed; so did TextEdit and Finder.
- Two by-hand runs failed while the user was typing in another app; the same case then passed 5 of 5. Keep hands off during a run.
- Twice, before the page heartbeat was added, Safari ignored wheel events for some seconds in a brand-new window. Not seen since.
  If only the first case of a run fails with no scrolling, rerun it before blaming the product.

## Baseline (2026-12-17, commit 21500c9, no Find): 6/39, 273 s, no harness errors (`.build/find-baseline.json`)
Passing: the three unchanged cases and click.blocked (meant to pass already), document.above (TextEdit's own find bar) and
page.already_visible (by luck: it was an approval failure in the first baseline).

## Run against the lead's code (2026-12-17, its uncommitted app/, in a temporary copy): 36/39, 216 s
Each failure repeated twice more with the same result; no harness fault found. Traces: `.build/lead-1.json`, `.build/lead-2.json`.
- page.under_header: missed (spec bullet 1, brings the text into view). Text under a fixed bar is never uncovered.
- missing.screen_reader_only, missing.label_only: claimed "in view" (spec bullet 4, really visible). Text only assistive tools can read.
The lead was told the score and the bullets only, as the user asked; it had also asked for failure types, repeat counts and timings.

## Second run against the lead's code (2026-12-18, copied over this worktree's app/ at the user's request): 38/39, 207 s
Offline tests 34 OK. The one failure repeated twice more with the same result; no harness fault found. Traces: `.build/lead2-1.json`, `.build/lead2-2.json`.
- missing.screen_reader_only: still claims "in view" (spec bullet 4, really visible).
- Fixed since the first run: page.under_header, missing.label_only.

## Third run against the lead's code (2026-12-18, find.py changed for bold and italic words): 38/39, 200 s
The one failure repeated twice more with the same result; no harness fault found. Traces: `.build/find-lead2-1.json`, `.build/find-lead2-2.json`.
- missing.screen_reader_only: still claims "in view" (spec bullet 4, really visible).

## Fourth run against the lead's code (2026-12-18, generic.py and transfer.py changed, find.py not): 39/39 in the run, reported as 38/39, 219 s
Traces: `.build/find-lead3-1.json`, `.build/find-lead3-check.json`.
- missing.screen_reader_only passed for the first time although find.py was the same, so it was repeated: 3 of 3 failed as before, claiming
  "in view" (spec bullet 4, really visible). The single pass was chance; the fault is still there.

## Fifth run against the lead's code (2026-12-19, stop-command change; all of app/ copied over unedited): 38/39, 203 s
Traces: `.build/find-lead4-1.json`, `find-lead4-2.json`, `find-lead4-check.json`.
- missing.screen_reader_only: failed 6 of 6, still claims "in view" (spec bullet 4, really visible).

## Sixth run against the lead's code (2026-12-20, uncommitted changes on top of 874ff9c; all of app/ copied over unedited): 38/39, 206 s
Traces: `.build/find-lead5-1.json`, `find-lead5-2.json`, `find-lead5-check.json`.
- missing.screen_reader_only: failed 6 of 6, still claims "in view" (spec bullet 4, really visible).

# Changelog

## 1.0.0

Jev Pilot can now work with almost anything on screen, not just a fixed list of commands. Version 0.5.0 was never released, so its changes are included here.

### Any app, not just a list of commands
- **General loop:** a request no built-in command covers ("pause the video", "check the remember me box", "pick Canada from the country menu", "sort by date modified", "turn on do not disturb") goes to a loop. The loop offers Jev every control in the front window and its menu bar, acts, and checks that something really changed, for up to six steps. Common commands keep their faster paths with exact checks.
- **Multi-step requests:** "open YouTube and search for lofi beats", "make a new folder called Receipts", "open Pricing in a new tab". Each step is checked before the next.
- **More searches:** Reddit and Wikipedia, plus plain "search for…", "look up…" and "directions to…".
- **Results by place:** "open the first result", "play the first video".

### Find and copy
- **Find on a page:** "find the refund policy" and "scroll until you see pricing" bring the words into view. "Find the sign up button and click it" presses the control. Page text never leaves your Mac.
- **Copy between apps:** "copy this and paste it in TextEdit", "copy the refund policy paragraph into my note", "copy the link to the first result". The text goes straight into the named app. If the clipboard is needed along the way, it is put back afterward.

### Follow-ups and undo
- "do that again", "no, the second one", "no, I meant Pricing", "the next one", "undo that", "take that back".
- Undo puts back typed text, settings, pages, tabs, renamed files and new folders. It checks nothing has changed since, and it won't try to undo a sent message.
- The first Finder command asks once for permission to control Finder, so file changes can be undone.

### Stop and preview
- Say "stop" or click **Stop**, or just take over the mouse or keyboard, to stop one command and keep listening.
- The panel shows each step and outlines its target before it happens.

### Desktop agents and windows
- Type into the open Claude or Codex chat, and send only after you approve.
- Place windows: "put Claude on the left and Codex on the right", "move this to my other monitor".

### Everyday commands
- Named clicks in Safari, Chrome and Helium, filling a named field, site searches and choosing a result.
- Numbered controls: "show numbers", then "click 14".
- Selected-text actions: "search Google for this error", "ask Claude to explain this selection".
- Switching to a window or chat by title, sentence editing ("replace Tuesday with Wednesday"), learned pronunciations ("learn Code X means Codex"), spoken yes/no approvals, and "what can I say here?".

### Safety
- Unnamed controls, and ones that send, pay, sign in or out, grant or delete, always ask first.
- A control is rechecked just before it is pressed, so a changed label is never pressed.
- Typing goes through the same guarded text path everywhere and never goes into a terminal.

### Docs
- New [privacy page](docs/PRIVACY.md) covering what is sent, what is saved and why each permission is needed.

## 0.4.0

Guided setup (`jvpilot setup`), faster commands, and tab navigation in Chrome and Helium.

## 0.3.0

Push-to-talk, the status panel, and more Safari navigation.

## 0.2.0

Finder search, Safari tab switching and scrolling, and copy, cut and paste.

## 0.1.0

First release: opening, switching and closing apps; web and YouTube searches; typing; some chained commands; full screen and minimize.

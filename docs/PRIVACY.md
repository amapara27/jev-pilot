# Privacy

Jev Pilot runs on your Mac. It sends one thing off your Mac: decision requests to TypeSafe's Jev model, made with your own API key. It has no account, no analytics and no telemetry of its own.

## What stays on your Mac

- **Your voice.** Speech is transcribed locally by a pinned version of the Nemotron speech model. Audio is never saved or sent anywhere.
- **Screen contents.** Jev Pilot reads the screen through macOS Accessibility, the interface screen readers use. It takes no screenshots.
- **Text you find or copy.** "Find the refund policy" and "copy this paragraph into TextEdit" read and move page text locally, without asking Jev.
- **Link destinations, full file paths, text-field contents and clipboard contents.** They are used to act and to check results, but they are not sent to Jev.
- **Follow-up history.** What the last 10 commands changed (so "undo that" works) is kept in memory only and is gone when the session ends.

## What is sent to TypeSafe

Each Jev request contains only:

- the command text (with `--draft`, also a partial transcript during a pause);
- the apps the command could use: apps you name, running and frontmost apps, installed browsers, and the apps Jev Pilot has built-in names for (Finder, Terminal, VS Code, Safari, Chrome, System Settings, Notes and TextEdit) when they're installed. The rest of your installed apps stay local;
- labels of the controls in the front window and its menu bar, such as button names, menu items, link text and field names, with web addresses, host names and your home folder path removed. For click commands, only labels that share a word with what you said, at most 16;
- tab titles for tab commands, and, for commands that select or open a file, the Finder filenames it can see (only the named file when one matches);
- with your approval, selected text you asked to share (see below).

Selected-text commands such as "search Google for this error" or "ask Claude to explain this selection" ask before sharing up to 4,096 characters with Google, Notes, Claude or Codex. Jev sees a placeholder, not the text. Sending a prompt to an agent needs a separate approval. Google searches can appear in your browser history, and the destination app can keep the shared text.

TypeSafe's own terms and privacy policy cover what it does with requests.

**Do not speak passwords, API keys, access tokens or other credentials.** Spoken commands are sent to TypeSafe and saved in local session reports, and Jev Pilot does not detect or redact credentials.

## What is saved on your Mac

All in `~/Library/Application Support/Jev Pilot/`:

- `.env`: your TypeSafe key, readable only by you.
- `Reports/python-cli-last.json`: the latest session report, with transcripts, dictated text, Jev's choices and timings. Link addresses are removed. Check it before sharing it with anyone.

Pronunciations you teach ("learn Code X means Codex") are stored in macOS preferences. The speech model is cached by Hugging Face in `~/.cache/huggingface`.

## macOS permissions

| Permission | Why |
|---|---|
| Microphone | To hear commands. Push-to-talk only uses it while you hold Right Option. |
| Accessibility | To read controls and text on screen and to press, type and scroll. |
| Input Monitoring | To notice the Right Option key for push-to-talk. |
| Automation: Finder | Asked once on the first Finder command. Jev Pilot only asks Finder which folder its front window shows, so a rename or new folder can be undone. |

`jvpilot setup` walks you through each one. You can turn any of them off in **System Settings → Privacy & Security**.

## Removing Jev Pilot

```sh
uv tool uninstall jvpilot
rm -rf "$HOME/Library/Application Support/Jev Pilot"
```

Then remove the terminal from the permission lists in System Settings if you no longer want it to have them.

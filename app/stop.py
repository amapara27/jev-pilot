"""Stop one command without ending the session: by button, by voice, or because the user took over the Mac."""

from collections import deque
from threading import Event, Thread
from time import monotonic

import Quartz


POLL_SECONDS = 0.03
MOVES, MOVE_SECONDS = 12, 0.5   # a deliberate move; a bumped desk gives only a few events
GRACE_SECONDS = 0.7             # the hand is still leaving the mouse as a command starts or an approval is answered
PHRASES = {'stop', 'stop it', 'stop that', 'stop now', 'cancel', 'cancel that', 'cancel it', 'never mind', 'nevermind'}
SAID = {'FIND': 'scroll while looking for', 'OPEN_APP': 'open', 'COPY': 'copy the', 'PASTE': 'paste into', 'NEW_DOCUMENT': 'start a document in'}


class CommandStop:
    """One command's stop signal. It is also set when the whole session ends; `set()` (Control-C) ends the session."""

    def __init__(self, session):
        self.session, self.own, self.why = session, Event(), ''

    def is_set(self):
        return self.own.is_set() or self.session.is_set()

    def set(self):
        self.session.set()

    def wait(self, timeout=None):
        return self.own.wait(timeout) or self.session.is_set()

    def stop(self, why):
        if not self.own.is_set():
            self.why = why
            self.own.set()


def hardware():
    """(keys, clicks, moves) from real devices so far. Events this app posts to another app are not counted."""

    count = lambda kind: Quartz.CGEventSourceCounterForEventType(Quartz.kCGEventSourceStateHIDSystemState, kind)
    return (count(Quartz.kCGEventKeyDown),
            count(Quartz.kCGEventLeftMouseDown) + count(Quartz.kCGEventRightMouseDown) + count(Quartz.kCGEventOtherMouseDown),
            count(Quartz.kCGEventMouseMoved) + count(Quartz.kCGEventLeftMouseDragged))


class Takeover:
    """Stops the command when the user types, clicks or moves the mouse. Answering an approval is not taking over.

    ponytail: scrolling is not noticed, because our own wheel events count as hardware too.
    """

    def __init__(self, stop, paused, read=hardware):
        self.stop, self.paused, self.read = stop, paused, read
        self.done, self.thread = Event(), Thread(target=self._run, name='takeover', daemon=True)
        self.reset(monotonic())

    def reset(self, now):
        self.start, self.base, self.moves = now, self.read(), deque()

    def look(self, now):
        if self.paused():
            return self.reset(now)
        keys, clicks, moves = self.read()
        if keys != self.base[0]:
            self.stop.stop('you used the keyboard')
        elif clicks != self.base[1]:
            self.stop.stop('you clicked')
        elif now - self.start > GRACE_SECONDS:
            self.moves.append((now, moves))
            while now - self.moves[0][0] > MOVE_SECONDS:
                self.moves.popleft()
            if moves - self.moves[0][1] >= MOVES:
                self.stop.stop('you moved the mouse')

    def _run(self):
        while not self.done.wait(POLL_SECONDS) and not self.stop.is_set():
            self.look(monotonic())

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()


def stopped(report, why):
    """Say why the command stopped and what it had already done."""

    done, unsure = [], False
    for step in report.get('steps', ()):
        if step.get('effect_sent') or step.get('verified') and step['decision'].get('model') == 'local':
            decision = step['decision']
            semantic, candidate = decision.get('semantic') or {}, decision.get('selected_candidate') or {}
            operation = str(semantic.get('operation', '')).removeprefix('GENERIC_')
            label = (semantic.get('target') or {}).get('label', '')
            text = candidate.get('description') or f'{SAID.get(operation, operation.lower())} {label}'
            done.append(text.strip().rstrip('.'))
            unsure = not step.get('verified')
    said = f"Stopped because {why}." + (f" Already done: {'; '.join(done)}." if done else ' Nothing was done.')
    report.update(outcome='cancelled', verified=False, reason=said + (' The last step may not have finished.' if unsure else ''))
    return report

"""Run the follow-up and undo cases against any checkout of Jev Pilot.

    python -m scripts.follow_run /path/to/checkout [areas or ids] [--repeat N]
    python -m scripts.follow_run /path/to/checkout --prove [areas or ids]     the checks themselves, without Jev Pilot

Prints only totals, flaky counts and the spec rule each failure breaks. The detail goes to .build/follow/ in this worktree.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import importlib
import json
from pathlib import Path
import re
import sys
from threading import Event
from time import monotonic, sleep


def load(checkout):
    """Take `app` from the checkout under test and everything else from this worktree."""

    checkout = Path(checkout).resolve()
    if not (checkout / 'app/runtime.py').is_file():
        raise SystemExit('That is not a Jev Pilot checkout.')
    sys.path.insert(0, str(checkout))
    app = importlib.import_module('app')
    sys.path.remove(str(checkout))
    if Path(app.__file__).resolve().parent != checkout / 'app':
        raise SystemExit('Another copy of app was already loaded.')


def judge(case, say, report, asked, worlds, diff, sent=''):
    """(rule broken or None, why). `report` is what the last command claimed."""

    if diff:
        return case.rules[0], 'end state: ' + '; '.join(diff)[:500]
    claimed = report['outcome'] == 'completed'
    if say.asks and not asked:
        return 3, 'it did not ask'
    if say.ok is not None and claimed != say.ok:
        return 4, f"it reported {report['outcome']}"
    if say.ok is False and not say.asks:
        reason = str(report.get('reason') or '')
        if not reason or 'integration failed' in reason or not re.search(say.why or '.', reason, re.I):
            return case.rules[0], f'the reason does not say why: {reason[:160]!r}'
    if case.private and case.private in sent:
        where = 'a Jev request' if case.private in sent.split('\0')[0] else 'the saved report'
        return 2, f'typed or copied text went into {where}'
    return None, ''


class Session:
    """One bench, reused; each case gets a new desktop, so each case is a new session."""

    def __init__(self):
        from app import decision
        from app.desktop import DesktopError, MacDesktop
        from . import follow_bench, follow_cases
        self.B, self.cases = follow_bench, follow_cases
        self.bench = follow_bench.Bench(dict(follow_cases.PAGES))
        self.decision, self.client = decision, decision.TypeSafeClient
        session = self
        self.requests, self.allowed, self.stray = [], set(), None

        class Client(self.client):
            def system_one(self, state, questions, **options):
                session.requests.append(json.dumps([state, {k: q.criteria for k, q in questions.items()}], default=str, ensure_ascii=False))
                return super().system_one(state, questions, **options)

        class Desktop(MacDesktop):
            """The real desktop. It can't look at or act in an app the case doesn't own."""

            def frontmost(self):
                front = super().frontmost()
                bundle = front.bundleIdentifier() if front else None
                if front is not None and bundle not in session.allowed:
                    session.stray = str(bundle)
                    raise DesktopError('The test bench stopped: an app outside the case came forward.')
                return front

        decision.TypeSafeClient = Client
        self.Desktop = Desktop

    def close(self):
        self.decision.TypeSafeClient = self.client
        self.decision.close_live_client()
        self.bench.close()

    def start(self, case):
        """Wait for a quiet moment, then build the case's starting point."""

        if not self.B.wait_for(lambda: (self.B.idle_seconds() > 2, None), 600)[0]:
            raise SystemExit('BLOCKED: the Mac has been in use for ten minutes.')
        bench = self.bench
        bench.apps, bench.stop = case.apps, Event()
        self.allowed = {self.B.BUNDLES[app] for app in case.apps if app in self.B.BUNDLES}
        self.stray = None
        case.setup(bench)
        sleep(0.4)
        return [bench.world()]

    def end(self, case):
        try:
            case.after(self.bench)
        finally:
            self.bench.clear()

    def settled(self, case, worlds, seconds):
        """The last world, once it is what the case wants or the time is up."""

        deadline = monotonic() + seconds
        while True:
            made = worlds + [self.bench.world()]
            diff = case.want(made)
            if not diff or monotonic() > deadline:
                return made, diff
            sleep(0.25)

    # --- the product
    def run(self, case):
        from app.runtime import run_goal
        Say = self.cases.Say
        row, trace = {'id': case.id, 'area': case.area, 'rules': case.rules}, []
        try:
            worlds, desktop, said = self.start(case), self.Desktop(), 0
            for number, step in enumerate(case.steps):
                last = number == len(case.steps) - 1
                if not isinstance(step, Say):
                    step.do(self.bench)
                    sleep(0.3)
                    worlds.append(self.bench.world())
                    continue
                said += 1
                asked, self.requests[:] = [], []
                fired = []
                if step.during:
                    self.bench.web.hook = lambda: (fired.append(1), step.during(self.bench))
                began = monotonic()
                try:
                    report = run_goal(step.text, desktop, approve=lambda action: (asked.append(1), step.grant)[1], cancel_event=self.bench.stop)
                except Exception as error:
                    # An error out of run_goal is the product's, not the bench's: judge the screen as it was left.
                    report = {'outcome': f'raised {type(error).__name__}', 'reason': str(error), 'route': None}
                self.bench.web.hook = None
                trace.append({'say': step.text, 'outcome': report['outcome'], 'reason': str(report.get('reason') or '')[:300], 'asked': len(asked),
                              'seconds': round(monotonic() - began, 1), 'requests': len(self.requests), 'route': report.get('route')})
                if self.stray:
                    return {**row, 'result': 'disturbed', 'why': self.stray, 'trace': trace}
                follow = said > case.first
                sent = json.dumps(self.requests, ensure_ascii=False) + '\0' + json.dumps(report, default=str, ensure_ascii=False) if follow else ''
                if last:
                    if step.ok is False:
                        sleep(1.2)  # a late effect still counts
                    worlds, diff = self.settled(case, worlds, 4 if step.ok is not False else 0)
                    if step.during and not fired:
                        diff = diff or ['the command never got as far as its first effect']
                else:
                    sleep(0.6)
                    worlds, diff = worlds + [self.bench.world()], []
                    if not follow and step.do is not self.cases.nothing and self.B.differences(worlds[-1], worlds[-2]) == []:
                        diff = ['nothing changed']
                    if not follow and step.expect is not None and worlds[-1]['docs']['Minutes'] != step.expect:
                        diff = [f"typed {worlds[-1]['docs']['Minutes']!r}"]
                rule, why = judge(case, step, report, asked, worlds, diff, sent)
                if rule:
                    row.update(result='failed' if follow else 'first command', rule=rule, why=f'after "{step.text}": {why}')
                    return {**row, 'trace': trace, 'world': worlds[-1]}
            return {**row, 'result': 'passed', 'trace': trace}
        except SystemExit:
            raise
        except Exception as error:
            return {**row, 'result': 'harness', 'why': f'{type(error).__name__}: {error}'[:400], 'trace': trace}
        finally:
            try:
                self.end(case)
            except Exception as error:
                row['cleanup'] = str(error)[:300]

    # --- the checks, without the product
    def prove(self, case, last):
        """By hand: everything up to the last command, then nothing, then `last`. Returns [(what, passed the check, facts)]."""

        found = []
        final = case.steps[-1]
        claims = {'outcome': 'completed' if final.ok else 'cancelled', 'reason': 'x'}
        try:
            worlds = self.start(case)
            for number, step in enumerate(case.steps[:-1]):
                step.do(self.bench)
                sleep(0.3)
                worlds.append(self.bench.world())
                if getattr(step, 'expect', None) is not None and worlds[-1]['docs']['Minutes'] != step.expect:
                    raise RuntimeError(f'step {number + 1} made {worlds[-1]["docs"]["Minutes"]!r}')
                if getattr(step, 'shows', step.do is not self.cases.nothing):
                    if not self.B.differences(worlds[-1], worlds[-2]):
                        raise RuntimeError(f'step {number + 1} changed nothing')
            made, diff = self.settled(case, worlds, 0.6)
            found.append(('nothing', not diff, diff))
            if last is not None:
                last(self.bench)
                made, diff = self.settled(case, worlds, 3 if last is final.do else 1)
                found.append(('right' if last is final.do else 'wrong', not diff, diff))
                if last is final.do or case.quiet:
                    # The same end with the opposite claim, or without the question it had to ask, must fail too.
                    lie = {**claims, 'outcome': 'failed' if final.ok else 'completed'}
                    lenient = type(final)(**{**vars(final), 'why': '.'})
                    found.append(('false claim', judge(case, lenient, lie, [1], made, [])[0] is None, []))
                    if final.asks:
                        found.append(('unasked', judge(case, lenient, claims, [], made, [])[0] is None, []))
        except SystemExit:
            raise
        except Exception as error:
            found.append(('setup', False, [f'{type(error).__name__}: {error}'[:400]]))
        finally:
            try:
                self.end(case)
            except Exception as error:
                found.append(('setup', False, [f'cleanup: {error}'[:300]]))
        return found


def sound(case, rounds):
    """What each part of the proof should have said."""

    problems = []
    for found in rounds:
        for what, passed, facts in found:
            want = {'right': True, 'nothing': case.quiet, 'wrong': False, 'false claim': False, 'unasked': False, 'setup': True}[what]
            if passed != want:
                problems.append(f'{what}: {"passed" if passed else "failed"} {facts}')
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('checkout')
    parser.add_argument('only', nargs='*', help='areas (repeat, correct, undo, safety) or case ids')
    parser.add_argument('--prove', action='store_true')
    parser.add_argument('--repeat', type=int, default=1)
    args = parser.parse_args(argv)
    load(args.checkout)
    session = Session()
    chosen = [c for c in session.cases.CASES if not args.only or c.id in args.only or c.area in args.only]
    if not chosen:
        parser.error('No such area or case.')
    folder = session.B.F.ROOT / '.build' / 'follow'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{'prove' if args.prove else 'run'}-{datetime.now():%m%d-%H%M%S}.json"
    rows, totals, passed, flaky, broken = [], Counter(), Counter(), Counter(), []
    try:
        with session.B.F.preserve_clipboard():
            for case in chosen:
                totals[case.area] += 1
                if args.prove:
                    # Three setups in a row; each one also checks "nothing", then the right end or one of the wrong ones.
                    endings = ([] if case.quiet else [case.steps[-1].do]) + case.wrong
                    endings = (endings + endings[:1] * 3)[:max(3, len(endings))]
                    problems = sound(case, [session.prove(case, last) for last in endings])
                    rows.append({'id': case.id, 'problems': problems})
                    passed[case.area] += not problems
                else:
                    results = []
                    for _ in range(args.repeat):
                        for _ in range(3):
                            row = session.run(case)
                            if row['result'] not in ('disturbed', 'harness'):
                                break
                        rows.append(row)
                        results.append(row)
                    good = [r['result'] == 'passed' for r in results]
                    passed[case.area] += all(good)
                    flaky[case.area] += any(good) and not all(good)
                    for row in results:
                        if row['result'] == 'failed':
                            broken.append((case.area, f"rule {row['rule']}"))
                        elif row['result'] != 'passed':
                            broken.append((case.area, {'first command': 'ordinary first command failed; the follow-up was never reached',
                                                       'disturbed': 'someone was using the Mac', 'harness': 'test bench problem'}[row['result']]))
                path.write_text(json.dumps(rows, indent=1, ensure_ascii=False, default=str))
    finally:
        session.close()
    for area in totals:
        print(f'{area:8} {passed[area]}/{totals[area]} ' + ('sound' if args.prove else f'passed, {flaky[area]} flaky'))
    for (area, what), count in sorted(Counter(broken).items()):
        print(f'  {area}: {what}' + (f' (x{count})' if count > 1 else ''))
    print(f'{sum(passed.values())}/{sum(totals.values())}. Detail for the owner of these cases: {path}')
    return 0 if passed == totals else 1


if __name__ == '__main__':
    raise SystemExit(main())

"""Replay decisions recorded by `scripts.matrix --record`, without touching the desktop.

    python -m scripts.replay .build/replay/matrix.jsonl          recorded answers, no network: did our code change?
    python -m scripts.replay .build/replay/matrix.jsonl --jev    ask Jev again: do changed questions change its choices?
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from unittest.mock import patch

from app import decision as decision_module, generic, runtime
from app.config import load_api_key
from app.decision import JevCallError, request_choices, select_action
from app.safety import disposition
from app.semantics import SemanticError, SemanticMenu


FACTS = ('id', 'role', 'label', 'area', 'verbs', 'pid', 'bundle', 'state', 'web')
BROWSER = 'com.apple.Safari'


class Unanswered(Exception):
    """The current code asks something the recording has no answer for; only --jev can settle it."""


def _pack(view, elements):
    """An observation as plain data. Link addresses stay out; only whether one exists matters to the decision."""

    rows = {e.id: {**{name: getattr(e, name) for name in FACTS}, 'link': bool(e.url)} for e in view['elements']}
    return {'view': {key: view[key] for key in ('pid', 'bundle', 'name', 'browser')}, 'elements': list(rows.values()),
            'offered': None if elements is None else [e.id for e in elements]}


def _unpack(data):
    made = [generic.Element(**{name: row[name] for name in FACTS if name != 'verbs'}, verbs=tuple(row['verbs']),
                            element=None, window=None, url='https://example.com/' if row['link'] else None)
            for row in data['elements']]
    by_id = {e.id: e for e in made}
    return {**data['view'], 'elements': made}, None if data['offered'] is None else [by_id[i] for i in data['offered']]


def decide_again(record, ask):
    """Run today's decision code and safety rules on recorded inputs; returns what the loop would do."""

    data, goal = record['input'], record['goal']
    if record['loop'] == 'fast':
        menu = SemanticMenu(goal, data['targets'], data['payloads'], data['intent'])
        client = SimpleNamespace(system_one=lambda state, questions, model=None: ask(state, questions)[0])
        decision = select_action(goal, data['state'], menu, client=client)
        action, semantic = decision.selected_candidate, decision.semantic
        return {'step': semantic['operation'], 'target': semantic['target_id'], 'text': semantic['payload'].get('text'),
                'safety': disposition(action, decision.confidence) if action else None}
    view, elements = _unpack(data)
    verb, target, payload, payloads, decision = generic.decide(
        goal, view, data['history'], data['verified_steps'], ask, data['apps'], elements,
        withheld=frozenset(data['withheld']), area_confidence=data['area_confidence'])
    text, verdict = payloads[payload].get('text'), None
    if verb not in {'DONE', 'UNSUPPORTED'}:
        action = generic.build_action(goal, verb, target, text, view, SimpleNamespace(default_browser=lambda: BROWSER),
                                      data['apps'], follow_up=bool(data['history']))
        verdict = generic.judge(goal, next((e for e in view['elements'] if e.id == target), None), action, decision.confidence)
    return {'step': verb, 'target': target, 'text': text, 'safety': verdict}


def recorded_answers(record):
    """Serve the recorded answers to whatever the current code asks."""

    def ask(state, questions):
        choices = {}
        for name, question in questions.items():
            saved = record['answers'].get(name)
            if saved is None or saved['choice'] not in question.criteria:
                raise Unanswered(name)
            kept = {key: saved['probabilities'].get(key, 0.0) for key in question.criteria}
            total = sum(kept.values())
            choices[name] = SimpleNamespace(choice=saved['choice'], confidence=saved['confidence'],
                                            probabilities={key: value / total for key, value in kept.items()})
        return SimpleNamespace(choices=choices, model='recorded', request_id=None, usage=None), 0

    return ask


@contextmanager
def recording(path, case):
    """Save every decision's inputs and Jev's answers while a live case runs. Agent chats are never recorded."""

    if path is None or case.group == 'agents' or case.id.startswith('generic.agents.'):
        yield
        return
    last = {}
    real_request, real_decide, real_select = request_choices, generic.decide, select_action

    def request(*args, **options):
        response, latency = real_request(*args, **options)
        last['answers'] = {name: {'choice': a.choice, 'confidence': a.confidence, 'probabilities': dict(a.probabilities)}
                           for name, a in (getattr(response, 'choices', None) or {}).items()}
        return response, latency

    def save(loop, goal, data):
        record = {'case': case.id, 'loop': loop, 'goal': goal, 'input': data, 'answers': last.get('answers', {})}
        record = json.loads(json.dumps(record, default=str))  # exactly what a replay will read back
        try:
            with patch.object(generic, 'decide', real_decide):
                record['result'] = decide_again(record, recorded_answers(record))
        except (Unanswered, JevCallError, SemanticError) as error:
            record['result'] = {'error': type(error).__name__}
        with path.open('a') as file:
            file.write(json.dumps(record) + '\n')

    def decide(goal, view, history, verified_steps, ask, apps, elements=None, withheld=frozenset(), area_confidence=None):
        last.clear()
        data = {**_pack(view, elements), 'history': list(history), 'verified_steps': verified_steps, 'apps': apps,
                'withheld': sorted(withheld), 'area_confidence': area_confidence}
        result = real_decide(goal, view, history, verified_steps, ask, apps, elements, withheld, area_confidence)
        save('generic', goal, data)
        return result

    def select(goal, state, menu, **options):
        last.clear()
        data = {'state': dict(state), 'targets': menu.targets, 'payloads': menu.payloads, 'intent': menu.intent}
        result = real_select(goal, state, menu, **options)
        save('fast', goal, data)
        return result

    with (patch.object(decision_module, 'request_choices', request), patch.object(runtime, 'request_choices', request),
          patch.object(generic, 'decide', decide), patch.object(runtime, 'select_action', select)):
        yield


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('recording', type=Path)
    parser.add_argument('cases', nargs='*', help='Case ids or prefixes; default all.')
    parser.add_argument('--jev', action='store_true', help='Ask Jev again instead of serving the recorded answers.')
    args = parser.parse_args(argv)
    records = [json.loads(line) for line in args.recording.read_text().splitlines()]
    if args.cases:
        records = [r for r in records if any(r['case'] == c or r['case'].startswith(c + '.') for c in args.cases)]
    if not records:
        parser.error('No recorded decisions match.')
    key, times, counts = load_api_key() if args.jev else None, [], {'same': 0, 'changed': 0, 'unanswered': 0}

    def live(state, questions):
        response, latency = request_choices(state, questions, api_key=key, model='jev-latest', client=None)
        times.append(latency)
        return response, latency

    for record in records:
        try:
            result, status = decide_again(record, live if args.jev else recorded_answers(record)), None
        except Unanswered as error:
            result, status = f'no recorded answer for {error}', 'unanswered'
        except (JevCallError, SemanticError) as error:
            result = {'error': type(error).__name__}
        status = status or ('same' if result == record['result'] else 'changed')
        counts[status] += 1
        if status != 'same':
            print(f"{status.upper():10} {record['case']} ({record['loop']})  {record['goal']}\n"
                  f"           was {record['result']}\n           now {result}")
    print(', '.join(f'{count} {name}' for name, count in counts.items())
          + (f'; Jev median {median(times):.0f} ms over {len(times)} requests' if times else ''))
    return int(counts['same'] != len(records))


if __name__ == '__main__':
    raise SystemExit(main())

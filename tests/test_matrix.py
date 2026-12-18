"""Offline CI checks for the shared catalog and the transcript → decision → execution loop."""

from dataclasses import replace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.commands import LOCAL, SELECTIONS, vocabulary
from app.decision import TypeSafeClient
from app.desktop import AppState, DesktopState, MacDesktop
from app.interactions import command_actions
from app.runtime import route, spoken_goal
from app.safety import blocked_goal
from app.semantics import required_workflow_operations
from app.text_input import NativeText, TextField
from scripts.matrix import RecordingClient, RecordingDesktop, evaluate, main, run_case, select, vocabulary_store
from scripts.generic_loop import generic_cases
from scripts.scenarios import SANITY, catalog


EDITOR = AppState('TextEdit', 'com.apple.TextEdit', 1)
FINDER = AppState('Finder', 'com.apple.finder', 2)
CODEX = AppState('ChatGPT', 'com.openai.codex', 3)
CLAUDE = AppState('Claude', 'com.anthropic.claudefordesktop', 4)


class Desktop(RecordingDesktop):
    """Keep real menu construction and target validation. Replay only OS observations and effects."""

    def __init__(self):
        self.active = EDITOR
        self.effects = []
        self.apps = (EDITOR, FINDER, CODEX, CLAUDE)
        self.applications = [(a.name, a.bundle_id, (a.name.casefold(),)) for a in self.apps]
        self.workspace = SimpleNamespace(URLForApplicationWithBundleIdentifier_=lambda bundle:
                                         bundle in {a.bundle_id for a in self.apps} or None)
        self.text = NativeText(equal=lambda a, b: a is b)
        self.text.read = lambda node, name: ['ProseMirror'] if name == 'AXDOMClassList' else None
        self.field = TextField('field_0', 1, EDITOR.bundle_id, 'AXTextArea', 'Body', True, True,
                               True, True, '', (0, 0), object(), object())

    def observe(self):
        fields, info = (), {}
        if self.active == EDITOR:
            fields = (self.field,)
        elif self.active in (CLAUDE, CODEX):
            box = replace(self.field, pid=self.active.pid, bundle_id=self.active.bundle_id, value='\n')
            fields = (box,)
            if self.active == CODEX:
                fields += (replace(box, id='field_1', focused=False, value=None),)
                info['scan_limit_reached'] = True
        return DesktopState(self.active, self.apps, True, True, fields, info)

    def recheck(self, action, before):
        return self.snapshot()

    def execute(self, action):
        self.effects.append(action.kind)
        if action.kind in ('OPEN_APP', 'FOCUS_APP'):
            self.active = next(app for app in self.apps if app.bundle_id == action.parameters['bundle_identifier'])
        elif action.kind == 'TYPE_TEXT':
            text = action.parameters['text']
            self.field = replace(self.field, value=text, selection=(len(text), 0))
        else:
            raise AssertionError(action.kind)


class MatrixContract(unittest.TestCase):
    def setUp(self):
        self.cases = {case.id: case for case in catalog()}
        self.desktop = Desktop()
        self.enterContext(vocabulary_store())

    def test_catalog_routes(self):
        """Check every declared transcript against production normalization and operation recognition."""

        for case in catalog():
            with self.subTest(case=case.id), vocabulary_store():
                for command in case.before:
                    if command.startswith('learn '):
                        vocabulary(command, save=True)
                raw = case.transcript.replace('{Email}', '4').replace('{Matrix Details}', '7')
                goal = spoken_goal(raw, self.desktop)
                self.assertTrue(goal)
                goal = vocabulary(goal)
                self.assertEqual(blocked_goal(goal), case.policy == 'blocked')
                if case.policy == 'blocked':
                    continue
                if case.route == 'LOCAL':
                    self.assertIn(goal.casefold(), LOCAL)
                    continue
                if goal.casefold() in SELECTIONS:
                    goal = SELECTIONS[goal.casefold()][1]
                if case.route == 'SHARE_SELECTION':
                    if case.id == 'safety.selection_agent_deny':
                        self.assertEqual(required_workflow_operations(goal), {'TYPE_TEXT', 'KEYBOARD_ACTION'})
                        self.assertEqual(command_actions(goal), ['enter'])
                    elif case.id == 'safety.selection_notes_deny':
                        self.assertEqual(required_workflow_operations(goal), {'CREATE_NOTE', 'TYPE_TEXT'})
                    else:
                        self.assertEqual(required_workflow_operations(goal), {'SEARCH_WEB'})
                    continue
                actions = case.route.split()
                keys = [item for item in actions if item.islower()]
                self.assertEqual(command_actions(goal), keys)
                expected = {item for item in actions if item.isupper()} - {'APP', 'FOCUS_APP'}
                expected.update('SCROLL' if key.startswith('scroll_') else 'KEYBOARD_ACTION' for key in keys)
                self.assertEqual(required_workflow_operations(goal), expected)

    def test_every_case_has_its_route(self):
        """Which loop starts each of the 206 catalog commands. A change here is a routing change."""

        # These begin on the old loop, which hands over when it finds nothing.
        handed = {'search.reddit', 'search.wikipedia', 'search.new_tab', 'search.find_on_page', 'search.first_result',
                  'youtube.open_then_search', 'browser.link_new_tab', 'agents.copy_reply', 'agents.scroll_chat',
                  'agents.settings', 'files.downloads', 'files.list_view', 'system.bluetooth', 'system.second_one'}
        for case in catalog() + generic_cases():
            with self.subTest(case=case.id), vocabulary_store():
                for command in case.before:
                    if command.startswith('learn '):
                        vocabulary(command, save=True)
                front = FINDER if case.group == 'finder' else EDITOR
                self.desktop.frontmost = lambda: SimpleNamespace(bundleIdentifier=lambda: front.bundle_id)
                goal = spoken_goal(case.transcript.replace('{Email}', '4').replace('{Matrix Details}', '7'), self.desktop)
                chosen = route(goal, self.desktop)
                if case.policy == 'blocked':
                    self.assertEqual(chosen, 'blocked')
                elif case.route == 'LOCAL':
                    self.assertEqual(chosen, 'local')
                elif case.group == 'generic':
                    self.assertEqual(chosen, 'fast' if case.id.removeprefix('generic.') in handed else 'generic')
                else:
                    self.assertIn(chosen, {'fast', 'click'})

    def test_slices_and_resume(self):
        """Rerun a partial checkpoint without repeating already proven cases."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'trace.json'
            cases = catalog()
            self.assertEqual(len(cases), len(self.cases))
            self.assertEqual(set(SANITY), {c.id for c in select(cases, ['sanity'], path)})
            self.assertRaises(ValueError, select, cases, ['text', 'typo'], path)
            ids = [c.id for c in select(cases, ['browser.chrome', 'browser.chrome.next_tab'], path)]
            self.assertEqual(ids, [key for key in self.cases if key.startswith('browser.chrome.')])
            path.write_text(json.dumps({'planned': ids, 'runs': [
                {'id': ids[0], 'stage': 'pass'}, {'id': ids[1], 'stage': 'effect'}]}))
            self.assertEqual(ids[1:], [c.id for c in select(cases, ['failed'], path)])

    def replay(self, name, decisions, *, check=None):
        """Inject responses at the SDK boundary and keep the production request audit."""

        desktop = self.desktop
        fixtures = SimpleNamespace(web=SimpleNamespace(base='http://matrix.localhost'), directory='/fixture',
                                   move_fixture_caret=None)

        def respond(state, questions, **options):
            op, target, payload = decisions.pop(0)
            chosen = {'operation': op, f'target_{op}': target, 'payload': payload}
            choices = {}
            for key, q in questions.items():
                selection = chosen.get(key, next(iter(q.criteria)))
                choices[key] = SimpleNamespace(choice=selection, confidence=1.0,
                                               probabilities={k: float(k == selection) for k in q.criteria})
            return SimpleNamespace(choices=choices, model='offline', request_id='ci',
                                   usage=SimpleNamespace(input_tokens=1, output_tokens=1))

        client = object.__new__(RecordingClient)
        client.bounds = (1, 10, 5)
        case = replace(self.cases[name], requires='', setup=lambda f: None,
                       check=lambda f, _: (check(desktop) if check else False, None))
        with (patch.object(MacDesktop, 'snapshot', desktop.observe),
              patch.object(TypeSafeClient, 'system_one', side_effect=respond),
              patch('scripts.matrix.NSWorkspace') as workspace, patch('scripts.matrix.wait_for', lambda fn, _: fn())):
            workspace.sharedWorkspace.return_value.runningApplications.return_value = [
                SimpleNamespace(bundleIdentifier=lambda a=a: a.bundle_id) for a in desktop.apps]
            row = run_case(case, fixtures, desktop, client=client)
        self.assertNotIn(row['stage'], ('harness', 'setup'), row)
        return row

    def test_verified_effect_and_wrong_target(self):
        row = self.replay('desktop.switch_app', [('FOCUS_APP', FINDER.bundle_id, 'none')],
                          check=lambda d: d.active == FINDER)
        self.assertEqual(row['stage'], 'pass', row)
        self.assertEqual(self.desktop.effects, ['FOCUS_APP'])
        self.assertEqual(row['requests'][0]['active'], EDITOR.bundle_id)
        self.assertEqual(evaluate(self.cases[row['id']], dict(row, matched=False)), 'effect')
        self.assertNotEqual(evaluate(self.cases[row['id']], dict(row, verified=False)), 'pass')
        self.desktop.active = EDITOR
        invalid = self.replay('desktop.switch_app', [('FOCUS_APP', 'invented', 'none')])
        self.assertEqual(invalid['stage'], 'decision', invalid)
        self.assertEqual(self.desktop.effects, ['FOCUS_APP'])

    def test_vocabulary_reaches_jev_and_preserves_dictation(self):
        for name in ('open_codex', 'joined'):
            self.desktop.active = EDITOR
            row = self.replay('vocabulary.' + name, [('FOCUS_APP', CODEX.bundle_id, 'none')],
                              check=lambda d: d.active == CODEX)
            self.assertEqual(row['stage'], 'pass', row)
            self.assertEqual(row['requests'][0]['transcript'], 'Open Codex')
        self.desktop.active = EDITOR
        row = self.replay('vocabulary.literal', [('TYPE_TEXT', 'field_0', 'span_0')],
                          check=lambda d: d.field.value == 'Code Ex')
        self.assertEqual(row['stage'], 'pass', row)
        self.assertEqual(row['requests'][0]['transcript'], 'type "Code Ex"')

    def test_preparation_loops_with_fresh_context(self):
        self.desktop.active = FINDER
        row = self.replay('vocabulary.switch_type',
                          [('FOCUS_APP_FOR_TEXT', EDITOR.bundle_id, 'span_0'), ('TYPE_TEXT', 'field_0', 'span_0')],
                          check=lambda d: d.active == EDITOR and d.field.value == 'Text Eddy')
        self.assertEqual(row['stage'], 'pass', row)
        self.assertEqual([r['active'] for r in row['requests']], [FINDER.bundle_id, EDITOR.bundle_id])
        self.assertEqual(row['requests'][1]['previous'], ['FOCUS_APP_FOR_TEXT'])
        self.assertEqual(self.desktop.effects, ['FOCUS_APP', 'TYPE_TEXT'])

    def test_agent_focus_is_insufficient(self):
        """Replay the observed empty newline and truncated two-editor tree. Never credit focus alone."""

        for name, app in [('claude', CLAUDE), ('codex', CODEX)]:
            self.desktop.active = EDITOR
            with self.subTest(app=name), patch('app.verification.monotonic', side_effect=[0, 5]):
                row = self.replay(f'agents.{name}.draft', [('FOCUS_APP_FOR_TEXT', app.bundle_id, 'span_0')])
                self.assertNotEqual(row['stage'], 'pass', row)
                self.assertEqual(row['observations'][-1]['app'], app.bundle_id, row)
                self.assertEqual(row['observations'][-1]['fields'][0]['value'], 'newline')
                self.assertEqual(bool(row['observations'][-1]['scan_limit']), app == CODEX)

    def test_runner_checkpoint_and_retry(self):
        """Exercise CLI selection, nonzero exit, disk traces and retry without network or desktop effects."""

        blocked = replace(self.cases['safety.blocked_credential'], setup=lambda f: None,
                          check=lambda f, _: (not self.desktop.effects, None))
        supervised = self.cases['notes.create']
        with (tempfile.TemporaryDirectory() as directory,
              patch('scripts.matrix.AX.AXIsProcessTrusted', return_value=True),
              patch('scripts.matrix.load_api_key', return_value='offline'),
              patch('scripts.matrix.preserve_clipboard'),
              patch('scripts.matrix.RecordingDesktop', return_value=self.desktop),
              patch('scripts.matrix.Fixtures') as fixtures,
              patch('scripts.matrix.sys.stdin.isatty', return_value=False),
              patch('scripts.matrix.catalog', return_value=[blocked, supervised]),
              redirect_stdout(io.StringIO())):
            fixtures.return_value.web.base = 'http://matrix.localhost'
            path = Path(directory) / 'trace.json'
            self.assertEqual(main(['--report', str(path)]), 1)
            report = json.loads(path.read_text())
            self.assertEqual([r['stage'] for r in report['runs']], ['pass', 'required'])
            self.assertEqual(main(['failed', '--report', str(path)]), 1)
            self.assertEqual(json.loads(path.read_text())['planned'], [supervised.id])
            self.assertEqual(json.loads(path.with_suffix('.previous.json').read_text()), report)
            self.assertEqual(main(['safety', '--report', str(path)]), 0)
            self.assertEqual(fixtures.return_value.close.call_count, 3)

    def test_local_block(self):
        row = self.replay('safety.blocked_credential', [], check=lambda d: not d.effects)
        self.assertEqual(row['stage'], 'pass', row)
        self.assertFalse(row['requests'])

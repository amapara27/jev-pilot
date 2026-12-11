"""Strict v0.4 release gate: deps, compile, offline suite vs. the v0.3 baseline, hardening contract, optional native matrix.

`python -m scripts.v04_gate --record-baseline` once on unchanged code, then `python -m scripts.v04_gate` after each section.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE, REPORT = ROOT / ".build/v04-baseline.json", ROOT / ".build/v04-gate.json"
HARDENING = "test_hardening_e2e"
# Existing tests whose assertions a plan item deliberately changed; they must still pass. Reported, never excused.
INTENDED_CHANGES: dict[str, str] = {
    "test_speech_e2e.SpeechToActionEndToEnd.test_draft_reuses_only_exact_final_text_and_reobserves_stale_caret":
        "R1: the live Jev call runs on the single Jev worker, not the main thread",
    "test_workflow_e2e.WorkflowEndToEnd.test_scoped_heads_and_bounded_pre_effect_recovery":
        "R9: a link that lands on another URL in the same window (redirect) verifies as link_navigation_observed",
    "test_workflow_e2e.WorkflowEndToEnd.test_generic_app_controls_use_the_same_observe_decide_loop":
        "R8: the fake new document now opens in a new window like TextEdit; an unfocused in-place rebuild no longer verifies; "
        "P1: an unnamed 'Perform Unknown Task' control is no longer offered for 'press New Document' (was: offered, then rejected)",
    "test_matrix_routing_e2e.MatrixRoutingEndToEnd.test_risky_commands_ask_except_safari_tabs_and_terminal_input_is_denied":
        "S2: cut and close_tab no longer ask by name; new matrix cases registered; "
        "v0.4: close tab never asks in Chrome and Helium either, so Edge now shows the general rule",
    "test_matrix_routing_e2e.MatrixRoutingEndToEnd.test_requested_clicks_skip_prompts_except_committing_labels":
        "S3/S4: added committing-word and link-destination rows (assertions only added)",
    "test_interactions_e2e.InputActionsEndToEnd.test_yes_keeps_risky_interaction_prompts_in_text_and_voice":
        "S2: cut, Chrome close tab and generic Enter now run without a prompt (name kept for baseline continuity)",
    "test_interactions_e2e.InputActionsEndToEnd.test_ordered_menu_commands_and_approval":
        "S2: cut no longer asks, so both approval answers complete and approval is never consulted",
    "test_matrix_routing_e2e.MatrixRoutingEndToEnd.test_every_matrix_goal_routes_to_its_command":
        "Harness C: new matrix cases registered; the locally blocked case must stay blocked",
    "listen callers (speech, interactions, web, workflow, packaging tests)":
        "S1: --listen is push-to-talk by default, so tests that drive continuous listening pass --always-on",
}
# unittest -v prints "test_x (module.Class.test_x)", optionally a docstring line, then " ... status".
LINE = re.compile(r"^test\w+ \(([\w.]+)\)(?:\n[^\n]*?)? \.\.\. (ok|FAIL|ERROR|skipped|expected failure|unexpected success)", re.M)


def suite() -> dict[str, str]:
    """Run the full offline suite and return {module.Class.test: ok|fail|error|skipped}."""

    run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
                         cwd=ROOT, capture_output=True, text=True)
    results = {name: status.split()[0].lower() for name, status in LINE.findall(run.stderr)}
    if not results:
        raise SystemExit(f"Could not parse unittest output:\n{run.stderr[-2000:]}")
    return results


def pins() -> list[str]:
    problems = []
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        if "==" in line and not line.lstrip().startswith("#"):
            name, pinned = (part.strip() for part in line.split(";")[0].split("=="))
            installed = version(name.split("[")[0])
            if installed != pinned:
                problems.append(f"{name} pinned {pinned}, installed {installed}")
    check = subprocess.run([sys.executable, "-m", "pip", "check"], capture_output=True, text=True)
    return problems + ([check.stdout.strip()] if check.returncode else [])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record-baseline", action="store_true")
    parser.add_argument("--native", action="store_true", help="Also run the native matrix: sanity phase, then new phase (AX-trusted Terminal only).")
    args = parser.parse_args(argv)
    (ROOT / ".build").mkdir(exist_ok=True)

    if args.record_baseline:
        results = {name: status for name, status in suite().items() if HARDENING not in name}
        BASELINE.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
        print(f"Baseline: {len(results)} tests, {sum(s == 'ok' for s in results.values())} ok -> {BASELINE}")
        return 0

    report = {"steps": {}}

    def step(name, problems):
        report["steps"][name] = problems
        print(f"[{'PASS' if not problems else 'FAIL'}] {name}" + "".join(f"\n    {item}" for item in problems))
        return not problems

    ok = step("dependencies", pins())
    compiled = subprocess.run([sys.executable, "-m", "compileall", "-q", "app", "scripts", "tests"], cwd=ROOT,
                              capture_output=True, text=True)
    ok = step("compile", [compiled.stdout + compiled.stderr] if compiled.returncode else []) and ok
    if not BASELINE.exists():
        return step("baseline", ["Missing; run with --record-baseline on unchanged code first."]) and 1
    baseline, results = json.loads(BASELINE.read_text()), suite()
    regressions = [f"{name}: baseline {before}, now {results.get(name, 'missing')}" for name, before in baseline.items()
                   if results.get(name) != before]
    regressions += [f"{name}: new skip" for name, status in results.items()
                    if status == "skipped" and HARDENING not in name and baseline.get(name) != "skipped"]
    ok = step("offline suite vs baseline", regressions) and ok
    contract = {name.rsplit(".", 1)[1]: status for name, status in results.items() if HARDENING in name}
    ok = step("hardening contract", [f"{name}: {status}" for name, status in sorted(contract.items()) if status != "ok"]
              or ([] if contract else ["no hardening tests found"])) and ok
    report["intended_changes"] = INTENDED_CHANGES
    report["contract"] = contract

    native = [sys.executable, "-m", "scripts.native_matrix", "--report", ".build/native-v04-gate.json"]
    if args.native:
        ok = step("native matrix", [] if subprocess.run(native, cwd=ROOT).returncode == 0 else ["see .build/native-v04-gate.json"]) and ok
    else:
        print("[SKIP] native matrix; run in an AX-trusted Terminal:\n    " + " ".join(native[1:]).replace(sys.executable, "python"))
    report["passed"] = ok
    REPORT.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Gate {'PASSED' if ok else 'FAILED'} -> {REPORT}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

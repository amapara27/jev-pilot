"""Check offline that every native-matrix command still routes to its intended operation and approval."""

import json
from pathlib import Path
import unittest

from app.interactions import InteractionTarget, command_actions
from app.models import ActionCandidate
from app.safety import blocked_goal, disposition, requires_confirmation
from app.semantics import SemanticMenu, required_workflow_operations
from scripts.native_matrix import cases


# Matrix cases that aren't keyboard/scroll commands route through these workflow operations instead.
OPERATIONS = {"type_text": {"TYPE_TEXT"}, "open_app": set(), "open_website": {"OPEN_WEBSITE"},
              "google_search": {"SEARCH_WEB"}, "finder_search": {"SEARCH"},
              "caret_drift_validation": {"TYPE_TEXT"}, "caret_drift_executor": {"TYPE_TEXT"},
              "agent_button": {"PRESS_CONTROL"},
              "named_link": {"PRESS_CONTROL"}, "named_button": {"PRESS_CONTROL"}, "ambiguous_click": {"PRESS_CONTROL"},
              "switch_app": set(), "youtube_search": {"SEARCH_WEB"}, "youtube_first": {"SEARCH_WEB"},
             "new_document": {"PRESS_CONTROL"}, "new_document_typed": {"PRESS_CONTROL", "TYPE_TEXT"}, "cancel_mid_jev": {"TYPE_TEXT"},
              "click_labels_private": {"PRESS_CONTROL", "TYPE_TEXT"}, "runnable_file": {"SELECT_ITEM", "OPEN_ITEM"},
              **{name: {"PRESS_CONTROL"} for name in (
                  "rebuild_unverified", "link_redirect", "link_slow", "whole_word_click", "committing_label",
                  "disguised_logout", "panel_deny", "panel_approve")}}
# v0.4 S2: no command asks by name any more (was cut and close_tab); low confidence still asks.
MANDATORY_APPROVAL = set()
# User preference (2026-12-02): new/close tab never prompt in Safari, nor close tab in Chrome or Helium, even at low confidence.
SAFARI_UNPROMPTED = {"new_tab", "close_tab"}


def interaction(command, bundle="com.apple.Safari"):
    """Resolve a grounded interaction target the way semantics.py hands it to safety."""

    facts = InteractionTarget(id="interaction_0", command=command, pid=1, bundle=bundle,
                              element=None, window=None, focused=None).provider_target()
    kind = "SCROLL" if command.startswith("scroll_") else "KEYBOARD_ACTION"
    return ActionCandidate("interaction_0", kind, {"bundle_identifier": bundle, "command": command,
                                                   "requires_confirmation": facts["requires_confirmation"]}, command)


class MatrixRoutingEndToEnd(unittest.TestCase):
    def test_every_matrix_goal_routes_to_its_command(self):
        records = []
        for case in cases():
            with self.subTest(case.name):
                commands = command_actions(case.goal)
                required = required_workflow_operations(case.goal)
                self.assertEqual(blocked_goal(case.goal), case.blocked)
                if case.blocked:
                    continue
                if case.name in {"type_then_enter", "agent_prompt"}:
                    self.assertEqual((commands, required), (["enter"], {"TYPE_TEXT", "KEYBOARD_ACTION"}))
                elif case.name in OPERATIONS:
                    self.assertEqual(required, OPERATIONS[case.name])
                    self.assertEqual(commands, [])
                else:
                    self.assertEqual(commands, [case.expects])
                    self.assertEqual(required, {"SCROLL" if case.expects.startswith("scroll_") else "KEYBOARD_ACTION"})
                records.append({"case": case.name, "goal": case.goal, "commands": commands, "required": sorted(required)})
        Path(".build").mkdir(exist_ok=True)
        Path(".build/matrix-routing-e2e.json").write_text(json.dumps(records, indent=2))

    def test_risky_commands_ask_except_safari_tabs_and_terminal_input_is_denied(self):
        for case in cases():
            if case.name in OPERATIONS or case.blocked:
                continue
            with self.subTest(case.name):
                # Edge shows the general rules; close tab in Chrome and Helium joined Safari's exemption.
                action = interaction(case.expects, "com.microsoft.edgemac")
                mandatory = case.expects in MANDATORY_APPROVAL
                self.assertEqual(requires_confirmation(action), mandatory)
                # Even full confidence cannot skip a mandatory approval.
                self.assertEqual(disposition(action, 1.0), "confirm" if mandatory else "allow")
                self.assertEqual(disposition(action, 0.5), "confirm")
                safari = interaction(case.expects)
                expected = "allow" if case.expects in SAFARI_UNPROMPTED else disposition(action, 0.5)
                self.assertEqual(disposition(safari, 0.5), expected)
                for browser in ("com.google.Chrome", "net.imput.helium"):
                    self.assertEqual(disposition(interaction(case.expects, browser), 0.5),
                                     "allow" if case.expects == "close_tab" else "confirm")
        for command in ("paste", "undo", "copy"):
            self.assertEqual(disposition(interaction(command, "com.apple.Terminal"), 1.0), "deny")

    def test_requested_clicks_skip_prompts_except_committing_labels(self):
        def press(goal, label, bundle="com.apple.Safari", url=None):
            menu = SemanticMenu(goal, {"control_0": {"scope": "control", "label": label, "bundle_identifier": bundle,
                                                     "url": url, "in_web": url is not None}},
                                {"none": {"id": "none"}})
            return menu.resolve("PRESS_CONTROL", "control_0", "none")[1]

        # (goal, label, expected disposition at low confidence)
        for goal, label, expected in [
            ("click on the ESPN video", "ESPN video", "allow"),
            ("press Watch now", "Watch now", "allow"),
            ("click Send", "Send", "confirm"),
            ("click Sign out", "Sign out", "confirm"),
            ("click Delete", "Delete", "deny"),
            ('type "click" here', "ESPN video", "confirm"),  # quoted words aren't a click request
            ("open the ESPN video", "ESPN video", "confirm"),  # no click request: unfamiliar control asks
            ("press New Document", "Perform Unknown Task", "confirm"),  # pressed control isn't the one named
            ("click Allow", "Allow", "confirm"),  # v0.4 S3: permission grants commit
            ("click Add to cart", "Add to cart", "confirm"),
        ]:
            with self.subTest(goal=goal):
                self.assertEqual(disposition(press(goal, label), 0.5), expected)
        # v0.4 S4: a link's local destination is checked like its label, and never reaches Jev.
        for url, expected in [("https://example.com/page/2", "allow"), ("https://example.com/logout", "confirm"),
                              ("https://example.com/account/delete", "deny")]:
            with self.subTest(url=url):
                self.assertEqual(disposition(press("click Next", "Next", url=url), 0.99), expected)
        self.assertEqual(disposition(press("click Cancel", "Cancel", "com.apple.Terminal"), 1.0), "deny")


if __name__ == "__main__":
    unittest.main()

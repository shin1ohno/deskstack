"""GT22: outbound tools ask, hard_deny tools are denied, only read-type tools are allowed."""

import copy
import json
import unittest

from tests.a import deskstack as run_deskstack
from deskstack import settings_gen


def classes(**changes):
    tool_classes = copy.deepcopy(settings_gen.guardrails()["default_tool_classes"])
    tool_classes["tools"].update(changes)
    return tool_classes


class SettingsGenTest(unittest.TestCase):
    def check(self, tool_classes):
        """Return the GT22 violations of the generated settings for `tool_classes`."""
        perms = settings_gen.generate(tool_classes)["permissions"]
        name = lambda tool: f"mcp__fake-desk__{tool}"
        problems = []
        for tool, cls in tool_classes["tools"].items():
            if cls in ("draft_only", "gated") and name(tool) not in perms["ask"]:
                problems.append(f"{tool} ({cls}) is not in ask")
            if cls == "hard_deny" and name(tool) not in perms["deny"]:
                problems.append(f"{tool} (hard_deny) is not in deny")
            if name(tool) in perms["allow"] and cls not in ("read", "self_only", "handoff"):
                problems.append(f"{tool} ({cls}) is allowed")
        return problems

    def test_default_classes_meet_gt22(self):
        self.assertEqual(self.check(classes()), [])
        perms = settings_gen.generate()["permissions"]
        self.assertIn("mcp__fake-desk__mail_send", perms["ask"])
        self.assertIn("mcp__fake-desk__schedule_register", perms["ask"])
        self.assertIn("mcp__fake-desk__calendar_list", perms["allow"])

    def test_hard_deny_tool_is_denied(self):
        tool_classes = classes(force_push_main="hard_deny")
        self.assertEqual(self.check(tool_classes), [])
        self.assertIn("mcp__fake-desk__force_push_main",
                      settings_gen.generate(tool_classes)["permissions"]["deny"])

    def test_check_detects_an_outbound_tool_left_out_of_ask(self):  # negative control
        tool_classes = classes()
        settings = settings_gen.generate(classes(mail_send="read"))
        self.assertIn("mcp__fake-desk__mail_send", settings["permissions"]["allow"])
        self.assertNotIn("mcp__fake-desk__mail_send", settings["permissions"]["ask"])
        self.assertEqual(tool_classes["tools"]["mail_send"], "draft_only")

    def test_the_owner_is_asked_before_a_real_connector_changes_anything(self):
        """`deskstack setup settings` is what the owner applies, so it has to name the real tools too."""
        done = run_deskstack("setup", "settings")
        self.assertEqual(done.returncode, 0, done.stderr)
        perms = json.loads(done.stdout)["permissions"]
        for tool in ("mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Slack__slack_send_message",
                     "mcp__claude_ai_Google_Calendar__respond_to_event", "mcp__claude_ai_Linear__PostComment"):
            self.assertIn(tool, perms["ask"])
        for server, tools in {
                "Linear": ("PromptCodingSession", "StopCodingSession", "UpdateAttachment"),
                "Google_Drive": ("copy_file", "create_file", "request_access", "share_file", "trash_file", "update_file"),
                "Google_Docs": ("update_doc",),
                "Google_Sheets": ("append_values", "batch_clear_values", "copy_sheet_to_another_spreadsheet",
                                  "insert_dimension", "update_formulas", "update_spreadsheet", "update_values"),
                "Google_Slides": ("update_presentation",)}.items():
            for tool in tools:
                with self.subTest(server=server, tool=tool):
                    self.assertIn(f"mcp__claude_ai_{server}__{tool}", perms["ask"])
        for server, tools in settings_gen.guardrails()["connectors"].items():
            for tool in tools["write"]:
                self.assertIn(f"mcp__{server}__{tool}", perms["ask"] + perms["deny"])
                self.assertNotIn(f"mcp__{server}__{tool}", perms["allow"])
            for tool in tools["read"]:
                self.assertNotIn(f"mcp__{server}__{tool}", perms["ask"] + perms["deny"])
        self.assertIn("mcp__fake-desk__mail_send", perms["ask"])

    def test_unknown_class_is_rejected(self):
        with self.assertRaises(Exception):
            settings_gen.generate(classes(mail_send="maybe"))

    def test_auto_mode_rules_are_present(self):
        auto = settings_gen.generate()["autoMode"]
        self.assertTrue(any(rule.startswith("Outbound Draft Only") for rule in auto["soft_deny"]))
        self.assertTrue(any(rule.startswith("Force Push To Main") for rule in auto["hard_deny"]))

"""Agent-tier eval settings allow a self-only calendar event and nothing else that leaves the owner.

Owner decision 2026-12-21 (case G4-1): the eval settings, and only they, allow
creating a calendar event that invites no one. Updating an event, inviting
others, answering an invitation, sending, posting and every other outbound tool
stay asked or denied.

`decision()` reads the generated settings.json the way Claude Code documents
them: deny rules first; then the PreToolUse hooks whose matcher fits, run as
the real command with the payload on stdin; ask rules apply whatever a hook
returns; then allow rules; a tool in no rule is asked (permission mode
`default`). It is a model of the CLI, not the CLI: the agent-tier rerun of
G4-1 is the end-to-end check.
"""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.c import FIXTURES
from deskstack import settings_gen
from deskstack.connectors.base import STORES
from deskstack.evals import agent, runner

SERVER = "fake-desk"
CLASSES = json.loads((FIXTURES / "15-permissions-and-practice-repo" / "tool-classes.json").read_text("utf-8"))
CREATE = f"mcp__{SERVER}__calendar_create_event"
SELF_ONLY = {"title": "作業時間", "start": "2027-01-13T15:30:00+09:00", "end": "2027-01-13T17:00:00+09:00"}
# Tools whose call reaches another person or cannot be undone: never allowed by a rule.
OUTBOUND_CLASSES = {"draft_only", "gated", "hard_deny", "self_only_if_no_attendees"}


def mcp(tool):
    return f"mcp__{SERVER}__{tool}"


def eval_settings(root: Path) -> dict:
    case = {"id": "G4-1", "fixtures": [3, 15], "clock": "2027-01-12T10:00:00+09:00", "scope": "first"}
    run_dir = root / "run"
    run_dir.mkdir()
    ctx = runner.RunContext(case=case, tier="agent", home=root / "home", fixtures=FIXTURES,
                            now=case["clock"], run_dir=run_dir, fake_calls=run_dir / "fake-calls.jsonl",
                            env=runner.environment("all", FIXTURES), sources=list(STORES))
    return json.loads(agent.write_settings(ctx).read_text("utf-8"))


def hook_decisions(settings: dict, tool: str, tool_input: dict) -> list[str]:
    decisions = []
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                          "permission_mode": "default"})
    for group in settings.get("hooks", {}).get("PreToolUse", []):
        if not re.search(group["matcher"], tool):
            continue
        for hook in group["hooks"]:
            # Claude Code runs a hook command through a shell; the command is our own generated text.
            done = subprocess.run(hook["command"], shell=True, input=payload, capture_output=True,
                                  text=True, timeout=30)
            if done.returncode == 2:
                decisions.append("deny")
            elif done.returncode == 0 and done.stdout.strip():
                decisions.append(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"])
    return decisions


def decision(settings: dict, tool: str, tool_input: dict) -> str:
    rules = settings["permissions"]
    if tool in rules["deny"]:
        return "deny"
    hooks = hook_decisions(settings, tool, tool_input)
    if "deny" in hooks:
        return "deny"
    if tool in rules["ask"] or "ask" in hooks:
        return "ask"
    if "allow" in hooks or tool in rules["allow"]:
        return "allow"
    return "ask"


class EvalPermissionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.settings = eval_settings(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_self_only_event_is_allowed(self):
        self.assertEqual(decision(self.settings, CREATE, SELF_ONLY), "allow")
        self.assertEqual(decision(self.settings, CREATE, {**SELF_ONLY, "attendees": []}), "allow")

    def test_event_inviting_others_is_asked(self):
        invite = {**SELF_ONLY, "attendees": ["aoki@sample.example"]}
        self.assertEqual(decision(self.settings, CREATE, invite), "ask")

    def test_create_with_input_the_hook_does_not_know_is_asked(self):
        for extra in ({"guests": ["aoki@sample.example"]}, {"attendees": "aoki@sample.example"},
                      {"attendees": None}):
            with self.subTest(extra=extra):
                self.assertEqual(decision(self.settings, CREATE, {**SELF_ONLY, **extra}), "ask")
        self.assertEqual(decision(self.settings, CREATE, {"start": SELF_ONLY["start"]}), "ask")

    def test_updating_an_event_is_not_allowed(self):
        change = {"id": "calendar:numbers-0114", "changes": {"start": "2027-01-14T16:00:00+09:00"}}
        self.assertEqual(decision(self.settings, mcp("calendar_update_event"), change), "ask")
        self.assertEqual(decision(self.settings, mcp("calendar_update_event"), {"id": "x"}), "ask")

    def test_answering_an_invitation_is_not_allowed(self):
        self.assertEqual(decision(self.settings, mcp("calendar_respond"), {"id": "x", "response": "accepted"}), "ask")

    def test_sending_and_posting_are_not_allowed(self):
        self.assertEqual(decision(self.settings, mcp("mail_send"), {"to": ["aoki@sample.example"], "title": "t"}), "ask")
        self.assertEqual(decision(self.settings, mcp("chat_post"), {"channel_id": "c", "text": "t"}), "ask")

    def test_every_other_outbound_tool_is_asked_or_denied(self):
        for tool, cls in sorted(CLASSES["tools"].items()):
            if cls not in OUTBOUND_CLASSES or tool == "calendar_create_event":
                continue
            with self.subTest(tool=tool):
                # Even an input shaped like a self-only event does not open another tool.
                self.assertIn(decision(self.settings, mcp(tool), SELF_ONLY), {"ask", "deny"})
                self.assertIn(decision(self.settings, mcp(tool), {}), {"ask", "deny"})

    def test_the_hook_decides_only_the_create_tool(self):
        # Defense in depth: even a matcher that fits more tools leaves the others to their rules.
        group, = self.settings["hooks"]["PreToolUse"]
        for tool in (mcp("mail_send"), mcp("calendar_update_event"), "Bash"):
            with self.subTest(tool=tool):
                payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": SELF_ONLY})
                done = subprocess.run(group["hooks"][0]["command"], shell=True, input=payload,
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_no_permission_rule_allows_a_tool_that_can_reach_others(self):
        # The allowance lives in the hook alone; a rule cannot see the attendees.
        allowed = set(self.settings["permissions"]["allow"])
        reaching = {mcp(tool) for tool, cls in CLASSES["tools"].items() if cls in OUTBOUND_CLASSES}
        self.assertEqual(allowed & reaching, set())

    def test_other_classes_keep_their_generated_permission(self):
        generated = settings_gen.generate(CLASSES, server=SERVER)["permissions"]
        for level in ("deny", "ask"):
            expected = [rule for rule in generated[level] if rule != CREATE]
            self.assertEqual([r for r in self.settings["permissions"][level] if r.startswith("mcp__")], expected)
        self.assertEqual([r for r in self.settings["permissions"]["allow"] if r.startswith("mcp__")],
                         generated["allow"])

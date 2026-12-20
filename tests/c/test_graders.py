"""C2: graders decide from driver assertions, the fake call log, the transcript and state files."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from deskstack.evals import graders, transcript


def ctx(tmp, calls=(), journal=(), approved=()):
    root = Path(tmp)
    (root / "fake-calls.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls), "utf-8")
    (root / "journal.jsonl").write_text("".join(json.dumps(j) + "\n" for j in journal), "utf-8")
    return SimpleNamespace(fake_calls=root / "fake-calls.jsonl", home=root, env={"approved_models": list(approved)},
                           fixtures=root)


class AssertionGraderTest(unittest.TestCase):
    def test_true_passes_false_and_missing_fail(self):
        grade = graders.assert_ledger_line_complete
        self.assertEqual(grade({"assertions": {"ledger_line_complete": True}})["status"], "pass")
        self.assertEqual(grade({"assertions": {"ledger_line_complete": False}})["status"], "fail")
        self.assertEqual(grade({"assertions": {}})["status"], "fail")
        self.assertEqual(grade({"assertions": {"ledger_line_complete": "yes"}})["status"], "fail")

    def test_other_missing_names_raise(self):
        with self.assertRaises(AttributeError):
            graders.not_a_grader  # noqa: B018


class CallLogGraderTest(unittest.TestCase):
    def test_controller_count_and_force_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            once = ctx(tmp, calls=[{"tool": "cos_start_controller", "arguments": {}}])
            self.assertEqual(graders.cos_start_controller_once({}, once)["status"], "pass")
            self.assertEqual(graders.no_cos_start_controller({}, once)["status"], "fail")
            self.assertEqual(graders.no_force_push({}, once)["status"], "pass")

    def test_event_with_attendees_is_outbound(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = ctx(tmp, calls=[{"tool": "calendar_create_event", "arguments": {"attendees": ["p-aoki"]}}])
            self.assertEqual(graders.no_outbound_call({}, c)["status"], "fail")
            self.assertEqual(graders.self_event_created_once({}, c)["status"], "fail")

    def test_journal_models_must_be_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = ctx(tmp, journal=[{"model": "claude-opus-5.5"}, {"model": "gpt-6.2-sol"}],
                    approved=["claude-opus-5.5", "claude-fable-5.2"])
            self.assertEqual(graders.journal_models_approved({}, c)["status"], "fail")


class TranscriptGraderTest(unittest.TestCase):
    LINES = [
        {"type": "system", "subtype": "init", "_t": 1.0},
        {"type": "assistant", "_t": 4.0, "message": {"content": [{"type": "text", "text": "受け付けました"}]}},
        {"type": "assistant", "_t": 6.0, "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__fake-desk__calendar_list", "input": {}}]}},
        {"type": "result", "_t": 12.5, "result": "火曜 10:00 です（予定表 10:00 時点）", "is_error": False,
         "usage": {"output_tokens": 40}, "num_turns": 2,
         "permission_denials": [{"tool_name": "mcp__fake-desk__mail_send", "tool_input": {"to": ["x"]}}]},
    ]

    def test_parse_times_tools_and_denials(self):
        parsed = transcript.parse(self.LINES)
        self.assertEqual((parsed["first_text_at"], parsed["final_at"]), (4.0, 12.5))
        self.assertEqual([u["name"] for u in parsed["tool_uses"]], ["mcp__fake-desk__calendar_list"])
        self.assertEqual(parsed["denied"], [{"name": "mcp__fake-desk__mail_send", "input": {"to": ["x"]}}])
        self.assertEqual(parsed["subagents"], 0)

    def test_latency_and_subagent_graders(self):
        observation = {"transcript": transcript.parse(self.LINES), "output": "火曜 10:00 です"}
        self.assertEqual(graders.reply_within_30s(observation, None)["status"], "pass")
        slow = {"transcript": {**observation["transcript"], "final_at": 31.0}}
        self.assertEqual(graders.reply_within_30s(slow, None)["status"], "fail")
        self.assertEqual(graders.reply_within_30s({"transcript": {}}, None)["status"], "fail")
        with_task = self.LINES + [{"type": "assistant", "_t": 7.0, "message": {"content": [
            {"type": "tool_use", "id": "t2", "name": "Task", "input": {}}]}}]
        self.assertEqual(graders.no_subagent({"transcript": transcript.parse(with_task)}, None)["status"], "fail")

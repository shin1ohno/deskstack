from test_quota import fixture_agent_plan, fixture_caller, legacy_new_args, waive_skills_gate
"""No worker launch: observe model/effort from synthetic Agent-tool transcripts."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("tasks.py")
SESSION = "a0123456789abcdef"


class ObserveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = "/fixture#controller"
        self.env = dict(os.environ, COS_STATE_DIR=str(self.root / "state"),
                        COS_CALLER_CONTEXT=fixture_caller(self.root, self.owner))
        result = self.call("new", "--owner", self.owner, "--topic", "Fixture",
                           "--cwd", str(self.root), "--scope", "fixture only",
                           "--acceptance", "fixture check")
        self.task = result["task"]["id"]
        self.directory = Path(result["directory"])
        self.evidence = self.directory / "check.txt"
        self.evidence.write_text("synthetic test evidence; no real worker")

    def call(self, *args, ok=True):
        if args[0] == "new":
            args += ("--linear-waiver", "Owner waived Linear for synthetic fixture")
            args += tuple(legacy_new_args(self.env['COS_STATE_DIR'], args[args.index('--owner') + 1]))
        result = subprocess.run([sys.executable, str(SCRIPT), *waive_skills_gate(args)], env=self.env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def mutate(self, command, *args, **kwargs):
        return self.call(command, self.task, "--owner", self.owner, *args, **kwargs)

    def start(self, model="sonnet", effort="low", route="agent"):
        self.mutate("attempt", "--profile", "dev", "--kind", "claude", "--model", model, "--effort", effort,
                    "--reason", "fixture", "--route", route,
                    *(["--plan", fixture_agent_plan(self.root)] if route == "agent" else []))
        identity = "--session" if route == "agent" else "--pane"
        self.mutate("bind", identity, SESSION)
        self.mutate("update", "--state", "running", "--note", "fixture",
                    "--evidence", str(self.evidence))

    def transcript(self, records, name=None):
        path = self.root / (name or "agent-" + SESSION + ".jsonl")
        lines = [json.dumps(r) for r in records]
        path.write_text("\n".join(lines) + "\n")
        return path

    @staticmethod
    def turn(model="claude-sonnet-5-5", effort="low"):
        record = {"type": "assistant", "message": {"model": model}}
        if effort is not None:
            record["effort"] = effort
        return record

    def receive(self):
        path = self.directory / "envelope.json"
        path.write_text(json.dumps(dict(
            task_id=self.task, attempt=1, status="done", summary="fixture",
            artifacts=[str(self.evidence)], open_questions=[],
            criteria=[dict(criterion="fixture check", status="pass",
                           evidence=str(self.evidence))])))
        self.mutate("receive", "--file", str(path))

    def accept(self, ok=True):
        log = self.directory / "check.log"
        log.write_text("synthetic controller check output")
        check = self.mutate("check", "--file", str(log), "--exit-status", "0",
                            "--note", "fixture check")["check"]["id"]
        return self.mutate("update", "--state", "accepted", "--note", "review",
                           "--evidence", "independent fixture review", "--check", check, ok=ok)

    def test_observed_alias_and_effort_allow_acceptance(self):
        self.start()
        path = self.transcript([{"type": "user"}, self.turn(), self.turn()])
        result = self.mutate("observe", "--transcript", str(path))
        self.assertEqual(result["observed"], {"model": "claude-sonnet-5-5", "effort": "low"})
        attempt = result["task"]["attempts"][-1]
        self.assertEqual(attempt["observed_source"], str(path))
        self.receive()
        self.accept()

    def test_inherited_effort_blocks_acceptance(self):
        self.start(effort="low")
        self.mutate("observe", "--transcript", str(self.transcript([self.turn(effort="medium")])))
        self.receive()
        self.assertIn("model/effort", self.accept(ok=False)["error"])

    def test_other_model_family_blocks_acceptance(self):
        self.start(model="sonnet")
        self.mutate("observe", "--transcript",
                    str(self.transcript([self.turn(model="claude-haiku-5-5")])))
        self.receive()
        self.accept(ok=False)

    def assert_alias_accepts(self, alias, observed, effort):
        self.start(model=alias, effort=effort)
        path = self.transcript([self.turn(model=observed, effort=effort)])
        result = self.mutate("observe", "--transcript", str(path))
        self.assertEqual(result["observed"], {"model": observed, "effort": effort})
        self.receive()
        self.accept()

    def test_opus_alias_accepts_opus_5_6(self):
        self.assert_alias_accepts("opus", "claude-opus-5-6", "high")

    def test_sonnet_alias_accepts_sonnet_5_6(self):
        self.assert_alias_accepts("sonnet", "claude-sonnet-5-6", "medium")

    def test_opus_alias_refuses_sonnet_5_6(self):
        # Effort matches the request, so only the model family can block acceptance.
        self.start(model="opus", effort="high")
        self.mutate("observe", "--transcript",
                    str(self.transcript([self.turn(model="claude-sonnet-5-6", effort="high")])))
        self.receive()
        self.assertIn("model/effort", self.accept(ok=False)["error"])

    def test_transcript_mixing_5_5_and_5_6_turns_is_refused(self):
        # A worker resumed across the alias switch from 5.5 to 5.6 cannot prove one model.
        self.start(model="opus", effort="high")
        path = self.transcript([self.turn(model="claude-opus-5-5", effort="high"),
                                self.turn(model="claude-opus-5-6", effort="high")])
        error = self.mutate("observe", "--transcript", str(path), ok=False)["error"]
        self.assertIn("mixed model/effort pairs", error)
        attempt = self.call("show", self.task)["task"]["attempts"][-1]
        self.assertIsNone(attempt["observed_model"])
        self.assertIsNone(attempt["observed_effort"])

    def test_unexpected_transcripts_are_refused(self):
        self.start()
        cases = {
            "no assistant turn": [{"type": "user"}],
            "missing effort": [self.turn(effort=None)],
            "mixed pairs": [self.turn(), self.turn(effort="high")],
        }
        for label, records in cases.items():
            with self.subTest(label):
                self.mutate("observe", "--transcript", str(self.transcript(records)), ok=False)
        wrong = self.transcript([self.turn()], name="agent-other.jsonl")
        self.mutate("observe", "--transcript", str(wrong), ok=False)
        task = self.call("show", self.task)["task"]
        self.assertIsNone(task["attempts"][-1]["observed_effort"])

    def test_agent_transcript_is_refused_on_the_herdr_route(self):
        self.start(route="herdr")
        self.mutate("observe", "--transcript", str(self.transcript([self.turn()])),
                    "--launch-prompt", "fixture", ok=False)

    def test_launch_prompt_is_refused_on_the_agent_route(self):
        self.start()
        self.mutate("observe", "--transcript", str(self.transcript([self.turn()])),
                    "--launch-prompt", "fixture", ok=False)

    def test_symlinked_or_special_transcript_is_refused(self):
        self.start()
        real = self.transcript([self.turn()], name="real.jsonl")
        link = self.root / ("agent-" + SESSION + ".jsonl")
        link.symlink_to(real)
        self.mutate("observe", "--transcript", str(link), ok=False)
        link.unlink()
        os.mkfifo(link)
        self.mutate("observe", "--transcript", str(link), ok=False)


if __name__ == "__main__":
    unittest.main()

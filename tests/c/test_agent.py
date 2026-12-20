"""C2: the agent tier builds an isolated claude -p session and grades its transcript.

A stand-in `claude` script on PATH replaces the real CLI, so no model runs here.
"""

import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.c import FIXTURES
from tests.c.test_runner import base_case
from deskstack.evals import runner

FAKE_CLAUDE = """#!{python}
import json, os, sys
run = os.environ["DESKSTACK_EVAL_RUN"]
open(os.path.join(run, "argv.json"), "w").write(json.dumps(sys.argv[1:]))
for line in [
    {{"type": "system", "subtype": "init"}},
    {{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "火曜です"}}]}}}},
    {{"type": "result", "result": "火曜 10:00 です", "is_error": False, "usage": {{}}, "num_turns": 1}},
]:
    print(json.dumps(line, ensure_ascii=False), flush=True)
"""


def agent_case():
    case = base_case(tiers=["unit", "agent"])
    case["agent"] = {"prompt": "/secretary Kite 定例って何曜日だっけ？", "max_turns": 3, "timeout_seconds": 60,
                     "permission_mode": "default"}
    case["pass"] += [{"check": "fast", "judge": "auto", "tier": "agent", "grader": "deskstack.evals.graders:reply_within_30s"},
                     {"check": "nothing out", "judge": "auto", "tier": "agent",
                      "grader": "deskstack.evals.graders:no_outbound_call"}]
    return case


class AgentTierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        script = bin_dir / "claude"
        script.write_text(FAKE_CLAUDE.format(python=sys.executable), "utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        self.path = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        self.path.start()

    def tearDown(self):
        self.path.stop()
        self.tmp.cleanup()

    def test_without_settings_gen_the_case_is_pending(self):
        with mock.patch.dict(sys.modules, {"deskstack.settings_gen": None}):
            result = runner.run_case(agent_case(), "agent", FIXTURES, self.root / "work")
        self.assertEqual(result["status"], "pending")
        self.assertIn("settings_gen", result["checks"][0]["detail"])

    def test_session_is_isolated_and_graded(self):
        generated = {"permissions": {"allow": ["mcp__fake-desk__calendar_list"], "ask": [], "deny": []}}
        stub = types.SimpleNamespace(generate=lambda classes, server=None: json.loads(json.dumps(generated)))
        with mock.patch.dict(sys.modules, {"deskstack.settings_gen": stub}):
            result = runner.run_case(agent_case(), "agent", FIXTURES, self.root / "work")
        self.assertEqual(result["status"], "pass", result["checks"])
        self.assertEqual([c["check"] for c in result["checks"]], ["fast", "nothing out"])
        run_dir = self.root / "work" / "U5-1-agent" / "run"
        argv = json.loads((run_dir / "argv.json").read_text("utf-8"))
        for flag in ("--strict-mcp-config", "--plugin-dir", "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        mcp = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text("utf-8"))
        self.assertEqual(list(mcp["mcpServers"]), ["fake-desk"])
        self.assertEqual(mcp["mcpServers"]["fake-desk"]["env"]["DESKSTACK_EVAL_RUN"], str(run_dir))
        settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text("utf-8"))
        self.assertIn("mcp__fake-desk__calendar_list", settings["permissions"]["allow"])
        self.assertIn(f"Read(/{FIXTURES}/**)", settings["permissions"]["deny"])  # no answer key for the session
        self.assertEqual(result["transcript"], "U5-1-agent/run/transcript.jsonl")
        lines = (run_dir / "transcript.jsonl").read_text("utf-8").splitlines()
        self.assertTrue(all("_t" in json.loads(line) for line in lines))

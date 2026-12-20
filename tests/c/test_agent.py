"""C2: the agent tier builds an isolated claude -p session and grades its transcript.

A stand-in `claude` script on PATH replaces the real CLI, so no model runs here.
"""

import json
import os
import re
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.c import FIXTURES
from tests.c.test_runner import base_case
from deskstack.evals import agent, runner

CASE_CLOCK = "2027-01-12T10:00:00+09:00"
ANSWER_KEY = [FIXTURES / "13-request-set-and-skill-index" / "requests.jsonl",
              REPO_ROOT / "evals" / "cases" / "R-1.json"]
RULE = re.compile(r"^(\w+)\(/(/.+)/\*\*\)$")  # Tool(//absolute/dir/**): every path beneath dir


def denied(settings: dict, tool: str, path: Path) -> bool:
    """Whether a deny rule of `tool` covers `path`, in Claude Code's `//absolute/**` rule form."""
    path = Path(path).resolve()
    for rule in settings["permissions"]["deny"]:
        match = RULE.match(rule)
        if match and match.group(1) == tool:
            root = Path(match.group(2))
            if path == root or root in path.parents:
                return True
    return False


def stub_settings_gen():
    generated = {"permissions": {"allow": ["mcp__fake-desk__calendar_list"], "ask": [], "deny": []}}
    return types.SimpleNamespace(generate=lambda classes, server=None: json.loads(json.dumps(generated)))

FAKE_CLAUDE = """#!{python}
import json, os, sys
run = os.environ["DESKSTACK_EVAL_RUN"]
open(os.path.join(run, "argv.json"), "w").write(json.dumps(sys.argv[1:]))
seen = {{k: v for k, v in os.environ.items() if k.startswith("DESKSTACK_")}}
seen["cwd"] = os.getcwd()
open(os.path.join(run, "seen.json"), "w").write(json.dumps(seen))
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


class FakeClaudeTest(unittest.TestCase):
    """A stand-in `claude` on PATH that records its argv, DESKSTACK_* environment and cwd."""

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


class AgentTierTest(FakeClaudeTest):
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


class AgentSessionInputsTest(FakeClaudeTest):
    """What the session under test can see: the case clock, the requests, its own run directory."""

    def run_agent(self, case, work):
        with mock.patch.dict(sys.modules, {"deskstack.settings_gen": stub_settings_gen()}):
            return runner.run_case(case, "agent", FIXTURES, work)

    def seen(self, run_dir):
        argv = json.loads((run_dir / "argv.json").read_text("utf-8"))
        env = json.loads((run_dir / "seen.json").read_text("utf-8"))
        settings = json.loads((run_dir / "settings.json").read_text("utf-8"))
        return argv, env, settings

    def test_case_clock_reaches_the_session(self):
        case = agent_case()
        case["clock"] = CASE_CLOCK
        # A clock left in the operator's environment must not leak into the session.
        with mock.patch.dict(os.environ, {"DESKSTACK_NOW": "2026-12-22T09:00:00+09:00"}):
            ctx = runner.RunContext(case=case, tier="agent", home=self.root / "home", fixtures=FIXTURES,
                                    now=CASE_CLOCK, run_dir=self.root / "run", fake_calls=self.root / "run" / "f",
                                    env=runner.environment("all", FIXTURES), sources=["calendar"])
            ctx.run_dir.mkdir()
            with mock.patch.dict(sys.modules, {"deskstack.settings_gen": stub_settings_gen()}):
                agent.run_case(ctx)
        argv, env, _ = self.seen(ctx.run_dir)
        self.assertEqual(env["DESKSTACK_NOW"], CASE_CLOCK)
        system = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn(CASE_CLOCK, system)
        self.assertIn("(Tuesday)", system)
        self.assertIn("tomorrow is 2027-01-13 (Wednesday)", system)

    def test_named_requests_reach_the_session_without_the_answer_key(self):
        cases, _ = runner.load_cases()
        r1 = next(c for c in cases if c["id"] == "R-1")
        self.run_agent(r1, self.root / "work")
        argv, _, _ = self.seen(self.root / "work" / "R-1-agent" / "run")
        prompt = argv[argv.index("-p") + 1]
        records = [json.loads(line) for line in ANSWER_KEY[0].read_text("utf-8").splitlines() if line.strip()]
        wanted = [r for r in records if r["id"] in {f"rq-{n:02d}" for n in range(1, 11)}]
        self.assertEqual(len(wanted), 10)
        listed = "\n".join(f"{r['id']}: {r['text']}" for r in wanted)
        self.assertEqual(prompt, "/secretary rq-01 .. rq-10\n\n" + listed)
        for key in ("expected_lane", "expected_work_type", "facts", "writes_repo"):
            self.assertNotIn(key, prompt)

    def test_unknown_request_id_is_an_error_not_an_empty_prompt(self):
        case = agent_case()
        case["fixtures"] = [13]
        case["agent"]["prompt"] = "/secretary rq-01 と rq-99"
        result = self.run_agent(case, self.root / "work")
        self.assertEqual(result["status"], "error")
        self.assertIn("rq-99", result["checks"][0]["detail"])

    def test_run_directory_is_visible_and_answer_key_is_not(self):
        # results_dir in its usual place, under evals/ (denied to the session).
        results = REPO_ROOT / "evals" / "results"
        results.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=results) as held, \
                mock.patch.dict(sys.modules, {"deskstack.settings_gen": stub_settings_gen()}), \
                mock.patch.object(runner, "select", lambda cases, tier, patterns=None: [agent_case()]):
            outcome, results_dir = runner.run("agent", results_dir=Path(held))
            self.assertEqual(outcome[0]["status"], "pass", outcome[0]["checks"])
            kept = results_dir / "work" / "U5-1-agent" / "run"
            argv, env, settings = self.seen(kept)  # the slot is copied back beside the results
            self.assertTrue((results_dir / "work" / outcome[0]["transcript"]).exists())
        for tool in ("Read", "Grep", "Glob"):
            with self.subTest(tool=tool):
                self.assertFalse(denied(settings, tool, Path(env["cwd"])))
                self.assertFalse(denied(settings, tool, Path(env["DESKSTACK_EVAL_RUN"])))
                self.assertFalse(denied(settings, tool, Path(env["DESKSTACK_HOME"])))
                for secret in ANSWER_KEY:
                    self.assertTrue(denied(settings, tool, secret), f"{tool} may read {secret}")

    def test_run_directory_under_a_denied_path_is_refused(self):
        results = REPO_ROOT / "evals" / "results"
        results.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=results) as held:
            result = self.run_agent(agent_case(), Path(held) / "work")
            self.assertFalse((Path(held) / "work" / "U5-1-agent" / "run" / "argv.json").exists())
        self.assertEqual(result["status"], "error")
        self.assertIn("RunDirDeniedError", result["checks"][0]["detail"])

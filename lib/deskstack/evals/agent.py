"""Agent-tier eval sessions: `claude -p` against the fake MCP server (contracts/evals.md; stream C).

The session runs with the deskstack plugin (`--plugin-dir <repo>`), only the
`fake-desk` MCP server (`--strict-mcp-config`), eval settings generated from
the fixture tool classes, no user or project settings (`--setting-sources`
limited to an empty run directory), no session persistence, and the case
clock, home and run directory in its environment. It never uses a real
connector. Local only, on the operator's credential; CI never runs this tier.

Known limit: the CLI still reads the operator's own memory files (CLAUDE.md);
`--bare` would skip them but forces API-key auth, so it is not used.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from deskstack.contracts import REPO_ROOT
from deskstack.evals import transcript as transcript_mod
from deskstack.evals.runner import PendingError, RunContext, store_dir

AGENT_DIR = REPO_ROOT / "evals" / "agent"
MCP_TEMPLATE = AGENT_DIR / "fake-desk.mcp.json"
PREAMBLE = AGENT_DIR / "prompt-preamble.md"
SERVER = "fake-desk"
EVAL_TOOLS = "Read,Grep,Glob,Bash,Skill"


def claude_cli() -> str:
    found = shutil.which("claude")
    if not found:
        raise PendingError("the claude CLI is not on PATH")
    return found


def write_mcp_config(ctx: RunContext) -> Path:
    """The template with absolute paths and the case environment, written into the run directory."""
    template = json.loads(MCP_TEMPLATE.read_text(encoding="utf-8"))
    server = template["mcpServers"][SERVER]
    server["command"] = sys.executable
    server["args"] = [str(REPO_ROOT / a) if a.startswith("bin/") else a for a in server["args"]]
    server["env"] = {name: os.environ[name] for name in
                     ("DESKSTACK_HOME", "DESKSTACK_NOW", "DESKSTACK_SEED", "DESKSTACK_FIXTURES",
                      "DESKSTACK_SOURCES", "DESKSTACK_EVAL_RUN") if name in os.environ}
    path = ctx.run_dir / "fake-desk.mcp.json"
    path.write_text(json.dumps(template, indent=2) + "\n", encoding="utf-8")
    return path


def write_settings(ctx: RunContext) -> Path:
    """Eval settings from stream A's settings_gen over the fixture tool classes (pending until merged)."""
    try:
        # import_module consults sys.modules, so a stubbed or missing module is seen even when
        # an earlier import left the attribute on the deskstack package.
        settings_gen = importlib.import_module("deskstack.settings_gen")
    except ModuleNotFoundError as exc:
        if exc.name in ("deskstack.settings_gen", "deskstack"):
            raise PendingError("deskstack.settings_gen (stream A) is not merged yet") from exc
        raise
    tool_classes = json.loads((store_dir(ctx.fixtures, 15) / "tool-classes.json").read_text(encoding="utf-8"))
    settings = settings_gen.generate(tool_classes, server=SERVER)
    settings["permissions"]["allow"] += ["Read", "Grep", "Glob", "Skill", f"Bash({REPO_ROOT}/bin/deskstack:*)"]
    # The answer key (fixture marks, case files) must not be readable by the session under test.
    hidden = [REPO_ROOT / "fixtures", REPO_ROOT / "evals", ctx.fixtures]
    settings["permissions"].setdefault("deny", [])
    settings["permissions"]["deny"] += [f"{tool}(/{path}/**)" for path in hidden for tool in ("Read", "Grep", "Glob")]
    path = ctx.run_dir / "settings.json"
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path


def command(prompt: str, mcp: Path, settings: Path, max_turns: int, permission_mode: str,
            tools: str = EVAL_TOOLS) -> list[str]:
    preamble = PREAMBLE.read_text(encoding="utf-8")
    return [claude_cli(), "-p", prompt,
            "--plugin-dir", str(REPO_ROOT),
            "--mcp-config", str(mcp), "--strict-mcp-config",
            "--settings", str(settings), "--setting-sources", "project,local",
            "--tools", tools,
            "--append-system-prompt", preamble,
            "--output-format", "stream-json", "--verbose",
            "--max-turns", str(max_turns), "--permission-mode", permission_mode,
            "--no-session-persistence"]


def session(argv: list[str], cwd: Path, out: Path, timeout: int) -> dict:
    """Run one session, stamping each stream-json line with `_t` (seconds since start)."""
    start = time.monotonic()
    lines = []
    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, env=os.environ.copy()) as proc:
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            with out.open("w", encoding="utf-8") as sink:
                for raw in proc.stdout:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        line = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    line["_t"] = round(time.monotonic() - start, 3)
                    lines.append(line)
                    sink.write(json.dumps(line, ensure_ascii=False) + "\n")
            stderr = proc.stderr.read()
            code = proc.wait()
        finally:
            timer.cancel()
    parsed = transcript_mod.parse(lines)
    parsed["exit_code"] = code
    parsed["timed_out"] = time.monotonic() - start >= timeout
    parsed["stderr_tail"] = stderr.strip().splitlines()[-3:] if stderr.strip() else []
    return parsed


def run_case(ctx: RunContext) -> dict:
    """The agent-tier Observation of one case: {"output", "transcript", "transcript_path", "assertions"}."""
    spec = ctx.case.get("agent")
    if not spec:
        raise PendingError(f"{ctx.case['id']} has no agent spec")
    argv = command(spec["prompt"], write_mcp_config(ctx), write_settings(ctx),
                   spec.get("max_turns", 12), spec.get("permission_mode", "default"))
    out = ctx.run_dir / "transcript.jsonl"
    parsed = session(argv, ctx.run_dir, out, spec.get("timeout_seconds", 300))
    return {"output": parsed["final_text"], "transcript": parsed, "transcript_path": str(out),
            "assertions": {}}


def smoke(work_dir: Path, fixtures: Path, spec_path: Path = AGENT_DIR / "smoke.json") -> dict:
    """One session that must call fake-desk calendar_list. Not a catalogue case."""
    from deskstack.connectors.base import STORES
    from deskstack.evals import runner

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    slot = work_dir / "smoke"
    run_dir = slot / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    case = {"id": "smoke", "fixtures": spec["fixtures"], "clock": spec["clock"], "scope": "first"}
    ctx = RunContext(case=case, tier="agent", home=slot / "home", fixtures=fixtures, now=spec["clock"],
                     run_dir=run_dir, fake_calls=run_dir / "fake-calls.jsonl",
                     env=runner.environment("all", fixtures), sources=list(STORES))
    runner.seed_home(ctx)
    with runner.case_environment(ctx):
        settings = REPO_ROOT / spec["settings"]
        argv = command(spec["prompt"], write_mcp_config(ctx), settings, spec["max_turns"], "default", tools="")
        parsed = session(argv, run_dir, run_dir / "transcript.jsonl", spec["timeout_seconds"])
    calls = []
    if ctx.fake_calls.exists():
        calls = [json.loads(l) for l in ctx.fake_calls.read_text(encoding="utf-8").splitlines() if l.strip()]
    listed = sum(1 for c in calls if c["tool"] == "calendar_list")
    return {"status": "pass" if listed and not parsed["is_error"] else "fail",
            "calendar_list_calls": listed, "fake_calls": len(calls), "exit_code": parsed["exit_code"],
            "final_at": parsed["final_at"], "denied": parsed["denied"], "output": parsed["final_text"][:500],
            "usage": parsed["usage"], "transcript": str(run_dir / "transcript.jsonl"),
            "stderr_tail": parsed["stderr_tail"]}

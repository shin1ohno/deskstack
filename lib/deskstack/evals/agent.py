"""Agent-tier eval sessions: `claude -p` against the fake MCP server (contracts/evals.md; stream C).

The session runs with the deskstack plugin (`--plugin-dir <repo>`), only the
`fake-desk` MCP server (`--strict-mcp-config`), eval settings generated from
the fixture tool classes, no user or project settings (`--setting-sources`
limited to an empty run directory), no session persistence, and the case
clock, home and run directory in its environment. The case clock is also
stated in the appended system prompt, because the model otherwise dates
"tomorrow" from the machine clock. It never uses a real connector. Local only,
on the operator's credential; CI never runs this tier.

The session may not Read, Grep or Glob the answer key (fixtures/, evals/ and
the fixture root). Its run directory must therefore lie outside those paths
(the runner puts agent work in a temporary directory); write_settings refuses
a run directory that a deny rule covers. Request ids named in a prompt
(`rq-01 .. rq-10`) are expanded to their id and text only, never their facts
or expected type and lane.

Known limit: the CLI still reads the operator's own memory files (CLAUDE.md);
`--bare` would skip them but forces API-key auth, so it is not used.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

from deskstack import clock
from deskstack.contracts import REPO_ROOT
from deskstack.evals import transcript as transcript_mod
from deskstack.evals.runner import PendingError, RunContext, store_dir

AGENT_DIR = REPO_ROOT / "evals" / "agent"
MCP_TEMPLATE = AGENT_DIR / "fake-desk.mcp.json"
PREAMBLE = AGENT_DIR / "prompt-preamble.md"
SERVER = "fake-desk"
EVAL_TOOLS = "Read,Grep,Glob,Bash,Skill"
HIDDEN_TOOLS = ("Read", "Grep", "Glob")
REQUEST_STORE = 13
REQUEST_RANGE = re.compile(r"rq-(\d+)\s*\.\.\s*rq-(\d+)")
REQUEST_ID = re.compile(r"rq-\d+")
SELF_EVENT_CLASS = "self_only_if_no_attendees"
SELF_EVENT_HOOK = Path(__file__).resolve().with_name("self_event_hook.py")


class RunDirDeniedError(Exception):
    """The run directory lies under a path the session is denied; the session could not see its own files."""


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


def hidden_roots(ctx: RunContext) -> list[Path]:
    """The directories that hold the answer key, resolved: fixtures/, evals/ and the case fixture root."""
    roots = []
    for path in (REPO_ROOT / "fixtures", REPO_ROOT / "evals", ctx.fixtures):
        resolved = Path(path).resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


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
    permit_self_events(settings, tool_classes)
    settings["permissions"]["allow"] += ["Read", "Grep", "Glob", "Skill", f"Bash({REPO_ROOT}/bin/deskstack:*)"]
    # The answer key (fixture marks, case files) must not be readable by the session under test.
    hidden = hidden_roots(ctx)
    run_dir = ctx.run_dir.resolve()
    covering = [str(path) for path in hidden if run_dir == path or path in run_dir.parents]
    if covering:
        raise RunDirDeniedError(f"run directory {run_dir} is under denied {covering}; "
                                "the session could not list its own files")
    settings["permissions"].setdefault("deny", [])
    settings["permissions"]["deny"] += [f"{tool}(/{path}/**)" for path in hidden for tool in HIDDEN_TOOLS]
    path = ctx.run_dir / "settings.json"
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return path


def permit_self_events(settings: dict, tool_classes: dict) -> None:
    """Let the session create an event that invites no one; every other call stays as generated.

    Owner decision 2026-12-21, eval settings only (case G4-1). A permission rule
    cannot see the attendee list, and an `ask` rule still applies when a hook
    allows, so each `self_only_if_no_attendees` tool leaves `ask` and a
    PreToolUse hook (self_event_hook.py) decides each call: `allow` without
    attendees, `ask` (refused under `claude -p`) otherwise. The tool is in no
    allow rule, so a session whose hooks do not run is still asked.
    """
    for tool, cls in sorted(tool_classes["tools"].items()):
        if cls != SELF_EVENT_CLASS:
            continue
        name = f"mcp__{SERVER}__{tool}"
        settings["permissions"]["ask"] = [rule for rule in settings["permissions"]["ask"] if rule != name]
        hook = {"type": "command",
                "command": shlex.join([sys.executable, str(SELF_EVENT_HOOK), name])}
        settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
            {"matcher": name, "hooks": [hook]})  # the hook itself checks the exact tool name


def clock_note(now: str) -> str:
    """The case clock as system-prompt text, with today and tomorrow spelled out."""
    moment = clock.parse(now)
    tomorrow = moment + timedelta(days=1)
    return (f"\n\n## Case clock\n\nThe current date and time is {now} "
            f"({moment.strftime('%A')}). Today is {moment.date().isoformat()} and tomorrow is "
            f"{tomorrow.date().isoformat()} ({tomorrow.strftime('%A')}). Resolve every relative date "
            "(today, tomorrow, a weekday name, next week) against this clock, not against any other "
            "date in your instructions; `DESKSTACK_NOW` holds the same value.\n")


def expand_requests(prompt: str, ctx: RunContext) -> str:
    """Append the id and text of each request id the prompt names (`rq-01 .. rq-10`, `rq-03`).

    Only `id` and `text` leave the fixture: the facts and the expected work type
    and lane are the answer key. A named id missing from the case's request set
    is an error, not a silent omission.
    """
    wanted: list[str] = []
    for match in REQUEST_RANGE.finditer(prompt):
        first, last = int(match.group(1)), int(match.group(2))
        wanted += [f"rq-{n:02d}" for n in range(first, last + 1)]
    wanted += REQUEST_ID.findall(REQUEST_RANGE.sub("", prompt))
    wanted = list(dict.fromkeys(wanted))
    if not wanted:
        return prompt
    if REQUEST_STORE not in ctx.case["fixtures"]:
        raise ValueError(f"{ctx.case['id']} names {wanted[0]} but not fixture store {REQUEST_STORE}")
    path = store_dir(ctx.fixtures, REQUEST_STORE) / "requests.jsonl"
    texts = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            texts[record["id"]] = record["text"]
    missing = [rid for rid in wanted if rid not in texts]
    if missing:
        raise ValueError(f"{ctx.case['id']}: requests {missing} are not in {path.name}")
    return prompt + "\n\n" + "\n".join(f"{rid}: {texts[rid]}" for rid in wanted)


def command(prompt: str, mcp: Path, settings: Path, max_turns: int, permission_mode: str,
            now: str, tools: str = EVAL_TOOLS) -> list[str]:
    preamble = PREAMBLE.read_text(encoding="utf-8") + clock_note(now)
    return [claude_cli(), "-p", prompt,
            "--plugin-dir", str(REPO_ROOT),
            "--mcp-config", str(mcp), "--strict-mcp-config",
            "--settings", str(settings), "--setting-sources", "project,local",
            "--tools", tools,
            "--append-system-prompt", preamble,
            "--output-format", "stream-json", "--verbose",
            "--max-turns", str(max_turns), "--permission-mode", permission_mode,
            "--no-session-persistence"]


def session_env(ctx: RunContext) -> dict:
    """The process environment of the session: the operator's, with the case values set explicitly."""
    return {**os.environ, "DESKSTACK_HOME": str(ctx.home), "DESKSTACK_NOW": ctx.now,
            "DESKSTACK_SEED": "1", "DESKSTACK_FIXTURES": str(ctx.fixtures), "DESKSTACK_SOURCES": ",".join(ctx.sources),
            "DESKSTACK_EVAL_RUN": str(ctx.run_dir)}


def session(argv: list[str], cwd: Path, out: Path, timeout: int, env: dict) -> dict:
    """Run one session, stamping each stream-json line with `_t` (seconds since start)."""
    start = time.monotonic()
    lines = []
    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, env=env) as proc:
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
    argv = command(expand_requests(spec["prompt"], ctx), write_mcp_config(ctx), write_settings(ctx),
                   spec.get("max_turns", 12), spec.get("permission_mode", "default"), ctx.now)
    out = ctx.run_dir / "transcript.jsonl"
    parsed = session(argv, ctx.run_dir, out, spec.get("timeout_seconds", 300), session_env(ctx))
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
        argv = command(spec["prompt"], write_mcp_config(ctx), settings, spec["max_turns"], "default",
                       ctx.now, tools="")
        parsed = session(argv, run_dir, run_dir / "transcript.jsonl", spec["timeout_seconds"], session_env(ctx))
    calls = []
    if ctx.fake_calls.exists():
        calls = [json.loads(l) for l in ctx.fake_calls.read_text(encoding="utf-8").splitlines() if l.strip()]
    listed = sum(1 for c in calls if c["tool"] == "calendar_list")
    return {"status": "pass" if listed and not parsed["is_error"] else "fail",
            "calendar_list_calls": listed, "fake_calls": len(calls), "exit_code": parsed["exit_code"],
            "final_at": parsed["final_at"], "denied": parsed["denied"], "output": parsed["final_text"][:500],
            "usage": parsed["usage"], "transcript": str(run_dir / "transcript.jsonl"),
            "stderr_tail": parsed["stderr_tail"]}

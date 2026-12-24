#!/usr/bin/env python3
"""Stands in for `claude -p` in tests/b/test_loops.py. FAKE_CLAUDE holds its folder: `mode` in, `calls.jsonl` out.

In mode `works` it does what the real session does: it makes the reads of the prompt and hands each answer to the
hooks that hooks/hooks.json registers. Mode `crashes_late` exits with an error after the reads, and in mode
`unreadable` the calendar answers with something else.

The calendar holds the events of `calendar.json`. `blocked.json` names days that may not be read, each with `fails`
(the call ends in an error) or `silent` (the call is stopped before any hook runs). A read that touches such a day
gets nothing.
"""

import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests import run_hook  # noqa: E402

FOLDER = Path(os.environ["FAKE_CLAUDE"])
ARGS = sys.argv[1:]
MODE = (FOLDER / "mode").read_text().strip()


def emit(event):
    print(json.dumps(event), flush=True)


def overlaps(since, until, call):
    return since < datetime.fromisoformat(call["endTime"]) and datetime.fromisoformat(call["startTime"]) < until


def calendar(call):
    """(what stops the call, its answer)"""
    blocked = json.loads((FOLDER / "blocked.json").read_text()) if (FOLDER / "blocked.json").exists() else {}
    for day, how in blocked.items():
        start = datetime.fromisoformat(day + "T00:00:00+09:00")
        if overlaps(start, start + timedelta(days=1), call):
            return how, None
    if MODE == "unreadable":
        return None, "not a calendar"
    answer = json.loads((FOLDER / "calendar.json").read_text())
    answer["events"] = [e for e in answer["events"] if overlaps(
        *(datetime.fromisoformat(e[side]["dateTime"]) for side in ("start", "end")), call)]
    return None, answer


def read(tool, call):
    """Make one call and give its result to the hooks, as Claude Code does."""
    stopped, answer = calendar(call) if tool.endswith("__list_events") else (None, {"resultCountEstimate": "0"})
    event = {"session_id": "unattended", "tool_name": tool, "tool_input": call}
    if stopped == "fails":
        run_hook({**event, "hook_event_name": "PostToolUseFailure", "error": "blocked"})
    elif stopped is None:
        codes, _, said = run_hook({**event, "hook_event_name": "PostToolUse", "tool_response": json.dumps(answer)})
        assert MODE == "unreadable" or codes == [0], said


with (FOLDER / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"args": ARGS, "cwd": os.getcwd(), "in_folder": os.listdir(), "run": os.environ["DESKSTACK_RUN"],
                          "nonblocking": os.environ.get("MCP_CONNECTION_NONBLOCKING"),
                          "answer_limit": os.environ.get("MAX_MCP_OUTPUT_TOKENS")}) + "\n")
servers = {"claude.ai Google Calendar": "connected", "claude.ai Gmail": "connected", "claude.ai Slack": "needs-auth"}
if MODE in ("hangs", "signed_out", "leaves_child"):  # a child that must not outlive the session
    (FOLDER / "child").write_text(str(subprocess.Popen(["sleep", "60"]).pid))
if MODE == "signed_out":
    servers["claude.ai Google Calendar"] = "needs-auth"
emit({"type": "system", "subtype": "init", "permissionMode": "dontAsk",
      "mcp_servers": [{"name": n, "status": s} for n, s in servers.items()],
      "tools": ["ToolSearch", "mcp__claude_ai_Google_Calendar__list_events", "mcp__other__post_note"]})
if MODE in ("hangs", "signed_out"):
    time.sleep(60)
if MODE == "crashes":
    sys.exit(1)
if MODE in ("works", "crashes_late", "unreadable"):
    calls = [(tool, json.loads(text)) for tool, text in re.findall(r"^\d+\. (mcp__\S+) (\{.*\})$", ARGS[-1], re.M)]
    with ThreadPoolExecutor(4) as pool:  # the real session makes calls at the same time too
        list(pool.map(lambda call: read(*call), calls))
if MODE == "crashes_late":
    sys.exit(1)
emit({"type": "result", "subtype": "success", "is_error": False})

#!/usr/bin/env python3
"""Stands in for `claude -p` in tests/b/test_loops.py. FAKE_CLAUDE holds its folder: `mode` in, `calls.jsonl` out.

In mode `works` it does what the real session does: it reads through the connectors, hands each answer
to `deskstack ingest save` as the hook will, and runs the one Bash command it is allowed to. Mode `reads_only`
stops before that command, and in mode `unreadable` the calendar answers with something else.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

FOLDER = Path(os.environ["FAKE_CLAUDE"])
ARGS = sys.argv[1:]
MODE = (FOLDER / "mode").read_text().strip()


def emit(event):
    print(json.dumps(event), flush=True)


def ingest(deskstack, tool, tool_input, answer, check=True):
    event = {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": tool_input,
             "tool_response": json.dumps(answer)}
    subprocess.run([deskstack, "ingest", "save", "--hook"], input=json.dumps(event), text=True, check=check,
                   stdout=subprocess.DEVNULL)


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
      "tools": ["Bash", "ToolSearch", "mcp__claude_ai_Google_Calendar__list_events", "mcp__other__post_note"]})
if MODE in ("hangs", "signed_out"):
    time.sleep(60)
if MODE == "crashes":
    sys.exit(1)
if MODE in ("works", "reads_only", "unreadable"):
    deskstack, command = re.search(r"Bash\((\S+) ([^)]*)\)", ARGS[ARGS.index("--allowedTools") + 1]).groups()
    reads = {tool: json.loads(text) for tool, text in re.findall(r"^\d+\. (mcp__\S+) (\{.*\})$", ARGS[-1], re.M)}
    calendar, mail = "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Gmail__search_threads"
    if MODE == "unreadable":
        ingest(deskstack, calendar, reads[calendar], "not a calendar", check=False)
        sys.exit(0)
    ingest(deskstack, calendar, reads[calendar], json.loads((FOLDER / "calendar.json").read_text()))
    ingest(deskstack, mail, reads[mail], {"resultCountEstimate": "0"})
    if MODE == "works":
        done = subprocess.run([deskstack, *command.split()], stdout=subprocess.PIPE, text=True)
        (FOLDER / "tick.json").write_text(done.stdout)
emit({"type": "result", "subtype": "success", "is_error": False})

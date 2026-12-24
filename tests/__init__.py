"""Test package. Puts lib/ on sys.path the same way bin/deskstack does."""

import fnmatch
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "lib"))


def load_script(*parts):
    """A script outside lib/ as a module, for what a test cannot reach through its command."""
    spec = importlib.util.spec_from_file_location(parts[-1].replace(".py", ""), str(REPO_ROOT.joinpath(*parts)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_hook(event, **env):
    """Give one event to the commands that hooks/hooks.json registers for it, as Claude Code does.

    Returns (exit codes, JSON outputs, stderr text). A value of None in `env` removes the variable.
    """
    groups = json.loads((REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    full = {k: v for k, v in {**os.environ, **env}.items() if v is not None}
    codes, outputs, errors = [], [], ""
    for group in groups.get(event["hook_event_name"], []):
        if not re.fullmatch(group.get("matcher", ".*"), event.get("tool_name", "")):
            continue
        for hook in group["hooks"]:
            rule = re.fullmatch(r"Bash\((.*)\)", hook.get("if", "Bash(*)")).group(1)
            if event.get("tool_name") == "Bash" and not fnmatch.fnmatchcase(event["tool_input"]["command"], rule):
                continue
            assert hook["command"] == "python3", hook
            args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT)) for arg in hook["args"]]
            done = subprocess.run([sys.executable, *args], input=json.dumps(event).encode(), env=full,
                                  capture_output=True, timeout=60)
            codes.append(done.returncode)
            errors += done.stderr.decode()
            if done.stdout.strip():
                outputs.append(json.loads(done.stdout))
    return codes, outputs, errors


def begin_event(session, begun, command="deskstack loops begin L1"):
    """The PostToolUse event of a session that ran `deskstack loops begin` itself."""
    return {"hook_event_name": "PostToolUse", "session_id": session, "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {"stdout": json.dumps(begun, ensure_ascii=False, indent=2), "stderr": "",
                              "interrupted": False}}

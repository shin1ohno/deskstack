"""Claude Code settings from the tool classes and settings/guardrails.json.

Gate GT22: every draft_only and gated tool is under `permissions.ask`, every
hard_deny tool is under `permissions.deny`, and only read, self_only and
handoff tools are under `permissions.allow`. A tool whose class is unknown is
denied (fail closed). deskstack prints the settings; it never writes the
owner's settings files (G4).

`headless_args` builds the permission arguments of an unattended `claude -p`
from the `connectors` lists in the same file. Nobody can answer a prompt
there, so a real connector tool is either a listed read or denied.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import lru_cache

from deskstack import contracts
from deskstack.contracts import REPO_ROOT

ALLOWED_CLASSES = frozenset({"read", "self_only", "handoff"})

# A tool may be listed as a read only when its name starts with one of these verbs.
READ_TOOL = re.compile(
    r"(slack_)?(?i:aggregate|check|describe|extract|get|list|query|read|retrieve|search|suggest|view)(?=[_A-Z])\w+",
    re.ASCII)
TOOL = re.compile(r"\w+", re.ASCII)
MCP_TOOL = re.compile(r"mcp__[A-Za-z0-9_-]+")


@lru_cache(maxsize=None)
def guardrails() -> dict:
    return json.loads((REPO_ROOT / "settings" / "guardrails.json").read_text(encoding="utf-8"))


def check_tool_classes(tool_classes: dict) -> None:
    schema = contracts.load_schema("internal")
    errors = contracts.validate(tool_classes, schema["$defs"]["tool_classes"], root=schema)
    if errors:
        raise contracts.SchemaError(errors)


def permission_for(cls: str) -> str:
    level = guardrails()["permission_by_class"].get(cls, "deny")
    if level == "allow" and cls not in ALLOWED_CLASSES:
        return "ask"
    return level


def generate(tool_classes: dict | None = None, server: str | None = None) -> dict:
    """A settings object with permissions and autoMode rules."""
    tool_classes = tool_classes or guardrails()["default_tool_classes"]
    check_tool_classes(tool_classes)
    server = server or tool_classes["server"]
    permissions: dict[str, list[str]] = {"allow": [], "ask": [], "deny": []}
    for tool, cls in sorted(tool_classes["tools"].items()):
        permissions[permission_for(cls)].append(f"mcp__{server}__{tool}")
    auto = guardrails()["auto_mode"]
    return {
        "permissions": permissions,
        "autoMode": {"soft_deny": list(auto["soft_deny"]), "hard_deny": list(auto["hard_deny"])},
    }


def _connector_tools(connectors: dict) -> tuple[set[str], set[str]]:
    """Full names of the read and the write tools. Raises SchemaError when a list is unsafe."""
    reads: set[str] = set()
    writes: set[str] = set()
    errors = []
    for server, lists in connectors.items():
        for tool in lists["read"]:
            if not READ_TOOL.fullmatch(tool):
                errors.append(f"{server}: {tool!r} is listed as read but is not named as one")
        for tool in lists["write"]:
            if not TOOL.fullmatch(tool):
                errors.append(f"{server}: {tool!r} is not a tool name")
        reads |= {f"mcp__{server}__{tool}" for tool in lists["read"]}
        writes |= {f"mcp__{server}__{tool}" for tool in lists["write"]}
    errors += [f"{tool} is listed as read and as write" for tool in sorted(reads & writes)]
    if errors:
        raise contracts.SchemaError(errors)
    return reads, writes


def headless_args(observed: Iterable[str] = (), connectors: dict | None = None) -> list[str]:
    """Permission arguments for `claude -p`.

    `observed` holds tool names that a session reported. dontAsk already
    refuses a call to a tool in neither list. Naming the tool in the deny list
    also removes it from what the model sees.
    """
    connectors = connectors or guardrails()["connectors"]
    reads, writes = _connector_tools(connectors)
    unlisted = {tool for tool in observed if tool.startswith("mcp__")} - reads
    malformed = sorted(tool for tool in unlisted if not MCP_TOOL.fullmatch(tool))
    if malformed:
        raise contracts.SchemaError([f"{tool!r} is not a tool name" for tool in malformed])
    # Both tool flags take every argument up to the next flag, so a flag without a value comes last.
    args = [
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--allowedTools", ",".join(sorted(reads)),
        "--disallowedTools", ",".join(sorted(writes | unlisted)),
        "--no-session-persistence",
    ]
    check_headless_args(args, connectors)
    return args


def _flag_values(args: list[str]) -> dict[str, list[str]]:
    """Every flag before a bare `--` with all its values, over all its occurrences."""
    found: dict[str, list[str]] = {}
    flag = ""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            flag, has_value, value = arg.partition("=")
            found.setdefault(flag, [])
            if has_value:
                found[flag].append(value)
        elif flag:
            found[flag].append(arg)
    return found


def check_headless_args(args: list[str], connectors: dict | None = None) -> None:
    """Raise SchemaError unless `args` keeps every connector tool that is not a listed read out of reach.

    A launcher runs this on its final command line, after it added its own
    arguments. The check covers connector tools, not built-in tools such as Bash.
    """
    reads, writes = _connector_tools(connectors or guardrails()["connectors"])
    flags = _flag_values(args)

    def tools(*names: str) -> set[str]:
        # A rule such as Bash(git *) may hold spaces and commas inside its parentheses.
        text = " ".join(re.sub(r"\([^)]*\)", "", value) for name in names for value in flags.get(name, []))
        return set(re.split(r"[,\s]+", text)) - {""}

    errors = []
    if flags.get("--permission-mode") != ["dontAsk"]:
        errors.append("--permission-mode must be dontAsk, given once")
    if flags.get("--permission-prompts") != ["none"]:
        errors.append("--permission-prompts must be none, given once")
    if "--no-session-persistence" not in flags:
        errors.append("--no-session-persistence is missing")
    errors += [f"{flag} is not allowed" for flag in sorted(flags) if "dangerously-skip-permissions" in flag]
    allowed = tools("--allowedTools", "--allowed-tools")
    errors += [f"{tool} is allowed but is not a listed read" for tool in sorted(allowed - reads)
               if tool.startswith(("mcp__", "*"))]
    errors += [f"{tool} is not denied"
               for tool in sorted(writes - tools("--disallowedTools", "--disallowed-tools"))]
    if errors:
        raise contracts.SchemaError(errors)

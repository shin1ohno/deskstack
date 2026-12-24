"""Claude Code settings from the tool classes and settings/guardrails.json.

Gate GT22: every draft_only and gated tool is under `permissions.ask`, every
hard_deny tool is under `permissions.deny`, and only read, self_only and
handoff tools are under `permissions.allow`. A tool whose class is unknown is
denied (fail closed). deskstack prints the settings; it never writes the
owner's settings files (G4). `owner_settings` is what it prints: it also puts
every write tool of the real connectors under `permissions.ask`.

`headless_args` builds the permission arguments of an unattended `claude -p`
from the `connectors` and `unattended` parts of the same file. Nobody can
answer a prompt there, so a tool is either listed or denied.

What the arguments cannot do, the launcher must do:
- Start the run in a dedicated folder that holds nothing else.
  `--setting-sources project` still reads `.claude/settings.json` from the
  working folder, and dontAsk still lets Bash read files there.
- Set MCP_CONNECTION_NONBLOCKING=false. Without it the run can start before
  the connectors are ready and then has no connector tools.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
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
# One permission rule: a tool name, or a tool name with one pair of parentheses that may hold spaces and commas.
RULE = re.compile(r"[^\s,()]+(\([^()]*\))?")

DESKSTACK_PATH = re.compile(r"(/(?!\.\.?(/|$))[A-Za-z0-9._-]+)+", re.ASCII)
DESKSTACK_COMMAND = re.compile(r"[a-z0-9-]+( [a-z0-9-]+)*", re.ASCII)
# Never unattended: these start other sessions, change the setup, or record what the owner decided or approved.
OWNER_COMMANDS = ("eval", "setup", "realrun", "fake-mcp", "decide", "draft", "l1 answer", "l1 brief")

# Flags that a launcher may add freely. The value says how many arguments the flag takes.
LAUNCHER_FLAGS = {"-p": 0, "--print": 0, "--verbose": 0, "--model": 1, "--output-format": 1, "--max-budget-usd": 1}
REQUIRED_FLAGS = {"--permission-mode": 1, "--permission-prompts": 1, "--setting-sources": 1,
                  "--no-session-persistence": 0}
TOOL_FLAGS = ("--tools", "--allowedTools", "--disallowedTools")
FLAG_ALIASES = {"--allowed-tools": "--allowedTools", "--disallowed-tools": "--disallowedTools"}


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


def owner_settings(tool_classes: dict | None = None, server: str | None = None) -> dict:
    """`generate` for the owner's own sessions: every listed write of the real connectors is under ask as well.

    The autoMode rules alone are prose that a model weighs. An ask rule stops the call until the owner answers.
    A tool that guardrails.json does not list yet gets no rule here.
    """
    settings = generate(tool_classes, server)
    _, writes = _connector_tools(guardrails()["connectors"])
    settings["permissions"]["ask"] += sorted(writes)
    return settings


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


def bash_rules(deskstack: str, commands: Iterable[str] | None = None) -> set[str]:
    """Bash rules that each match one exact deskstack command line.

    `deskstack` is the absolute path of the program. `commands` defaults to
    the committed list. A wildcard is refused, because a caller could then
    add arguments that name a file or record an approval.
    """
    commands = guardrails()["unattended"]["deskstack_commands"] if commands is None else list(commands)
    errors = []
    if not DESKSTACK_PATH.fullmatch(deskstack):
        errors.append(f"{deskstack!r} is not a plain absolute path")
    for command in commands:
        if not DESKSTACK_COMMAND.fullmatch(command):
            errors.append(f"{command!r} is not an exact deskstack command")
        elif any(f"{command} ".startswith(f"{owner} ") for owner in OWNER_COMMANDS):
            errors.append(f"deskstack {command} may not run unattended")
    if errors:
        raise contracts.SchemaError(errors)
    return {f"Bash({deskstack} {command})" for command in commands}


def headless_args(deskstack: str, observed: Iterable[str] = (), connectors: dict | None = None) -> list[str]:
    """Permission arguments for `claude -p`. `deskstack` is the absolute path of the program.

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
    # A tool flag takes every argument up to the next flag, so a flag without a value comes last.
    args = [
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
        "--setting-sources", "project",
        "--tools", ",".join(guardrails()["unattended"]["tools"]),
        "--allowedTools", ",".join(sorted(reads | bash_rules(deskstack))),
        "--disallowedTools", ",".join(sorted(writes | unlisted)),
        "--no-session-persistence",
    ]
    check_headless_args(args, deskstack, connectors)
    return args


def _parse_args(args: list[str]) -> tuple[list[tuple[str, list[str]]], list[str], list[str]]:
    """(flags with their values in order, arguments that belong to no flag, arguments after `--`).

    A flag of unknown size takes every argument up to the next flag, as the
    CLI does for a flag that accepts a list.
    """
    sizes = {**LAUNCHER_FLAGS, **REQUIRED_FLAGS}
    flags: list[tuple[str, list[str]]] = []
    loose: list[str] = []
    room: float = 0
    for at, arg in enumerate(args):
        if arg == "--":
            return flags, loose, args[at + 1:]
        if arg.startswith("-"):
            name, has_value, value = arg.partition("=")
            name = FLAG_ALIASES.get(name, name)
            flags.append((name, [value] if has_value else []))
            room = 0 if has_value else sizes.get(name, float("inf"))
        elif room:
            flags[-1][1].append(arg)
            room -= 1
        else:
            loose.append(arg)
    return flags, loose, []


def _rules(values: list[str]) -> set[str] | None:
    """The permission rules in the values of a tool flag, or None when the text does not split into whole rules."""
    text = " ".join(values)
    if re.sub(r"[\s,]", "", RULE.sub("", text)):
        return None
    return {match.group(0) for match in RULE.finditer(text)}


def check_headless_args(args: list[str], deskstack: str, connectors: dict | None = None,
                        expected: Mapping[str, str | None] | None = None) -> None:
    """Raise SchemaError unless `args` gives an unattended run no more than `headless_args` does.

    `args` is everything after the program name. A launcher runs this on its
    final arguments, after it added its own.

    Each flag that `headless_args` writes must be there once. The mode, the
    setting sources and the built-in tools must have the same values. The
    allow list may hold only listed reads and the rules of `bash_rules`. The
    deny list must name every listed write exactly and may name more tools.

    A launcher may add the flags in LAUNCHER_FLAGS and one prompt. Any other
    flag, such as --settings, is refused unless `expected` maps it to the
    value it must have, or to None when it takes no value. An expected flag
    must be there once.

    The check reads only `args`. It does not see the environment, the working
    folder, managed settings or the content of a file that a flag names.
    """
    reads, writes = _connector_tools(connectors or guardrails()["connectors"])
    allowed_rules = reads | bash_rules(deskstack)
    expected = dict(expected or {})
    flags, loose, after = _parse_args(args)
    found: dict[str, list[list[str]]] = {}
    for name, given in flags:
        found.setdefault(name, []).append(given)
    known = {*LAUNCHER_FLAGS, *REQUIRED_FLAGS, *TOOL_FLAGS}
    errors = [f"{flag} cannot be an expected flag" for flag in expected
              if flag in known or flag in FLAG_ALIASES or "dangerously" in flag]
    errors += [f"{flag} is not allowed" for flag in sorted(found) if flag not in known and flag not in expected]
    for flag, value in {"--permission-mode": "dontAsk", "--permission-prompts": "none", "--setting-sources": "project",
                        "--no-session-persistence": None, **expected}.items():
        if found.get(flag) != [[] if value is None else [value]]:
            errors.append(f"{flag} must be given once" + ("" if value is None else f" with the value {value}"))
    for flag, size in LAUNCHER_FLAGS.items():
        if any(len(given) != size for given in found.get(flag, [])):
            errors.append(f"{flag} takes {size} value(s)")

    rules: dict[str, set[str]] = {}
    for flag in TOOL_FLAGS:
        given = found.get(flag, [])
        parsed = _rules(given[0]) if len(given) == 1 else None
        if parsed is None:
            errors.append(f"{flag} must be given once with whole tool names")
        rules[flag] = parsed or set()
    if rules["--tools"] != set(guardrails()["unattended"]["tools"]):
        errors.append("--tools must be exactly " + ",".join(guardrails()["unattended"]["tools"]))
    errors += [f"{rule} may not be allowed" for rule in sorted(rules["--allowedTools"] - allowed_rules)]
    errors += [f"{tool} is not denied" for tool in sorted(writes - rules["--disallowedTools"])]

    if len(loose) + len(after) > 1:
        errors.append("only one prompt may follow the flags")
    errors += [f"{arg!r} after -- looks like a flag" for arg in after if arg.startswith("-")]
    if errors:
        raise contracts.SchemaError(errors)

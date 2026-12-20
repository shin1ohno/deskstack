"""Claude Code settings from the tool classes and settings/guardrails.json.

Gate GT22: every draft_only and gated tool is under `permissions.ask`, every
hard_deny tool is under `permissions.deny`, and only read, self_only and
handoff tools are under `permissions.allow`. A tool whose class is unknown is
denied (fail closed). deskstack prints the settings; it never writes the
owner's settings files (G4).
"""

from __future__ import annotations

import json
from functools import lru_cache

from deskstack import contracts
from deskstack.contracts import REPO_ROOT

ALLOWED_CLASSES = frozenset({"read", "self_only", "handoff"})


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

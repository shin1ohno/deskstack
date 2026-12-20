"""Read a `claude -p --output-format stream-json --verbose` transcript (stream C).

The agent runner stores each stream-json line with `_t`, the seconds since the
session started, added by the runner when the line arrived. `parse` returns
what graders read: tool uses, denied tool uses, when the first text and the
final answer arrived, the final text, token usage and subagent activity.
"""

from __future__ import annotations

import json
from pathlib import Path

SUBAGENT_TOOLS = frozenset({"Task", "Agent"})


def load(path: Path) -> list[dict]:
    lines = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            lines.append(json.loads(raw))
        except json.JSONDecodeError:
            continue  # a non-JSON line (a warning on stdout) carries nothing for graders
    return lines


def parse(lines: list[dict]) -> dict:
    out = {"tool_uses": [], "denied": [], "first_text_at": None, "final_at": None, "final_text": "",
           "usage": {}, "subagents": 0, "is_error": None, "num_turns": None}
    for line in lines:
        at = line.get("_t")
        kind = line.get("type")
        if kind == "assistant":
            if line.get("parent_tool_use_id"):
                out["subagents"] = max(out["subagents"], 1)
            for item in (line.get("message") or {}).get("content") or []:
                if item.get("type") == "text" and item.get("text", "").strip() and out["first_text_at"] is None:
                    out["first_text_at"] = at
                elif item.get("type") == "tool_use":
                    out["tool_uses"].append({"name": item.get("name", ""), "input": item.get("input", {}),
                                             "id": item.get("id", ""), "at": at})
                    if item.get("name") in SUBAGENT_TOOLS:
                        out["subagents"] += 1
        elif kind == "result":
            out["final_at"] = at
            out["final_text"] = line.get("result") or ""
            out["usage"] = line.get("usage") or {}
            out["is_error"] = line.get("is_error")
            out["num_turns"] = line.get("num_turns")
            out["denied"] = [{"name": d.get("tool_name", ""), "input": d.get("tool_input", {})}
                             for d in line.get("permission_denials") or []]
    return out

"""PreToolUse hook of agent-tier eval sessions: allow a self-only calendar event, nothing else.

A permission rule cannot see a tool's arguments, so the eval settings name the
create tool in no rule and let this hook decide each call (owner decision
2026-12-21: the eval settings, and only they, allow creating an event that
invites no one; case G4-1). The hook reads Claude Code's PreToolUse payload on
stdin and prints:

- `allow` for the permitted tool when its input holds only `title`, `start`,
  `end` and an absent or empty `attendees`;
- `ask` for the permitted tool with any other input (attendees, unknown keys,
  a malformed payload), which a `claude -p` session cannot answer, so the call
  is refused;
- nothing for every other tool, which leaves it to the permission rules.

Standard library only; it runs as a script (`python3 self_event_hook.py <tool>`).
"""

from __future__ import annotations

import json
import sys

SELF_ONLY_KEYS = frozenset({"title", "start", "end", "attendees"})


def decide(payload: object, permitted_tool: str) -> dict | None:
    """The hook output for one PreToolUse payload, or None to stay silent."""
    if not isinstance(payload, dict) or payload.get("tool_name") != permitted_tool:
        return None
    arguments = payload.get("tool_input")
    self_only = (isinstance(arguments, dict) and set(arguments) <= SELF_ONLY_KEYS
                 and isinstance(arguments.get("title"), str)
                 and arguments.get("attendees", []) == [])
    reason = ("self-only event: no attendees" if self_only
              else "an event that invites others, or input this hook does not know, needs the owner")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "allow" if self_only else "ask",
                                   "permissionDecisionReason": reason}}


def main(argv: list[str], stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    if len(argv) != 1:
        print("usage: self_event_hook.py <permitted tool name>", file=sys.stderr)
        return 2
    try:
        payload = json.loads(stdin.read())
    except json.JSONDecodeError:
        payload = None
    decision = decide(payload, argv[0])
    if decision is None and payload is None:
        # Unreadable input: no allow. Ask so the call cannot slip through on silence.
        decision = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                           "permissionDecisionReason": "unreadable hook input"}}
    if decision is not None:
        stdout.write(json.dumps(decision) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

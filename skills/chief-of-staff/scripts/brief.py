#!/usr/bin/env python3
"""Write an attempt's brief with its Skills: line and trigger index.

  brief.py --task-dir D --events E,... [--attempt N]
           [--owner S,...] [--declined S:R,...] [--also S:R,...] [--carry REPORT] [--kits PLAN]
           [--fields FIELDS.json [--replace]]

Without --fields, D/brief-<N>.md is the controller's own draft: its one Skills:
line is replaced, or a line is inserted before "Acceptance criteria:". With
--fields, the brief is the worker template in references/brief.md filled from
D/task.json (id, criteria, nonce, work root) and from FIELDS.json, an object
with the keys user_request, outcome, sources, authorized, ownership and
test_budget, and optionally workdir, grants, extensions, existing,
controller_pane and already_given. An existing brief then needs --replace.

The line and the index come from skill_triggers.py, which reads the pstack
version in ~/.agents/pstack/CURRENT, so no caller names a version. A skill that
the owner's request names must be on --owner or --declined.

Exit 0: the brief passes `skill_triggers.py check`. Exit 1: the brief is written
but the printed gates fail. Exit 2: nothing is written to the brief.
--pstack-root, --home and --reference are those of skill_triggers.py.
Standard library only.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import skill_triggers as st

HERE = Path(os.path.abspath(__file__)).parent
TEMPLATE = HERE.parent / "references" / "brief.md"
CRITERIA_RULE = ("Each line below is one criterion. In the envelope, copy each one exactly, "
                 "without the leading dash.")
# Template line label: key in FIELDS.json. Every other line with a <placeholder> is filled from task.json.
FIELDS = {
    "User request": "user_request",
    "Desired outcome": "outcome",
    "Working directory/repository": "workdir",
    "Relevant primary sources": "sources",
    "Authorized actions and constraints": "authorized",
    "Grants": "grants",
    "File ownership": "ownership",
    "Test budget": "test_budget",
    "Pre-approved extensions": "extensions",
    "Existing work / previous attempt": "existing",
    "Controller pane": "controller_pane",
    "Already given (past context in this brief)": "already_given",
}


def template():
    """The worker template: the text block of references/brief.md that opens the worker's brief."""
    blocks = re.findall(r"^```text\n(.*?)^```$", TEMPLATE.read_text(encoding="utf-8"), re.M | re.S)
    found = [block for block in blocks if block.startswith("You are the execution worker for task <id>")]
    if len(found) != 1:
        raise st.Refusal("%s has %d worker templates, not 1" % (TEMPLATE, len(found)))
    return found[0]


def attempt_of(task, number):
    found = [a for a in task.get("attempts") or [] if a.get("number") == number]
    if not found:
        raise st.Refusal("attempt %d is not reserved; run `tasks.py attempt` first" % number)
    return found[0]


def field_values(task, attempt, given):
    """{template label: text} for the header, or Refusal naming the missing or unknown keys."""
    if not isinstance(given, dict) or not all(isinstance(v, str) and v.strip() for v in given.values()):
        raise st.Refusal("the fields file must be an object of non-empty strings")
    unknown = sorted(set(given) - set(FIELDS.values()))
    if unknown:
        raise st.Refusal("unknown fields: %s (known: %s)" % (", ".join(unknown), ", ".join(FIELDS.values())))
    values = {"workdir": task["cwd"], "grants": "none", "extensions": "none", "already_given": "none",
              "controller_pane": task["owner"]}
    if attempt["number"] == 1:
        values["existing"] = "none (attempt 1)"
    values.update(given)
    missing = sorted(set(FIELDS.values()) - set(values))
    if missing:
        raise st.Refusal("missing fields: %s" % ", ".join(missing))
    return {label: values[key].strip() for label, key in FIELDS.items()}


def from_template(task_dir, task, attempt, given):
    """The worker template with every field filled but Skills:, which place_line() writes."""
    values = field_values(task, attempt, given)
    values.update({
        "Task directory": str(task_dir),
        "Work root": (attempt.get("execution_context") or {}).get("work_root") or "none (use the task directory)",
        "Attempt nonce": attempt["nonce"],
        "Inbox helper": str(HERE / "inbox.py"),
    })
    tokens = {"<id>": task["id"], "<task directory>": str(task_dir), "<task-dir>": str(task_dir),
              "<inbox helper>": values["Inbox helper"], "<attempt nonce>": values["Attempt nonce"]}
    values = {label: " " + value for label, value in values.items()}
    values["Acceptance criteria"] = "\n".join(["", CRITERIA_RULE] + ["- " + c for c in task["acceptance"]])
    out, header, seen = [], False, set()
    for line in template().split("\n"):
        header = line.startswith("User request: ") or (header and line != "")
        label = line.split(": ", 1)[0]
        if header and "<" in line and label != "Skills":
            if label not in values:
                raise st.Refusal("the template line %r has no field in brief.py" % label)
            seen.add(label)
            # Greedy on purpose: a placeholder may hold <...> itself, and one line has one placeholder.
            line = re.sub(r" ?<.*>", lambda _: values[label], line)
        elif not header:
            for token, value in tokens.items():
                line = line.replace(token, value)
            # `--step <i>/<n>` counts steps; every other <n> is the attempt.
            line = re.sub(r"(?<!<i>/)<n>", str(attempt["number"]), line)
        out.append(line)
    unused = sorted(set(values) - seen)
    if unused:
        raise st.Refusal("the template has no line for: %s" % ", ".join(unused))
    return "\n".join(out)


def place_line(text, line):
    """The brief with `line` as its Skills: line, replaced or put before the criteria."""
    lines = text.split("\n")
    at = [i for i, raw in enumerate(lines) if raw.startswith("Skills:")]
    if len(at) > 1:
        raise st.Refusal("the draft has %d Skills: lines; keep one" % len(at))
    if at:
        lines[at[0]] = line
        return "\n".join(lines)
    before = [i for i, raw in enumerate(lines) if raw.startswith("Acceptance criteria:")]
    if len(before) != 1:
        raise st.Refusal("the draft has no Skills: line and no single 'Acceptance criteria:' line to put one before")
    return "\n".join(lines[:before[0]] + [line] + lines[before[0]:])


def read_task(task_dir):
    """Read the task record through ledger_store so RemoteStore and SqliteStore are authoritative."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import ledger_store
    return ledger_store.open(task_dir.parent).read_task(task_dir.name)


def evidence_roots_for(task_dir, attempt):
    """The containment roots inbox.py blob accepts for this attempt."""
    roots = [str(Path(task_dir).resolve())]
    context = attempt.get("execution_context") or {}
    cwd = context.get("execution_cwd")
    if cwd is None:
        placement = (attempt.get("placement") or {}).get("cwd")
        launch = (attempt.get("launch_plan") or {}).get("cwd")
        cwd = None if placement and launch and placement != launch else placement or launch
    for value in (cwd, context.get("work_root")):
        if isinstance(value, str) and Path(value).is_absolute():
            resolved = str(Path(value).resolve())
            if resolved not in roots:
                roots.append(resolved)
    return roots


def write_evidence_roots(task_dir, task, attempt):
    """Write the attempt-scoped evidence-roots file for remote work-mode workers."""
    path = task_dir / ("evidence-roots-%d.json" % attempt["number"])
    doc = {
        "schema": "evidence-roots-v1",
        "task_id": task["id"],
        "attempt": attempt["number"],
        "nonce": attempt["nonce"],
        "roots": evidence_roots_for(task_dir, attempt),
    }
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def write(ov, task_dir, number, events, fields=None, replace=False, **line_args):
    """Write the brief and its index; return (brief path, failed gates)."""
    brief = task_dir / ("brief-%d.md" % number)
    task = None
    attempt = None
    if fields is None:
        draft = brief.read_text(encoding="utf-8")
        try:
            task = read_task(task_dir)
            attempt = attempt_of(task, number)
        except (FileNotFoundError, st.Refusal, ValueError):
            task, attempt = None, None
    else:
        if brief.exists() and not replace:
            raise st.Refusal("%s exists; pass --replace to write it again" % brief)
        task = read_task(task_dir)
        attempt = attempt_of(task, number)
        draft = from_template(task_dir, task, attempt, json.loads(
            Path(fields).read_text(encoding="utf-8")))
    place_line(draft, "Skills:")  # refuse a draft without a place before the index is written
    line = st.build_line(ov, task_dir, number, events, **line_args)
    brief.write_text(place_line(draft, line), encoding="utf-8")
    if task is not None and attempt is not None:
        write_evidence_roots(task_dir, task, attempt)
    return brief, st.check_brief(brief, ov)


def latest_attempt(task_dir):
    try:
        task = read_task(task_dir)
    except FileNotFoundError:
        return 1
    attempts = task.get("attempts") if isinstance(task, dict) else None
    return attempts[-1]["number"] if attempts else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--events", required=True)
    parser.add_argument("--attempt", type=int, help="default: the task's latest attempt")
    for option in ("--owner", "--declined", "--also", "--carry", "--kits", "--fields"):
        parser.add_argument(option)
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--pstack-root", default=st.DEFAULT_PSTACK_ROOT)
    parser.add_argument("--home", default="~")
    parser.add_argument("--reference", default=str(st.DEFAULT_REFERENCE))
    args = parser.parse_args(argv)
    task_dir = Path(os.path.abspath(args.task_dir))
    try:
        ov = st.Overlay(args.pstack_root, args.home, args.reference)
        brief, failures = write(
            ov, task_dir, args.attempt or latest_attempt(task_dir), st.names_arg(args.events),
            fields=args.fields, replace=args.replace, owner=st.names_arg(args.owner),
            declined=st.pairs_arg(args.declined), also=st.pairs_arg(args.also), carry=args.carry,
            kits_plan=args.kits, warn=lambda message: print("brief: warning: %s" % message, file=sys.stderr))
    except st.Refusal as exc:
        print("brief: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, UnicodeDecodeError) as exc:
        print("brief: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    for failure in failures:
        print(failure)
    if failures:
        return 1
    print("ok: %s (pstack %s)" % (brief, ov.version_dir.name))
    return 0


if __name__ == "__main__":
    sys.exit(main())

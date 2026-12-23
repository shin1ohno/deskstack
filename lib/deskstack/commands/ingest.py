"""`deskstack ingest`: keep what one run read through the harness connectors (contracts/connector.md).

    deskstack ingest begin --run N --expires-at T [--pid P]
    deskstack ingest save --run N [--hook]    (one hook event on stdin)
    deskstack ingest fail --run N --store S --reason R
    deskstack ingest status --run N
    deskstack ingest end --run N

`--run` defaults to DESKSTACK_RUN. `save` takes a PostToolUse or PostToolUseFailure event and exits 0
when the answer was kept, 1 when the read counts as failed, 2 when the input is no event of a known read
tool, and 3 when the run is not open. No message repeats text from a source.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from deskstack import clock, store
from deskstack.connectors import STORES, harness


def config() -> dict:
    path = store.home() / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _batch(run: int, name: str) -> dict:
    return next(b for b in harness.batches(run) if b["store"] == name)


def save(run: int, text: str, from_hook: bool) -> tuple[int, dict]:
    try:
        event = json.loads(text)
    except (ValueError, RecursionError):
        event = None
    if not isinstance(event, dict) or not isinstance(event.get("tool_input", {}), dict | None):
        return 2, {"error": "the input is not a hook event"}
    if str(event.get("tool_name")) not in harness.TOOLS:
        return 2, {"error": "the tool is not a known read tool"}
    # Only the harness may name a file to read. Without --hook the event was written by a model.
    transcript = event.get("transcript_path") if from_hook else None
    reader = harness.reader(config())
    name, key, page, failed = harness.read_event(event, reader, transcript)
    harness.save(run, name, key, page, failed, reader.now)
    return (1 if failed else 0), {"batch": _batch(run, name), **({"error": failed} if failed else {})}


def _run(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack ingest", description="Keep what one run read")
    sub = parser.add_subparsers(dest="cmd", required=True)
    commands = {name: sub.add_parser(name) for name in ("begin", "save", "fail", "status", "end")}
    for command in commands.values():
        command.add_argument("--run", type=_run, default=os.environ.get("DESKSTACK_RUN") or None)
    commands["begin"].add_argument("--expires-at", type=clock.parse, required=True)
    commands["begin"].add_argument("--pid", type=_run, help="the process that holds the run")
    commands["save"].add_argument("--hook", action="store_true",
                                  help="the harness wrote the event, so it may name the file of a large answer")
    commands["fail"].add_argument("--store", choices=STORES, required=True)
    commands["fail"].add_argument("--reason", choices=harness.FAIL_REASONS, required=True)
    try:
        args = parser.parse_args(argv)
        if args.run is None:
            parser.error("--run or DESKSTACK_RUN is required")
        if args.cmd == "begin" and args.expires_at <= clock.now():
            parser.error("--expires-at is in the past")
    except SystemExit as exc:
        return 2 if exc.code else 0
    code, result = 0, {"run": args.run}
    try:
        if args.cmd == "begin":
            harness.begin(args.run, args.expires_at, args.pid)
        elif args.cmd == "save":
            code, result = save(args.run, sys.stdin.read(), args.hook)
        elif args.cmd == "fail":
            harness.save(args.run, args.store, harness.ANY_READ, harness.Page([]), args.reason)
            result = {"batch": _batch(args.run, args.store)}
        elif args.cmd == "status":
            result["batches"] = harness.batches(args.run)
        else:
            harness.end(args.run)
    except harness.RunClosed:
        code, result = 3, {"error": f"run {args.run} is not open; begin a new run"}
    if "error" in result:
        print(f"deskstack ingest: {result['error']}", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return code

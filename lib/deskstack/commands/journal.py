"""deskstack journal begin|end|show.

`begin` prints an open entry and writes nothing; `end` takes that entry back
(`--entry`) with the result fields (`--json`) and appends one journal line.
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, journal


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack journal")
    sub = parser.add_subparsers(dest="action", required=True)
    began = sub.add_parser("begin")
    began.add_argument("--origin", required=True, choices=journal.ORIGINS)
    began.add_argument("--subject")
    began.add_argument("--loop")
    ended = sub.add_parser("end")
    ended.add_argument("--entry", required=True, help="the JSON printed by begin")
    ended.add_argument("--lane", required=True, choices=["direct", "light", "heavy"])
    ended.add_argument("--json", help="other journal fields as a JSON object")
    sub.add_parser("show")
    return parser


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "begin":
            result = journal.begin(args.origin, subject=args.subject, loop=args.loop)
        elif args.action == "end":
            fields = json.loads(args.json) if args.json else {}
            result = journal.end(json.loads(args.entry), lane=args.lane, **fields)
        else:
            result = journal.entries()
    except (contracts.SchemaError, ValueError, TypeError) as exc:
        print(f"deskstack journal: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2 if args.action != "begin" else None))
    return 0

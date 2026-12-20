"""deskstack brief --request '<json>': the light worker's brief (markdown on stdout)."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import worker_brief


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack brief")
    parser.add_argument("--request", required=True, help="JSON: goal, success, acceptance, work_type, ...")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        text = worker_brief.build(json.loads(args.request))
    except (worker_brief.BriefError, ValueError) as exc:
        print(f"deskstack brief: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0

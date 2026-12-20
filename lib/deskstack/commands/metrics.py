"""deskstack metrics weekly [--format json|markdown] [--end T]: the weekly sheet."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import clock, contracts, metrics


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack metrics")
    parser.add_argument("action", choices=["weekly"])
    parser.add_argument("--format", default="markdown", choices=["markdown", "json"])
    parser.add_argument("--end", help="end of the 7-day window (RFC 3339); default now")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        sheet = metrics.weekly(clock.parse(args.end) if args.end else None)
    except (contracts.SchemaError, ValueError) as exc:
        print(f"deskstack metrics: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(sheet, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(metrics.render_markdown(sheet))
    return 0

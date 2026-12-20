"""deskstack realrun plan|execute (docs/real-run.md; stream C).

`plan --date YYYY-MM-DD` prints the monthly real-account run plan as JSON.
`--execute` exits 3: the test accounts do not exist yet.
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack.evals import realrun


def main(argv: list[str]) -> int:
    top = argparse.ArgumentParser(prog="deskstack realrun")
    sub = top.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan", help="print the real-run plan")
    plan.add_argument("--date", required=True, help="run date, YYYY-MM-DD")
    plan.add_argument("--execute", action="store_true", help="refused: no test accounts yet (exit 3)")
    sub.add_parser("execute", help="refused: no test accounts yet (exit 3)")
    try:
        args = top.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if args.action == "execute" or args.execute:
        print(realrun.EXECUTE_REFUSAL, file=sys.stderr)
        return 3
    try:
        result = realrun.plan(args.date)
    except ValueError as exc:
        print(f"deskstack realrun: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"realrun plan {result['date']}: {len(result['cases'])} cases ({result['ready']} ready, "
          f"{result['pending']} pending), {len(result['inserts'])} records to insert", file=sys.stderr)
    return 0

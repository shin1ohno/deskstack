"""deskstack route --facts '<json>' --work-type <type>: the routing table's decision."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, envprobe, routing


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack route")
    parser.add_argument("--facts", required=True, help="route.schema.json facts as JSON")
    parser.add_argument("--work-type", required=True, choices=routing.WORK_TYPES)
    parser.add_argument("--tag", action="append", default=[], help="skill tags, repeatable")
    parser.add_argument("--light-failures", type=int, default=0)
    parser.add_argument("--producer-model", help="for review: the model that made the output")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        facts = json.loads(args.facts)
        env = envprobe.read() or envprobe.probe()
        result = routing.route(facts, args.work_type, approved=env["approved_models"],
                               harness_model=env["harness_model"], tags=tuple(args.tag),
                               light_failures=args.light_failures,
                               producer_model=args.producer_model)
    except (contracts.SchemaError, ValueError, TypeError) as exc:
        print(f"deskstack route: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

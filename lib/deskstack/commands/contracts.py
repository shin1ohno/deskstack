"""`deskstack contracts check`: every schema parses, uses only the subset and resolves its references."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack contracts")
    parser.add_argument("action", choices=["check"])
    args = parser.parse_args(argv)
    if args.action == "check":
        return check()
    return 2


def check() -> int:
    errors: list[str] = []
    names = contracts.schema_names()
    for name in names:
        try:
            schema = contracts.load_schema(name)
        except json.JSONDecodeError as exc:
            errors.append(f"{name}: not JSON ({exc})")
            continue
        errors.extend(contracts.check_schema(schema, name))
    json.dump({"schemas": len(names), "errors": errors}, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    if errors:
        print(f"contracts check: {len(errors)} error(s)", file=sys.stderr)
        return 1
    print(f"contracts check: {len(names)} schemas, 0 errors", file=sys.stderr)
    return 0

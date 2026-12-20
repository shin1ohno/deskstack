"""deskstack env probe|show: what this environment offers (use case 8)."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, envprobe


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack env")
    parser.add_argument("action", choices=["probe", "show"])
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        env = envprobe.write(envprobe.probe()) if args.action == "probe" else envprobe.read()
    except (contracts.SchemaError, ValueError) as exc:
        print(f"deskstack env: {exc}", file=sys.stderr)
        return 1
    if env is None:
        print("deskstack env: no env.json yet; run `deskstack env probe`", file=sys.stderr)
        return 1
    print(json.dumps(env, ensure_ascii=False, indent=2))
    return 0

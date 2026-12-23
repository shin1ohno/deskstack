"""deskstack env probe|show: what this environment offers (use case 8).

With DESKSTACK_RUN set, `probe` exits 3 and writes nothing when that run is not a current one (gate GT27,
deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, envprobe
from deskstack.loops import lease


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack env")
    parser.add_argument("action", choices=["probe", "show"])
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "probe":
            with lease.writing(None):
                env = envprobe.write(envprobe.probe())
        else:
            env = envprobe.read()
    except lease.Refused as exc:
        print(f"deskstack env: [{exc.gate}] {exc}", file=sys.stderr)
        return exc.exit_code
    except (contracts.SchemaError, ValueError) as exc:
        print(f"deskstack env: {exc}", file=sys.stderr)
        return 1
    if env is None:
        print("deskstack env: no env.json yet; run `deskstack env probe`", file=sys.stderr)
        return 1
    print(json.dumps(env, ensure_ascii=False, indent=2))
    return 0

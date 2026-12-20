"""`deskstack digest flush`: show what was queued while no session was open (LC-1).

Run it first when a session opens. Each queued notice is checked against the
current state (gate GT25); resolved ones are dropped and the rest are shown
once. Output is JSON: {"lines", "shown", "dropped"}.
"""

from __future__ import annotations

import argparse
import json

from deskstack import clock, digest, ledger
from deskstack.commands.l1 import config, open_all


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack digest")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("flush")
    try:
        parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    result = digest.flush(clock.now(), open_all(config()), ledger.fold())
    print(json.dumps({
        "lines": result["lines"],
        "shown": [e["subject_key"] for e in result["shown"]],
        "dropped": [{"subject_key": d["entry"]["subject_key"], "reason": d["reason"]} for d in result["dropped"]],
        "unchecked": [e["subject_key"] for e in result["unchecked"]],
    }, ensure_ascii=False, indent=2))
    return 0

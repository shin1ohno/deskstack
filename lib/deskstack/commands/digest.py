"""`deskstack digest flush`: show what was queued while no session was open (LC-1).

Run it first when a session opens. Each queued notice is checked against the
current state (gate GT25), or against the last calendar read when no run of the
harness connector is open; resolved ones are dropped and the rest are shown once.
A line that was checked against such a read says its time. Output is JSON: {"lines", "shown", "dropped", "unchecked", "left"}.
`--room N` leaves the notices queued whose lines do not fit in N characters;
`left` counts them. `--wait S` exits 3 and tells nothing when another write of
L1 is not done after S seconds. It never cuts off a flush that has begun,
because a notice that was claimed and not shown is lost. `--quiet` leaves out the
text on stderr that no connector is configured, for the hook that runs at every
prompt; the notices that need a source still say that they are unchecked. With
DESKSTACK_RUN set, the command exits 3 and shows nothing when that run is not a
current one (gate GT27).
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from deskstack import clock, digest, ledger
from deskstack.commands.l1 import config, moved_notice, open_all, remember_moved, saved_facts
from deskstack.connectors import ConnectorUnavailable, harness
from deskstack.loops import l1, lease


def _with_last_read(cfg: dict, connectors: dict) -> tuple[dict, dict]:
    """(connectors, {store: read time}): the calendar of the newest finished read when no open run holds one.

    The harness connector serves open runs only, and a session usually opens when none is.
    """
    if cfg["connector"] == "harness" and "calendar" in cfg["sources"] and "calendar" not in connectors:
        found = harness.last_read("calendar")
        if found:
            return {**connectors, "calendar": found[0]}, {"calendar": found[1]}
    return connectors, {}


def _flush(args) -> dict:
    now, cfg, saved = clock.now(), config(), saved_facts()
    connectors, read_at = _with_last_read(cfg, open_all(cfg, args.quiet))

    def moved(entry: dict) -> dict | None:
        found = moved_notice(entry, connectors, saved, now)
        if found and read_at:
            # A finished read has no invitation text, so the next run would not know the state that is told here.
            raise ConnectorUnavailable("calendar", "the meeting moved and no run told it")
        return found

    result = digest.flush(now, connectors, ledger.fold(), moved, args.room, read_at)
    remember_moved(result["moved"], now)
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack digest")
    sub = parser.add_subparsers(dest="cmd", required=True)
    command = sub.add_parser("flush")
    command.add_argument("--wait", type=float, metavar="S", help="seconds to wait for another write of L1")
    command.add_argument("--room", type=int, metavar="N", help="characters that the caller can show")
    command.add_argument("--quiet", action="store_true", help="do not say that no connector is configured")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    # What L1 told is changed here too, so the owner's flush waits for a write of L1, but never for its run.
    loop = None if os.environ.get("DESKSTACK_RUN") else l1.LOOP
    try:
        with lease.writing(loop, step=False, wait=args.wait):
            result = _flush(args)
    except lease.Refused as exc:
        print(f"deskstack digest: [{exc.gate}] {exc}", file=sys.stderr)
        print(json.dumps({"error": f"[{exc.gate}] {exc}", "gate": exc.gate}, ensure_ascii=False))
        return exc.exit_code
    print(json.dumps({
        "lines": result["lines"],
        "shown": [e["subject_key"] for e in result["shown"]],
        "dropped": [{"subject_key": d["entry"]["subject_key"], "reason": d["reason"]} for d in result["dropped"]],
        "unchecked": [e["subject_key"] for e in result["unchecked"]],
        "left": result["left"],
    }, ensure_ascii=False, indent=2))
    return 0

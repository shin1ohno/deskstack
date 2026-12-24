"""deskstack draft propose|list|show|approve|discard: what waits for the owner before it goes out.

propose   write a draft and the item that shows it on the status board; nothing is sent. `--payload -` reads the
          payload from standard input, so that the text of a message needs no quoting for a shell
list      the drafts that wait for the owner; --all adds the answered ones
show      one draft with its text
approve   record that the owner approved the draft; the owner performs the action, not deskstack
discard   record that the owner does not want it; for both, the same answer again finishes one that was cut off

An action that may not become a draft exits 3 and names the alternative (gate GT06). With DESKSTACK_RUN set, a
command that writes exits 3 and writes nothing when that run is not a current one (gate GT27,
deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, outbound
from deskstack.loops import lease

ANSWERS = {"approve": "approved", "discard": "discarded"}


def _object(text: str) -> dict:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("--target and --payload must be JSON objects")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack draft")
    sub = parser.add_subparsers(dest="action", required=True)
    propose = sub.add_parser("propose")
    propose.add_argument("--action", dest="outbound", required=True, metavar="ACTION",
                         help="for example mail_reply (draft.schema.json)")
    propose.add_argument("--target", required=True, help="person_ids, record_id, channel_id, description as JSON")
    propose.add_argument("--payload", required=True, help="subject, text, changes as JSON; - reads standard input")
    propose.add_argument("--reason", required=True)
    propose.add_argument("--source-kind", default="conversation")
    propose.add_argument("--source-ref", required=True, help="where the owner asked for it")
    listed = sub.add_parser("list")
    listed.add_argument("--all", action="store_true", help="include approved and discarded drafts")
    for name in ("show", *ANSWERS):
        sub.add_parser(name).add_argument("draft_id")
    return parser


def _run(args) -> dict | list[dict]:
    if args.action == "list":
        return [d for d in outbound.drafts() if args.all or d["status"] == "draft"]
    if args.action == "show":
        return outbound.load(args.draft_id)
    with lease.writing(None):
        if args.action == "propose":
            payload = sys.stdin.read() if args.payload == "-" else args.payload
            return outbound.propose(args.outbound, _object(args.target), _object(payload), args.reason,
                                    {"kind": args.source_kind, "ref": args.source_ref})
        return outbound.mark(args.draft_id, ANSWERS[args.action])


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        result = _run(args)
    except (outbound.Refused, lease.Refused) as exc:
        print(f"deskstack draft: [{exc.gate}] {exc}", file=sys.stderr)
        return exc.exit_code
    except (contracts.SchemaError, ValueError, OSError) as exc:
        print(f"deskstack draft: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

"""deskstack decide record|choose|list: the decision log (principle 13).

record  add a decision, a correction or a result to the log
choose  the owner chose an option of a pending decision: add it to the log, close the item and draft the
        announcement; nothing is sent

With DESKSTACK_RUN set, `record` and `choose` exit 3 and write nothing when that run is not a current one (gate
GT27, deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, decisions, questions
from deskstack.loops import lease


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack decide")
    sub = parser.add_subparsers(dest="action", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--decision", required=True)
    rec.add_argument("--reason", required=True)
    rec.add_argument("--decider", default="p-self")
    rec.add_argument("--source-kind", required=True)
    rec.add_argument("--source-ref", required=True)
    rec.add_argument("--kind", default="decision", choices=["decision", "correction", "result"])
    rec.add_argument("--item-id")
    rec.add_argument("--review-on")
    rec.add_argument("--category")
    rec.add_argument("--refers-to")
    rec.add_argument("--result")
    choose = sub.add_parser("choose")
    choose.add_argument("item_id")
    choose.add_argument("key", choices=[*questions.OPTION_KEYS, questions.KEEP])
    choose.add_argument("--source-ref", required=True, help="where in the conversation the owner chose")
    choose.add_argument("--reason", help="why, in the owner's words; default: the reason of the option")
    listed = sub.add_parser("list")
    listed.add_argument("--kind", choices=["decision", "correction", "result"])
    listed.add_argument("--review-due", metavar="YYYY-MM-DD", nargs="?", const="")
    return parser


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "record":
            with lease.writing(None):
                result = decisions.record(
                    args.decision, args.reason, args.decider,
                    {"kind": args.source_kind, "ref": args.source_ref}, kind=args.kind,
                    item_id=args.item_id, review_on=args.review_on, category=args.category,
                    refers_to=args.refers_to, result=args.result)
        elif args.action == "choose":
            with lease.writing(None):
                result = decisions.decide(args.item_id, args.key, args.source_ref, args.reason)
        elif args.review_due is not None:
            result = decisions.due_for_review(args.review_due or None)
        else:
            result = decisions.entries(args.kind)
    except (decisions.SourceRefused, lease.Refused) as exc:
        print(f"deskstack decide: [{exc.gate}] {exc}", file=sys.stderr)
        return 3
    except (contracts.SchemaError, ValueError) as exc:
        print(f"deskstack decide: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

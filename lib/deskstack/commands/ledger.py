"""deskstack ledger open|update|close|list|show|migrate (JSON in, JSON out).

`migrate` moves the items of ledger.jsonl into the unified ledger and makes config.json name it
(contracts/board.md, "Item records").

With DESKSTACK_RUN set, open, update, close and migrate exit 3 and write nothing when that run is not a current one
(gate GT27, deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, ledger
from deskstack.loops import lease


def _fields(text: str | None) -> dict:
    if not text:
        return {}
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("--json must be an object")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack ledger")
    sub = parser.add_subparsers(dest="action", required=True)
    opened = sub.add_parser("open")
    opened.add_argument("--kind", required=True, choices=sorted(ledger.DEFAULT_STATE))
    opened.add_argument("--title", required=True)
    opened.add_argument("--json", help="other ledger fields as a JSON object")
    updated = sub.add_parser("update")
    updated.add_argument("item_id")
    updated.add_argument("--json", required=True)
    closed = sub.add_parser("close")
    closed.add_argument("item_id")
    closed.add_argument("--reason", required=True)
    closed.add_argument("--result-link")
    closed.add_argument("--failed", action="store_true")
    listed = sub.add_parser("list")
    listed.add_argument("--state")
    listed.add_argument("--kind")
    listed.add_argument("--all", action="store_true", help="include closed items")
    shown = sub.add_parser("show")
    shown.add_argument("item_id")
    moved = sub.add_parser("migrate")
    moved.add_argument("--root", help="absolute path of the unified ledger; default: config.json ledger.root")
    moved.add_argument("--keep-unified", action="append", metavar="ITEM_ID",
                       help="an item changed on both sides: keep the unified record, leave the rows in the archive")
    return parser


def _write(args) -> dict:
    if args.action == "open":
        item_id = ledger.open_item(args.kind, args.title, **_fields(args.json))
        return ledger.fold()[item_id]
    if args.action == "update":
        return ledger.update(args.item_id, **_fields(args.json))
    if args.action == "migrate":
        return ledger.migrate(args.root, args.keep_unified)
    return ledger.close(args.item_id, args.reason, args.result_link, state="failed" if args.failed else "done")


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action in ("open", "update", "close", "migrate"):
            with lease.writing(None):
                result = _write(args)
        elif args.action == "list":
            result = ledger.list_items(args.state, args.kind, include_closed=args.all)
        else:
            result = ledger.fold().get(args.item_id)
            if result is None:
                print(f"deskstack ledger: no item {args.item_id}", file=sys.stderr)
                return 1
    except (lease.Refused, ledger.LedgerError, contracts.SchemaError, ValueError, TypeError) as exc:
        gate = getattr(exc, "gate", None)
        print(f"deskstack ledger: {'[' + gate + '] ' if gate else ''}{exc}", file=sys.stderr)
        return 3 if gate else 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

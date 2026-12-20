"""deskstack ledger open|update|close|list|show (JSON in, JSON out)."""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, ledger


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
    return parser


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "open":
            item_id = ledger.open_item(args.kind, args.title, **_fields(args.json))
            result = ledger.fold()[item_id]
        elif args.action == "update":
            result = ledger.update(args.item_id, **_fields(args.json))
        elif args.action == "close":
            result = ledger.close(args.item_id, args.reason, args.result_link,
                                  state="failed" if args.failed else "done")
        elif args.action == "list":
            result = ledger.list_items(args.state, args.kind, include_closed=args.all)
        else:
            result = ledger.fold().get(args.item_id)
            if result is None:
                print(f"deskstack ledger: no item {args.item_id}", file=sys.stderr)
                return 1
    except (ledger.LedgerError, contracts.SchemaError, ValueError, TypeError) as exc:
        gate = getattr(exc, "gate", None)
        print(f"deskstack ledger: {'[' + gate + '] ' if gate else ''}{exc}", file=sys.stderr)
        return 3 if gate else 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

"""deskstack board: the four-column status board (contracts/board.md).

  --format markdown         (default) shown in the harness
  --format json             board.schema.json
  --format agent-board      the CoS dump plus a secretary group (Agent Board shape)
  --format agent-board-html Agent Board page with the merged data, written to
                            DESKSTACK_HOME/board.html (needs cos.board_rb)
  --fold <item_id>          the owner saw a finished item; it leaves the done column
  --check                   compare a board against a fresh read of its sources (M-s4)

With DESKSTACK_RUN set, --fold and agent-board-html exit 3 and write nothing when that run is not a
current one (gate GT27, deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys

from deskstack import board, contracts, cos_reader, envprobe, ledger, store
from deskstack.loops import lease

_PAGE_SCRIPT = ('require ARGV[0]; require "json"; '
                'print Board.page(ARGV[1], JSON.parse($stdin.read))')


def _html(board_rb: str, merged: dict) -> str:
    done = subprocess.run(["ruby", "-e", _PAGE_SCRIPT, board_rb, secrets.token_hex(16)],
                          input=json.dumps(merged, ensure_ascii=False), capture_output=True,
                          text=True, timeout=cos_reader.TIMEOUT_SECONDS, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"Board.page exited {done.returncode}")
    target = store.home() / "board.html"
    with lease.writing(None):  # taken after the page is ready, so a slow renderer holds up no loop
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(done.stdout)
    return str(target)


def compare(shown: dict, fresh: dict) -> dict:
    """Items whose column, state or title differ between two boards (M-s4)."""
    def index(b):
        return {item["id"]: (column, item["state"], item["title"])
                for column, items in b["columns"].items() for item in items}
    before, after = index(shown), index(fresh)
    details = [{"id": key, "shown": list(before.get(key) or []), "source": list(after.get(key) or [])}
               for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]
    return {"checked": len(set(before) | set(after)), "mismatches": len(details),
            "details": details[:50]}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack board")
    parser.add_argument("--format", default="markdown",
                        choices=["markdown", "json", "agent-board", "agent-board-html"])
    parser.add_argument("--now", help="RFC 3339 time to render the board at")
    parser.add_argument("--fold", metavar="ITEM_ID")
    parser.add_argument("--check", metavar="BOARD_JSON",
                        help="a board JSON shown earlier; compare it with the sources now")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if args.now:
        os.environ["DESKSTACK_NOW"] = args.now
    try:
        if args.fold:
            with lease.writing(None):
                item = ledger.mark_seen(args.fold)
            print(json.dumps(item, ensure_ascii=False, indent=2))
            return 0
        config = envprobe.user_config()
        cos = cos_reader.read(config)
        built = board.build(cos)
        if args.check:
            with open(args.check, encoding="utf-8") as handle:
                result = compare(json.load(handle), built)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["mismatches"] == 0 else 1
        if args.format == "markdown":
            sys.stdout.write(board.render_markdown(built))
        elif args.format == "json":
            print(json.dumps(built, ensure_ascii=False, indent=2))
        else:
            merged = board.render_agent_board(built, cos)
            if args.format == "agent-board":
                print(json.dumps(merged, ensure_ascii=False, indent=2))
            else:
                board_rb = (config.get("cos") or {}).get("board_rb")
                if not board_rb:
                    print("deskstack board: agent-board-html needs cos.board_rb in config.json",
                          file=sys.stderr)
                    return 2
                print(_html(board_rb, merged))
    except lease.Refused as exc:
        print(f"deskstack board: [{exc.gate}] {exc}", file=sys.stderr)
        return exc.exit_code
    except (ledger.LedgerError, contracts.SchemaError, ValueError, OSError, RuntimeError,
            subprocess.TimeoutExpired) as exc:
        print(f"deskstack board: {exc}", file=sys.stderr)
        return 1
    return 0

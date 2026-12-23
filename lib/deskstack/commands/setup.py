"""deskstack setup ask|approve|register|settings: first run and guardrail settings.

ask       probe the environment, print the one setup question, record asked_at
approve   record the owner's answer (loops and the conversation reference)
register  print drafts of the loop registration; refused before approval (GT16)
settings  print Claude settings for the fake server's tool classes (GT22)

With DESKSTACK_RUN set, every action but `settings` exits 3 and writes nothing when that run is not a
current one (gate GT27, deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, envprobe, outbound, settings_gen, setup_flow
from deskstack.loops import lease


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack setup")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("ask")
    approve = sub.add_parser("approve")
    approve.add_argument("--loops", required=True, help="comma list, e.g. L1")
    approve.add_argument("--source-ref", required=True, help="where in the conversation")
    register = sub.add_parser("register")
    register.add_argument("--loops", help="comma list; default all approved loops")
    settings = sub.add_parser("settings")
    settings.add_argument("--server")
    settings.add_argument("--tool-classes", help="tool_classes JSON file (internal.schema.json)")
    return parser


def _write(args) -> dict | list[dict]:
    """The actions that write. The snapshot they change is read inside the same turn."""
    if args.action == "ask":
        asked = setup_flow.ask(envprobe.probe())
        envprobe.write(asked.pop("env"))
        return asked
    env = envprobe.read() or envprobe.probe()
    loops = [l for l in args.loops.split(",") if l] if args.loops else None
    if args.action == "approve":
        return envprobe.write(setup_flow.approve(env, loops or [], args.source_ref))
    return setup_flow.register(env, loops)


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "settings":
            classes = None
            if args.tool_classes:
                with open(args.tool_classes, encoding="utf-8") as handle:
                    classes = json.load(handle)
            result = settings_gen.generate(classes, args.server)
        else:
            with lease.writing(None):
                result = _write(args)
    except outbound.Refused as exc:
        print(f"deskstack setup: [{exc.gate}] {exc.message}", file=sys.stderr)
        return exc.exit_code
    except lease.Refused as exc:
        print(f"deskstack setup: [{exc.gate}] {exc}", file=sys.stderr)
        return exc.exit_code
    except (contracts.SchemaError, ValueError, OSError) as exc:
        print(f"deskstack setup: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

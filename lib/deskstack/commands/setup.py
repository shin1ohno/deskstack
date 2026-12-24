"""deskstack setup ask|approve|register|unregister|tick|settings: first run and guardrail settings.

ask         probe the environment, print the one setup question, record asked_at
approve     record the owner's approval of the loops (with the conversation reference)
register    register the timer on this PC, or renew it; refused before approval (GT16)
unregister  take the timer off this PC
tick        what the timer calls: bring the approved loops up to date, then `deskstack loops run`
settings    print Claude settings for the fake server's tool classes (GT22)

With DESKSTACK_RUN set, every action but `settings` exits 3 and writes nothing when that run is not a
current one (gate GT27, deskstack.loops.lease).
"""

from __future__ import annotations

import argparse
import json
import sys

from deskstack import contracts, envprobe, outbound, scheduler, settings_gen, setup_flow
from deskstack.commands import loops as loops_cmd
from deskstack.loops import lease


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskstack setup")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("ask")
    approve = sub.add_parser("approve")
    approve.add_argument("--source-ref", required=True, help="where in the conversation")
    register = sub.add_parser("register")
    register.add_argument("--loops", help="comma list; refused when one of them is not approved")
    sub.add_parser("unregister")
    sub.add_parser("tick")
    settings = sub.add_parser("settings")
    settings.add_argument("--server")
    settings.add_argument("--tool-classes", help="tool_classes JSON file (internal.schema.json)")
    return parser


def _write(args) -> dict:
    """The actions that write. The snapshot they change is read inside the same turn."""
    if args.action == "ask":
        asked = setup_flow.ask(envprobe.probe())
        envprobe.write(asked.pop("env"))
        return asked
    if args.action == "unregister":
        return scheduler.unregister()
    env = envprobe.read() or envprobe.probe()
    if args.action == "approve":
        return envprobe.write(setup_flow.approve(env, args.source_ref))
    return setup_flow.register(env, [l for l in (args.loops or "").split(",") if l])


def _tick() -> int:
    """Only a tick proves that the timer works, so a `loops run` by hand leaves no heartbeat."""
    with lease.writing(None):
        before = envprobe.read()
        if before and before.get("approval", {}).get("approved_at"):
            env = setup_flow.extend(envprobe.probe())
            if env["approval"] != before["approval"]:
                envprobe.write(env)
    code = loops_cmd.main(["run"])
    if code == 0:
        scheduler.beat()
    return code


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    try:
        if args.action == "tick":
            return _tick()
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

#!/usr/bin/env python3
"""Move a controller's unfinished ledger tasks to another verified controller.

Used by the supervision handoff in references/supervision-handoff.md: when a
controller hands work to a stand-in, takes it back, or adopts it after the owner
answered through the question tool. Each task moves with `tasks.py handoff`, so
the ledger keeps both owners and the note in its history.

The caller must resolve (through the Herdr skill's caller-context helper) to the
--to owner; otherwise nothing moves. Terminal tasks stay with --from unless
--include-report-pending asks for accepted or cancelled results that were never
reported, or --include-retirement-due asks for those whose hc worker
`tasks.py retirable` lists as an orphan of --from that passes the retirement
gate in this ledger root; that flag refuses while the --from terminal is still
live. A refusal, timeout or unreadable answer stops at that task; the run's
receipts file still records what moved, the failure and what did not move. Tasks
already moved are no longer listed under --from, so running the same command
again moves only the rest, and writes new files instead of replacing the old ones.

Host-qualified owners (ledger design M11): on a Mac whose ledger client config carries owner_host
mac.<name>, the verified caller is `mac.<name>/<local id>` (placement.proof_owner), so --to and --from name
host-qualified ids there; elsewhere ids are unqualified as before.

--via-service moves tasks through the ledger service instead of tasks.py: a cross-host handoff with no ssh.
It is PUSH ONLY (controller decision B, 2026-12-11): the service lets a controller session act only as its
own controllers, and the kernel's handoff must be submitted by the task's current owner, so --from must belong
to this host's session and the verified caller must be a controller of that session too (as in the files
mode, where the caller vouches for the move); --to may be a controller of any host that holds a service lease
(`--via-service --claim-lease --to <me>` claims it). --dry-run lists any host's live tasks. Pulling another host's tasks
(a dead Mac's, for instance) is refused with the reason: it needs a kernel `takeover` command that is a
separate, reviewed follow-up. The mode is off unless the ledger client config has "cross_host": true; set it
only where the service is authoritative for --from's tasks (design 13 M9), because this mode changes the
service only and leaves this host's files ledger as it was. So a move (not --dry-run, not --claim-lease) is
refused while the config backend is "files" or "dual": there the files ledger is authoritative, and a service
handoff would leave it naming the old owner while the service names the new one, with the old owner's later
writes parked by the mirror (M11 review N1). --claim-lease moves no task and stays allowed. A move is also
refused when the verified caller is not --from and --from's hc terminal is live (or cannot be checked): only
a live controller pushes its own tasks, and the move would supersede its service lease (M11 review N2); a
sibling's tasks move only once its terminal has finished or is gone. Handoffs are paced (--pace, 2 per
second by default; design 8.4, D9). An expired base session (`aws login` lasts 12 hours) stops the run before
anything moves, with the re-login hint.

Authoritative service (M9, client config backend "remote"): a controller writes only while it holds its lease in the
service. A takeover claims --from's lease for --to, so a late command of --from is refused ("lease_superseded")
instead of undoing the move, and renews --to's own. It moves nothing when the service does not answer. A controller
that was taken over never gets its lease back by itself: it takes its work back with takeover.py, or, for tasks it
still owns, runs `takeover.py --via-service --claim-lease --to <itself>`, which needs no "cross_host" there.
"""

import argparse
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


def _sibling(name):
    """Import a module of this directory, also when run with -I or loaded by path."""
    try:
        return __import__(name)
    except ModuleNotFoundError as error:
        if error.name != name:
            raise
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:   # its own sibling imports (ledger_model, sigv4, ...) resolve the same way
        sys.path.append(here)
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ledger_store = _sibling("ledger_store")

TASKS = Path(__file__).with_name("tasks.py")
TERMINAL = {"accepted", "cancelled"}
PACE = 0.5                   # seconds between two service handoffs: 2 per second (design 8.4, D9)
FILES_AUTHORITATIVE = ("files", "dual")   # backends whose files ledger owns the tasks (M11 review N1)
RELOGIN = "run `aws login` (or `aws login --remote` over ssh) on this host, then run takeover.py again"
HC_OWNER = re.compile(r"hc:([A-Za-z0-9_.-]+)#(t[0-9a-z]+)")
HANDOFF_FIELDS = ("quota_policy", "quota_selection", "quota_selection_history", "quota_rpc_history", "quota_episode",
                  "quota_episode_history", "policy_hold", "policy_events", "policy_releases",
                  "denied_operations", "origin", "lineage", "continuation_receipt",
                  "exclusion_audit", "exclusion_violations", "audit_unverified", "audit_invalidated",
                  "violating_workers", "source_cwd", "workspace_mode", "workspace_receipt",
                  "hc_start_reconciliations", "interruption_inspections")


CLAIMS = 5                   # tries to claim a lease that others claim at the same time


class Refused(Exception):
    """The takeover cannot start or cannot continue; the message says why."""


def state_root():
    return ledger_store.default_root()


def open_store():
    """This host's ledger store, or Refused for a client config that this build does not run."""
    try:
        return ledger_store.open(state_root())
    except ledger_store.ConfigError as error:
        raise Refused(str(error)) from None


def service_authoritative(store):
    """Whether the ledger service holds the task records and task.json is their export (remote_store.py)."""
    return getattr(store, "backend", None) == "remote"


def take_lease(store, controller, holder):
    """Claim controller's lease for holder, at whatever epoch it is now, and return the new epoch. The caller has
    verified that holder may: this locks out whoever held the lease before."""
    epoch = 0
    try:
        for _ in range(CLAIMS):
            try:
                return store.claim_lease(controller, epoch, holder=holder)
            except ValueError as error:
                if getattr(error, "reason", None) != "lease_superseded":
                    raise
                epoch = error.current_seq
    except (OSError, ValueError) as error:
        raise _service_error(error, f"claiming the service lease of {controller}") from None
    raise Refused(f"the service lease of {controller} was claimed by others {CLAIMS} times; run takeover.py again")


def run_json(argv, timeout):
    """Run a helper and parse its JSON; every way it can fail becomes Refused."""
    name = f"{Path(argv[1]).name} {argv[2]}"
    try:
        result = subprocess.run(argv, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise Refused(f"{name} timed out after {timeout} s") from error
    except OSError as error:
        raise Refused(f"{name} could not start: {error}") from error
    if result.returncode:
        raise Refused(f"{name} failed: {(result.stderr or result.stdout).strip()[:400]}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise Refused(f"{name} printed no JSON: {result.stdout.strip()[:200]}") from error


def ledger(timeout, *args):
    return run_json([sys.executable, str(TASKS), *args], timeout)


def placement():
    return _sibling("placement")


def caller_owner(timeout, service=False):
    """Return the ledger owner key of the verified caller, or raise. On a Mac with owner_host in its ledger
    client config the key is host-qualified (mac.<name>/<local id>, M11). service: the run writes to the ledger
    service (placement.caller_context)."""
    ids = placement()
    try:
        program = ids.caller_context(service)
    except ValueError as error:
        raise Refused(str(error)) from None
    found = run_json([sys.executable, str(program), "resolve"], timeout)
    if not found.get("verified"):
        raise Refused("caller context is not verified")
    if found.get("owner"):
        local = found["owner"]
    elif found.get("socket") and found.get("pane_id"):
        local = f"{found['socket']}#{found['pane_id']}"
    else:
        raise Refused("caller context names no owner")
    try:
        return ids.qualify_owner(local, ids.owner_host())
    except ValueError as error:
        raise Refused(str(error)) from None


def selected(tasks, include_report_pending, retirement_due=()):
    for task in tasks:
        if task["state"] not in TERMINAL:
            yield task
        elif include_report_pending and task.get("report_pending"):
            yield task
        elif task["id"] in retirement_due:
            yield task


def owner_terminal_state(owner, timeout):
    """`live`, `finished` or `absent`: the --from owner's terminal on its namespace's current core."""
    match = HC_OWNER.fullmatch(owner)
    if "HC_SOCKET" in os.environ:
        raise Refused("HC_SOCKET override is forbidden")
    env = dict(os.environ, HC_SESSION=match.group(1))
    try:
        result = subprocess.run(["hc", "get", "--json", match.group(2)], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=timeout, env=env)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise Refused(f"hc get {match.group(2)} failed: {error}") from error
    try:
        data = json.loads(result.stdout or result.stderr)
    except json.JSONDecodeError as error:
        raise Refused(f"hc get {match.group(2)} printed no JSON") from error
    error = data.get("error") if isinstance(data, dict) else None
    if result.returncode or error is not None:
        if isinstance(error, dict) and error.get("kind") == "not_found":
            return "absent"
        raise Refused(f"hc get {match.group(2)} failed: {json.dumps(error)[:200]}")
    if data.get("address") != match.group(2) or data.get("state") not in ("live", "finished"):
        raise Refused(f"hc get {match.group(2)} gave no terminal state")
    return data["state"]


def retirement_due(source, target, root, timeout):
    """Terminal tasks of a dead --from owner whose hc worker is due for retirement in this root."""
    ids = placement()
    try:   # both must be this host's controllers; their local ids carry the hc namespace and terminal
        host = ids.owner_host()
        local_source, local_target = ids.local_owner(source, host), ids.local_owner(target, host)
    except ValueError:
        local_source = local_target = ""
    found, mine = HC_OWNER.fullmatch(local_source), HC_OWNER.fullmatch(local_target)
    if not found or not mine or found.group(1) != mine.group(1):
        raise Refused("--include-retirement-due needs an hc owner for --from and --to in one namespace on this host")
    state = owner_terminal_state(local_source, timeout)
    if state == "live":
        raise Refused(f"owner terminal {found.group(2)} is live on this core; it still owns its workers")
    rows = ledger(timeout, "retirable", "--owner", target, "--hc-session", found.group(1))["terminals"]
    return sorted({row["task_id"] for row in rows
                   if row.get("class") == "orphan" and row.get("owner") == source and row.get("gate") == "pass"
                   and isinstance(row.get("root"), str) and Path(row["root"]).resolve() == root})


def summary(root, task):
    attempts = task.get("attempts") or []
    last = attempts[-1] if attempts else {}
    number = last.get("number")
    watches = []
    for role, record in [('worker', last), *[('helper', h) for h in last.get('helpers', [])]]:
        placement = record.get('placement') or {}
        pane = record.get('pane') or placement.get('pane')
        if pane:
            watches.append(dict(task_id=task['id'], attempt=number, role=role, pane=pane,
                agent=record.get('agent'), target=placement.get('target'),
                allocation_id=placement.get('allocation_id'), creator_owner=placement.get('creator_owner'),
                creation_receipt=placement.get('creation_receipt'), creation_sha256=placement.get('creation_sha256'),
                requires_identity_inventory=True, armed=False))
    result = {"id": task["id"], "state": task["state"], "topic": task.get("topic", "")[:160],
            "attempt": number, "max_attempts": task.get("max_attempts"),
            "pane": last.get("pane"), "agent": last.get("agent"),
            "envelope": str(root / task["id"] / f"envelope-{number}.json") if number else None,
            "placement": last.get('placement'), "watches": watches,
            "supervision": "Verify every recorded target and receipt, arm each inherited file-aware watch before yielding; creator receipts and group-close rights do not transfer."}
    result.update({key: task[key] for key in HANDOFF_FIELDS if key in task})
    return result


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--from", dest="source", help="Current ledger owner key")
    parser.add_argument("--to", dest="target", required=True,
                        help="New ledger owner key; must be the verified caller (with --via-service: any "
                             "host's controller holding a service lease; the caller is on --from's host)")
    parser.add_argument("--note", help="Why the work moves; cite the owner's decision file")
    parser.add_argument("--via-service", action="store_true",
                        help="Move through the ledger service (cross-host, push only; needs \"cross_host\": "
                             "true in the ledger client config)")
    parser.add_argument("--claim-lease", action="store_true",
                        help="With --via-service: claim the service lease of --to (the verified caller) so "
                             "another host can hand tasks to it; moves nothing")
    parser.add_argument("--pace", type=float, default=PACE,
                        help=f"Seconds between two service handoffs (default {PACE}: 2 per second)")
    parser.add_argument("--out", help="Directory for this run's moved and receipts files")
    parser.add_argument("--dry-run", action="store_true", help="List what would move; change nothing")
    parser.add_argument("--include-report-pending", action="store_true",
                        help="Also move terminal tasks whose result was never reported")
    parser.add_argument("--include-retirement-due", action="store_true",
                        help="Also move terminal tasks whose hc worker retirable lists as a due orphan of "
                             "--from (hc owners only; refused while the --from terminal is live)")
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="Seconds allowed for each helper call (default 60)")
    args = parser.parse_args(argv)
    if args.claim_lease:
        if not args.via_service:
            parser.error("--claim-lease needs --via-service")
        if args.source or args.dry_run or args.include_report_pending or args.include_retirement_due:
            parser.error("--claim-lease takes only --to")
    else:
        if not args.source:
            parser.error("--from is required")
        if args.note is None or not args.note.strip():
            parser.error("--note must not be blank")
    if args.via_service and args.include_retirement_due:
        parser.error("--include-retirement-due works on this host's files ledger only")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.pace < 0:
        parser.error("--pace must not be negative")
    return args


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------
# --via-service: cross-host handoff through the ledger service (M11, push only)

def _service_error(error, what):
    """A seam error as a Refused that says what to do; credentials_expired names the re-login."""
    kind = getattr(error, "kind", None)
    if kind == "credentials_expired":
        return Refused(f"{what}: credentials_expired ({error}); {RELOGIN}")
    if kind is not None:
        return Refused(f"{what}: unavailable ({kind}: {error})")
    return Refused(f"{what}: {type(error).__name__}: {error}")


def service_context(timeout, local=False):
    """(client, config, session, host qualifier, verified caller) for --via-service, or Refused. local: the run stays
    on this host, so it does not need "cross_host"."""
    client = _sibling("ledger_client")
    try:
        config = client.read_config()
    except client.ConfigError as error:
        raise Refused(str(error)) from None
    if config.get("cross_host") is not True and not local:
        raise Refused("cross-host handoff is off on this host: the ledger client config has no "
                      "\"cross_host\": true (M11; set it only where the service is authoritative for the "
                      "tasks that move, design 13 M9)")
    if config.get("boundary") != "personal" or not isinstance(config.get("session_name"), str):
        raise Refused("cross-host handoff needs a personal ledger client config with a session_name")
    ids = placement()
    try:
        host = ids.owner_host()
    except ValueError as error:
        raise Refused(str(error)) from None
    session = config["session_name"]
    if host is not None and host != session:
        raise Refused("owner_host and session_name differ in the ledger client config")
    return client, config, session, host, caller_owner(timeout, service=True)


def session_of(owner):
    """The service session an owner id belongs to: its qualifying session (mac.<name>) or, for an unqualified
    id, the legacy controller host's session."""
    try:
        placement().split_owner(owner)
    except ValueError as error:
        raise Refused(f"{owner}: {error}") from None
    # The service's own rule (ledger_model.controller_session = lambda_handler.Caller.owns), not a local copy.
    # The legacy host's session is a site value (site.json legacy_session, the service's CONTROLLER_LEGACY_SESSION).
    session = _sibling("ledger_model").controller_session(owner)
    if session is not None:
        return session
    try:
        legacy = _sibling("cos_site").value("legacy_session")
    except ValueError as error:   # cos_site.SiteError: a broken site file is never read as "no value"
        raise Refused(str(error)) from None
    if legacy is None:
        raise Refused(f"{owner}: an unqualified owner id belongs to the legacy controller host, and site.json "
                      f"names no legacy_session")
    return legacy


def open_service(client, config):
    try:
        return client.open_remote(config)
    except Exception as error:   # model.Unavailable for a refused config; the seam's errors carry .kind
        raise _service_error(error, "the ledger service cannot be opened") from None


def claim_service_lease(args):
    store = open_store()
    here = service_authoritative(store)
    client, config, session, _host, caller = service_context(args.timeout, local=here)
    if caller != args.target:
        raise Refused(f"caller {caller} is not --to {args.target}")
    if session_of(args.target) != session:
        raise Refused(f"--to {args.target} belongs to session {session_of(args.target)}, not this host ({session})")
    if here:   # through the store, which keeps the epoch for this host's later commands
        epoch = take_lease(store, args.target, args.target)
        return {"via_service": True, "claimed": args.target, "epoch": epoch, "session": session}
    remote = open_service(client, config)
    try:
        epoch = remote.claim_lease(args.target, holder="takeover.py --claim-lease")
    except Exception as error:
        raise _service_error(error, f"claiming the service lease of {args.target}") from None
    return {"via_service": True, "claimed": args.target, "epoch": epoch, "session": session}


def files_authoritative(config):
    """Refuse a service move while this host's files ledger is authoritative (M11 review N1)."""
    backend = config.get("backend", "files")
    if backend in FILES_AUTHORITATIVE:
        raise Refused(f"a --via-service move is refused while the ledger client backend is {json.dumps(backend)}: "
                      f"the files ledger is authoritative here, so the service handoff would leave it naming the "
                      f"old owner (split ownership; the old owner's later writes are parked by the mirror). Move "
                      f"tasks with --via-service only after this host's authority flip (design 13 M9); until then "
                      f"use the files handoff (takeover.py without --via-service). --dry-run and --claim-lease "
                      f"stay available.")


def sibling_not_live(source, caller, host, timeout):
    """A caller other than --from may push --from's tasks only when --from's hc terminal is not live: a live
    controller pushes its own tasks, and the move would supersede its service lease (M11 review N2)."""
    if caller == source:
        return
    try:
        local = placement().local_owner(source, host)
    except ValueError as error:
        raise Refused(f"the verified caller {caller} is not --from {source}, and {error}") from None
    if not HC_OWNER.fullmatch(local):
        raise Refused(f"the verified caller {caller} is not --from {source}, and --from is not an hc owner whose "
                      f"terminal can be checked; run takeover.py --via-service as {source} itself")
    state = owner_terminal_state(local, timeout)
    if state == "live":
        raise Refused(f"the verified caller {caller} is not --from {source}, whose hc terminal "
                      f"{HC_OWNER.fullmatch(local).group(2)} is live: a live controller pushes its own tasks "
                      f"(run takeover.py --via-service as {source}); a sibling's tasks move only once its terminal "
                      f"has finished or is gone")


def service_takeover(args):
    client, config, session, host, caller = service_context(args.timeout)
    if session_of(caller) != session:
        raise Refused(f"the verified caller {caller} is not a controller of this host's session {session}")
    if args.source == args.target:
        raise Refused("--from and --to are the same owner")
    # Listing (--dry-run) reads any host's live tasks: the read function has no owner restriction. A move is
    # a push by the owning host: the service accepts a handoff only from the session that owns --from.
    if not args.dry_run and session_of(args.source) != session:
        raise Refused(f"pull is not supported: --from {args.source} belongs to session {session_of(args.source)}, "
                      f"not this host ({session}). The ledger service lets only the owning session move a task, "
                      f"so a cross-host move is a push: a controller of {session_of(args.source)} runs takeover.py "
                      f"--via-service --from {args.source} --to <its new owner>. Taking over a dead host's tasks "
                      f"needs the kernel `takeover` command, a separate reviewed follow-up (decision B).")
    if not args.dry_run:
        files_authoritative(config)
        sibling_not_live(args.source, caller, host, args.timeout)
    remote = open_service(client, config)
    try:
        listed = remote.call("read", "live", owner=args.source)
    except Exception as error:
        raise _service_error(error, f"listing the tasks of {args.source} in the service") from None
    moving = [{"id": item["task"], "state": item.get("state"), "seq": item.get("seq"),
               "topic": (item.get("topic") or "")[:160], "report_pending": bool(item.get("report_pending"))}
              for item in listed
              if item.get("state") not in TERMINAL or (args.include_report_pending and item.get("report_pending"))]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    store = open_store()
    here = service_authoritative(store)
    out = Path(args.out).expanduser() if args.out else store.root_path(f"takeover-{stamp}")
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    kind = "dry-run" if args.dry_run else "run"
    moved_file = out / f"moved-service-{kind}-{stamp}.json"
    receipts_file = None if args.dry_run else out / f"receipts-service-{stamp}.json"
    write_json(moved_file, moving)
    receipts, failure, epoch = [], None, None
    if not args.dry_run:
        try:
            try:
                if moving and here:   # through the store, which keeps the epoch for this host's later commands
                    epoch = take_lease(store, args.source, caller)
                elif moving:   # the kernel checks the actor's lease; claiming it renews this controller's own
                    epoch = remote.claim_lease(args.source, holder="takeover.py --via-service")
            except Refused:
                raise
            except Exception as error:
                raise _service_error(error, f"claiming the service lease of {args.source}") from None
            for index, item in enumerate(moving):
                if index and args.pace:
                    time.sleep(args.pace)
                command = {"type": "handoff", "task_id": item["id"], "request_id": "m11-" + uuid.uuid4().hex,
                           "actor": args.source, "lease_epoch": epoch, "expected_seq": item["seq"],
                           "payload": {"to": args.target, "note": args.note}}
                try:
                    result = remote.submit(command)
                except Exception as error:
                    # A lost answer may still have committed; the service's task record is the truth.
                    failure = {"id": item["id"], "error": str(_service_error(error, "handoff")),
                               "check": f"the service's task {item['id']} (read function `task`) decides whether it moved"}
                    break
                receipts.append({"id": item["id"], "owner": args.target, "seq": result.get("seq"),
                                 "request_id": command["request_id"], "replayed": result.get("replayed")})
                if here:
                    # The read under the lock writes task.json again. The move stands also when that fails: the next
                    # command that reads the task does the same.
                    with contextlib.suppress(OSError, ValueError), store.lock():
                        store.read_task(item["id"])
        except Refused as error:
            failure = {"id": None, "error": str(error)}
        finally:
            done = {item["id"] for item in receipts}
            write_json(receipts_file, {
                "via_service": True, "from": args.source, "to": args.target, "note": args.note,
                "session": session, "lease_epoch": epoch, "moved": receipts, "failure": failure,
                "files_ledger": ("the moved tasks were exported" if here
                                 else "unchanged (the service carries the move; design 13 M9)"),
                "not_moved": [item["id"] for item in moving if item["id"] not in done]})
    states = {}
    for item in moving:
        states[item["state"]] = states.get(item["state"], 0) + 1
    report = {"dry_run": args.dry_run, "via_service": True, "from": args.source, "to": args.target,
              "session": session, "selected": len(moving), "moved": len(receipts), "states": states,
              "failure": failure, "moved_file": str(moved_file),
              "receipts_file": str(receipts_file) if receipts_file else None}
    if failure:
        raise Refused(json.dumps(report, ensure_ascii=False))
    return report


def takeover(args):
    if args.via_service:
        return claim_service_lease(args) if args.claim_lease else service_takeover(args)
    caller = caller_owner(args.timeout)
    if caller != args.target:
        raise Refused(f"caller {caller} is not --to {args.target}")
    if args.source == args.target and not args.dry_run:
        raise Refused("--from and --to are the same owner")
    store = open_store()
    root = store.root
    due = retirement_due(args.source, args.target, root, args.timeout) if args.include_retirement_due else []
    listing = ("list", "--owner", args.source) + (("--all",) if due else ())
    answer = ledger(args.timeout, *listing)
    if answer.get("stale"):
        raise Refused(f"the list of {args.source}'s tasks is stale, and only the ledger service can say what moves: "
                      f"{answer.get('stale_reason')}")
    listed = answer["tasks"]
    moving = [summary(root, task) for task in selected(listed, args.include_report_pending, due)]
    # Each run writes its own files, so a rerun after a failure keeps the earlier record.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = Path(args.out).expanduser() if args.out else store.root_path(f"takeover-{stamp}")
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    kind = "dry-run" if args.dry_run else "run"
    moved_file = out / f"moved-{kind}-{stamp}.json"
    receipts_file = None if args.dry_run else out / f"receipts-{stamp}.json"
    write_json(moved_file, moving)
    receipts, failure, holder = [], None, ()
    if not args.dry_run:
        try:
            if moving and service_authoritative(store):
                try:
                    take_lease(store, args.source, args.target)
                    take_lease(store, args.target, args.target)
                    holder = ("--lease-holder", args.target)
                except Refused as error:
                    failure = {"id": None, "error": str(error)}
            for item in () if failure else moving:
                try:
                    result = ledger(args.timeout, "handoff", item["id"], "--owner", args.source,
                                    "--to", args.target, "--note", args.note, *holder)
                    inherited = summary(root, result['task'])
                    receipt = {"id": item["id"], "owner": result["task"]["owner"],
                                     "at": result["task"]["history"][-1]["at"],
                                     "placement": inherited['placement'], "watches": inherited['watches']}
                    receipt.update({key: inherited[key] for key in HANDOFF_FIELDS if key in inherited})
                    receipts.append(receipt)
                except (Refused, KeyError, TypeError, IndexError) as error:
                    # A timed-out handoff may still have landed; the ledger history is the truth.
                    failure = {"id": item["id"], "error": str(error),
                               "check": f"tasks.py show {item['id']} decides whether it moved"}
                    break
        finally:
            done = {item["id"] for item in receipts}
            write_json(receipts_file, {
                "from": args.source, "to": args.target, "note": args.note, "moved": receipts,
                "failure": failure,
                "not_moved": [item["id"] for item in moving if item["id"] not in done]})
    states = {}
    for item in moving:
        states[item["state"]] = states.get(item["state"], 0) + 1
    report = {"dry_run": args.dry_run, "from": args.source, "to": args.target,
              "selected": len(moving), "moved": len(receipts), "states": states, "retirement_due": due,
              "failure": failure, "moved_file": str(moved_file),
              "watches_to_arm": [watch for item in moving for watch in item['watches']],
              "receipts_file": str(receipts_file) if receipts_file else None}
    if failure:
        raise Refused(json.dumps(report, ensure_ascii=False))
    return report


def main(argv=None):
    args = parse(sys.argv[1:] if argv is None else argv)
    try:
        print(json.dumps(takeover(args), ensure_ascii=False))
    except Refused as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

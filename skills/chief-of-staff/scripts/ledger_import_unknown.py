#!/usr/bin/env python3
"""Import the tasks the remote ledger does not know, through the importer's existing write path.

Why such tasks exist (the controller host, 2026-12-18): the dual write (ledger_client.Mirror) sends a task only
when tasks.py writes it, and it went live on 2026-12-11 (#1454); the shadow import loop (ledger_import.py --loop)
sends only settled tasks: terminal with report_pending false (ledger_import.settled). A task last written before the
dual write and not settled (terminal with report_pending true, or still in a live or needs-user state) is taken by
neither path, so the read function answers "unknown task" for it and the reads cache that answer
(read-cache/tasks/<id>.json holding only unknown_at).

This tool takes exactly those tasks, by default the ids the read cache holds as unknown, and for each one:

1. inspects task.json locally (no network): readable, its id matches the directory, in tasks.py's save format
   (the importer's projection renders back the same bytes), its imported snapshot passes the client-side
   checks, and the task directory has been quiet for --quiet-seconds (a task being written goes through the
   dual write instead). A task failing one of these is skipped with that reason and never sent;
2. asks the read function for the task (read-only): a task the service already knows is never written again,
   so a second run writes nothing (idempotent), whatever the manifest says;
3. --dry-run: lists every item the import would send, per task and in total, and writes nothing anywhere;
   --apply: sends those items with ledger_import.Importer through ledger_import.RemoteSink (the control
   function's `import` route: put-if-absent items, a task.json sha256 guard, HEAD last), with a manifest of its
   own (import-unknown-manifest.json, so the 5-minute loop's manifest is never written concurrently);
4. --verify: asks the read function for every selected task and compares the answer with task.json (parsed
   content and key order, as `ledger_client.py reads parity`): equal, differs or unknown, per task id.

Only the items the shadow loop writes for a task are sent (events, HEAD, owned indices, pane sentinels, acks,
worker files, evidence references); the shared mutable items (Linear parents, lineage heads, records, journal)
wait for the quiesced import at the authority flip, as for the loop.

Usage: ledger_import_unknown.py --root <state root> --config <client config> (--dry-run | --apply | --verify)
           [--ids <file> | --ids-from-cache <read-cache/tasks dir>] [--state <client state dir>]
           [--quiet-seconds N] [--plan <file>] [--max-requests N] [--deadline S] [--pace S]
The client state dir (COS_LEDGER_STATE, default ~/.local/state/cos-ledger) holds the role sessions' caches and
the manifest; --ids-from-cache defaults to <state>/read-cache/tasks. Standard library only.
"""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
from item_store import item_size  # noqa: E402

TASK_ID = re.compile(r"[0-9a-f]{16}")
PROBE_TIMEOUT = 5.0           # one read request; a task with a long history takes over 0.5 s (b109dfe38bce42fe)
PROBE_RETRIES = 2
MANIFEST = "import-unknown-manifest.json"

# What inspect() finds, in the order it checks. Only "ready" is ever sent.
LOCAL_OUTCOMES = ("no-task-file", "unreadable", "id-mismatch", "not-save-format", "withheld", "active", "ready")
# What the read function says about a ready task. Only "unknown" is ever written.
REMOTE_OUTCOMES = ("unknown", "known-equal", "known-diverged", "refused", "probe-failed")


def state_dir(value=None):
    return Path(value or os.environ.get("COS_LEDGER_STATE") or "~/.local/state/cos-ledger").expanduser()


def ids_from_cache(cache_dir):
    """The ids the reads cached as unknown to the service: entries holding unknown_at and no task record."""
    found = []
    folder = Path(cache_dir)
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if not (path.suffix == ".json" and TASK_ID.fullmatch(path.stem)) or path.is_symlink() or not path.is_file():
            continue
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and "unknown_at" in entry and "task" not in entry:
            found.append(path.stem)
    return found


def ids_from_file(path):
    """One task id per line; blank lines and #-comments are ignored; anything else must be a task id."""
    ids = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        if not TASK_ID.fullmatch(text):
            raise SystemExit(f"{path}:{number}: not a task id")
        ids.append(text)
    return sorted(set(ids))


def parse_time(text):
    """Epoch seconds of tasks.py's ISO 8601 times (with an offset), or None."""
    try:
        stamp = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return stamp.timestamp() if stamp.tzinfo is not None else None


def last_change(task_dir, task):
    """The newest lstat mtime of what the importer reads (ledger_import.quiescent's set, settled or not)."""
    times = ledger_import._entry_times(task_dir)
    for folder in (task_dir / "inbox", task_dir / "inbox" / "read"):
        if folder.is_dir() and not folder.is_symlink():
            times.extend(ledger_import._entry_times(folder))
    for rel in ledger_import.evidence_paths(task):
        try:
            times.append(os.lstat(task_dir / rel).st_mtime)
        except FileNotFoundError:
            continue
    return max(times)


def inspect(root, task_id, now, quiet_seconds):
    """Local facts about one selected task and whether it may be sent (no network)."""
    task_dir = Path(root) / task_id
    row = {"id": task_id, "local": None, "state": None, "owner": None, "report_pending": None,
           "created_at": None, "updated_at": None, "age_days": None, "quiet_seconds": None, "history": None}
    path = task_dir / "task.json"
    if path.is_symlink() or not path.is_file():
        row["local"] = "no-task-file"
        return row, None, None
    try:
        raw = path.read_bytes()
        task = json.loads(raw)
    except (OSError, ValueError):
        row["local"] = "unreadable"
        return row, None, None
    if not isinstance(task, dict) or task.get("id") != task_id:
        row["local"] = "id-mismatch"
        return row, None, None
    created = parse_time(task.get("created_at"))
    row.update(state=task.get("state"), owner=task.get("owner"), report_pending=task.get("report_pending"),
               created_at=task.get("created_at"), updated_at=task.get("updated_at"),
               age_days=round((now - created) / 86400, 1) if created is not None else None,
               history=len(task.get("history") or []))
    events, source_sha = ledger_import.task_events(task, raw)
    if model.render_task(model.project(events)) != raw:
        row["local"] = "not-save-format"   # the service's projection would not equal the file
        return row, None, None
    if not ledger_import.sendable(model.event_key(task_id, 1), {"doc": model.event_doc(events[0]),
                                                                "source_sha256": source_sha}):
        row["local"] = "withheld"          # a secret-shaped value or an oversized snapshot: never leaves the host
        return row, None, None
    try:
        quiet = now - last_change(task_dir, task)
    except OSError:
        row["local"] = "unreadable"
        return row, None, None
    row["quiet_seconds"] = round(quiet)
    if quiet < quiet_seconds:
        row["local"] = "active"            # being written: the dual write carries it
        return row, None, None
    row["local"] = "ready"
    return row, task, raw


def same_record(remote_task, local_task):
    """reads parity's test: equal content and equal key order."""
    return remote_task == local_task and \
        json.dumps(remote_task, ensure_ascii=False) == json.dumps(local_task, ensure_ascii=False)


def probe(remote, task_id, local_task, sleep=time.sleep):
    """What the read function holds for one task: one of REMOTE_OUTCOMES. Read-only."""
    for attempt in range(PROBE_RETRIES + 1):
        try:
            answer = remote.task(task_id)
        except model.Rejected as error:
            return "unknown" if "unknown task" in str(error) else "refused"
        except model.Unavailable:
            if attempt < PROBE_RETRIES:
                sleep(1.0 + attempt)
                continue
            return "probe-failed"
        if not isinstance(answer, dict) or answer.get("id") != task_id:
            return "refused"
        return "known-equal" if same_record(answer, local_task) else "known-diverged"
    return "probe-failed"


class RecordingSink:
    """The dry run's sink: answers every item "added" and writes nothing. It applies RemoteSink's client-side
    checks, so an item the real run would withhold shows as withheld here, and it counts the requests the real
    run would make (ledger_import._chunks over what is not withheld)."""

    def __init__(self):
        self.items, self.requests, self.withheld = [], 0, 0

    def __call__(self, items, guard=None):
        results, outgoing = [], []
        for item in items:
            key, attrs = (item["pk"], item["sk"]), {k: v for k, v in item.items() if k not in {"pk", "sk"}}
            if ledger_import.sendable(key, attrs):
                results.append({"status": "added"})
                outgoing.append(item)
            else:
                results.append({"status": "rejected", "reason": "withheld by the client-side checks"})
                self.withheld += 1
            self.items.append({"task": (guard or {}).get("task"), "pk": item["pk"], "sk": item["sk"],
                               "bytes": item_size(item),
                               "sent": results[-1]["status"] == "added"})
        self.requests += sum(1 for _chunk in ledger_import._chunks(outgoing))
        return results


def item_kinds(importer):
    return dict(sorted(importer.added.items()))


def run(root, ids, remote, *, sink=None, now=None, quiet_seconds=ledger_import.LOOP_QUIET_SECONDS):
    """Inspect, probe and (dry run: sink None) plan or (apply: a RemoteSink) import each selected task.
    Returns the receipt: one row per id, plus totals. When the sink's budget ends (ledger_import.BudgetSpent)
    the run stops there with complete False; every write is put-if-absent, so the next run continues."""
    now = time.time() if now is None else now
    recorder = RecordingSink() if sink is None else None
    rows, complete = [], True
    for task_id in ids:
        row, task, _raw = inspect(root, task_id, now, quiet_seconds)
        rows.append(row)
        if task is None or not complete:
            continue
        row["remote"] = probe(remote, task_id, task)
        if row["remote"] != "unknown":
            continue
        importer = ledger_import.Importer(None, None, sink=recorder or sink)
        before = len(recorder.items) if recorder else None
        try:
            result = importer.task(Path(root), Path(root) / task_id)
        except ledger_import.BudgetSpent:
            row["write"], complete = "budget", False
            continue
        row["items_by_kind"] = item_kinds(importer)
        row["items"] = sum(importer.added.values())
        row["existing"] = sum(importer.existing.values())
        row["conflicts"] = importer.conflicts
        row["errors"] = importer.errors
        if recorder is not None:
            row["write"] = "planned"
            row["keys"] = [[entry["pk"], entry["sk"]] for entry in recorder.items[before:] if entry["sent"]]
        elif result is None:
            row["write"] = "changed" if importer.changed else "failed"
        else:
            row["write"] = "imported" if not importer.errors else "imported-with-errors"
    return receipt(rows, recorder, complete)


def receipt(rows, recorder=None, complete=True):
    local = Counter(row["local"] for row in rows)
    remote = Counter(row.get("remote") for row in rows if row.get("remote"))
    writes = Counter(row.get("write") for row in rows if row.get("write"))
    result = {"selected": len(rows), "local": dict(sorted(local.items())), "remote": dict(sorted(remote.items())),
              "write": dict(sorted(writes.items())),
              "tasks_to_write": sum(1 for row in rows if row.get("write") in {"planned", "imported",
                                                                               "imported-with-errors"}),
              "items": sum(row.get("items", 0) for row in rows), "complete": complete, "rows": rows}
    if recorder is not None:
        result.update(dry_run=True, requests=recorder.requests, withheld=recorder.withheld)
    return result


def verify(root, ids, remote):
    """Per task id: the read function's answer compared with task.json. Read-only."""
    rows, tally = [], Counter()
    for task_id in ids:
        path = Path(root) / task_id / "task.json"
        raw = local = None
        try:
            if path.is_file() and not path.is_symlink():
                raw = path.read_bytes()
                local = json.loads(raw)
        except (OSError, ValueError):
            local = None
        if local is None:
            outcome = "no-task-file"
        else:
            found = probe(remote, task_id, local)
            outcome = {"known-equal": "equal", "known-diverged": "differs"}.get(found, found)
        tally[outcome] += 1
        rows.append({"id": task_id, "verify": outcome,
                     "sha256": hashlib.sha256(raw).hexdigest() if local is not None else None})
    return {"selected": len(rows), "verify": dict(sorted(tally.items())),
            "all_equal": bool(rows) and tally["equal"] == len(rows), "rows": rows}


# ---------------------------------------------------------------------------------------------------------
# The live service

def open_reader(config_path, state):
    """RemoteLedger on the read function, as the controller role, its session cached under <state>/creds."""
    import ledger_client
    config = ledger_import.load_remote_config(config_path)
    if config.get("transport") == "inproc":   # the in-process handler of the tests (COS_LEDGER_CONFIG only)
        return ledger_client.open_inproc(config)
    import aws_creds
    ledger_client.remote_config(config)
    session = aws_creds.RoleSession(config["source_profile"], config["roles"]["controller"], config["session_name"],
                                    region=config["region"], cache_path=Path(state) / "creds" / "controller.json")
    return ledger_client.RemoteLedger(config, session, timeout=PROBE_TIMEOUT)


def open_sink(config_path, state, args, reader):
    """ledger_import's RemoteSink with this tool's own manifest under <state>."""
    config = ledger_import.load_remote_config(config_path)
    options = {}
    if config.get("transport") == "inproc":
        session, options["opener"] = reader.credentials, reader.opener
    else:
        import aws_creds
        session = aws_creds.RoleSession(config["source_profile"], config["roles"]["controller"],
                                        config["session_name"], region=config["region"],
                                        cache_path=Path(state) / "creds" / "import.json")
    manifest = ledger_import.Manifest(args.manifest or Path(state) / MANIFEST, config["urls"]["control"])
    return ledger_import.RemoteSink(config["urls"]["control"], session, region=config["region"], manifest=manifest,
                                    max_requests=args.max_requests, pace=args.pace, deadline=args.deadline,
                                    **options)


def summary_line(result):
    return {key: value for key, value in result.items() if key not in {"rows"}}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--root", required=True, help="the CoS state root (the task directories)")
    cli.add_argument("--config", required=True, help="the cos-ledger client config")
    cli.add_argument("--state", help="the client state dir (default COS_LEDGER_STATE or ~/.local/state/cos-ledger)")
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--dry-run", action="store_true", help="list what would be written; write nothing")
    action.add_argument("--apply", action="store_true", help="import the unknown tasks")
    action.add_argument("--verify", action="store_true", help="compare each task.json with the service's answer")
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--ids", help="a file of task ids, one per line")
    source.add_argument("--ids-from-cache", help="a read-cache/tasks dir: the ids it holds as unknown")
    cli.add_argument("--quiet-seconds", type=float, default=ledger_import.LOOP_QUIET_SECONDS)
    cli.add_argument("--plan", help="write the full receipt (every row, every key on a dry run) here")
    cli.add_argument("--manifest", help=f"apply: the manifest (default <state>/{MANIFEST})")
    cli.add_argument("--max-requests", type=int, default=None)
    cli.add_argument("--deadline", type=float, default=None)
    cli.add_argument("--pace", type=float, default=4.0, help="apply: seconds between requests (design 8.4)")
    args = cli.parse_args(argv)
    state = state_dir(args.state)
    root = Path(args.root).expanduser()
    ids = ids_from_file(args.ids) if args.ids else ids_from_cache(args.ids_from_cache or state / "read-cache" / "tasks")
    try:
        remote = open_reader(args.config, state)
        if args.verify:
            result = verify(root, ids, remote)
        elif args.dry_run:
            result = run(root, ids, remote, quiet_seconds=args.quiet_seconds)
        else:
            sink = open_sink(args.config, state, args, remote)
            try:
                result = run(root, ids, remote, sink=sink, quiet_seconds=args.quiet_seconds)
            finally:
                sink.manifest.save()
            result.update(requests=sink.requests, sent=sink.sent, server_added=sink.added, cached=sink.cached)
    except (model.Unavailable, model.Rejected, ledger_import.Forbidden, ledger_import.credential_error()) as error:
        print(json.dumps({"error": error.__class__.__name__, "detail": str(error)}), file=sys.stderr)
        return 2
    if args.plan:
        Path(args.plan).write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(summary_line(result), ensure_ascii=False))
    if args.verify:
        return 0 if result["all_equal"] else 1
    return 0 if not any(row.get("errors") for row in result.get("rows", [])) else 1


if __name__ == "__main__":
    sys.exit(main())

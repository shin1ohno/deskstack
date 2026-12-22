#!/usr/bin/env python3
"""Export an ItemStore back to today's file ledger layout (ledger design 4.5 rollback, C10).

The exporter enumerates tasks, lineages and journal days through the IDX# partitions and writes
<task>/task.json (render_task of the replayed events), inbox/ and inbox/read/ messages, checklist-,
state-, digest-, events- and envelope- files, check evidence from local blobs, .quota-lineage chains,
linear-*.json, journal/*.md, items/events.jsonl and skills-records/<month>.jsonl. Files are written 0600 in 0700
directories through a temporary file and a rename. The destination must be empty or absent: export never merges into a
live ledger.

With --from service the source is the ledger service that the client config names, and only the task records are
exported (M9 plan d6f96c738c684dad T5): the other files of a ledger stay on the host. The export calls two read
operations, task_list and record, and writes nothing to the service.

Usage: ledger_export.py --from sqlite:<path> --to files:<dir> [--blobs <dir>]
       ledger_export.py --from service --tasks-only --to files:<dir> [--pace <seconds>]
Exit 2: the service gave no complete answer. What was exported until then stays in <dir>.
"""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import ledger_model as model
from ledger_import import ITEM_LOG, ITEMS_DIR, RECORDS, SKILLS_DIR, body_bytes, skills_file
from item_store import SqliteItemStore

WORKER_NAMES = {"CHK": "checklist-{n}.json", "HOOK": "state-{n}.json", "DIG": "digest-{n}.json",
                "ENV": "envelope-{n}.json", "HEF": "events-{n}.jsonl"}
# The table gives 25 RCU/s to all its readers; an export may take 12 of them on average. On 2026-12-20 the records of
# the 1,145 live tasks took 5,978 RCU, 5.2 each, so one request per 0.5 s takes at most 10.4 RCU/s.
PACE_SECONDS = 0.5
REQUEST_SECONDS = 10.0   # one request, with the refresh of the session (up to 4.6 s) that the first one may need
TRIES = 3                # requests per question while the service cannot be reached


def write_file(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".export-", dir=path.parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def task_ids(store):
    return [item["task"] for item in store.query("IDX#TASK")]


def export_task(store, task_id, dest, blob_dir):
    items = store.query("T#" + task_id)
    events = [json.loads(item["doc"]) for item in items if item["sk"].startswith("EV#")]
    projection = model.project(events)
    directory = dest / task_id
    write_file(directory / "task.json", model.render_task(projection))
    written = 1
    acked = {item["sk"].split("#", 2)[2] for item in items if item["sk"].startswith("ACK#")}
    partitions = {item["attempt"] for item in items if item["sk"].startswith("WP#")}
    partitions.update(range(1, len(projection.get("attempts") or []) + 1))
    for number in sorted(partitions):
        worker = store.query(model.worker_pk(task_id, number))
        lines = [item for item in worker if item["sk"].startswith("HE#")]
        for item in worker:
            sk = item["sk"]
            if sk.startswith("MSG#"):
                name = sk[4:]
                write_file(directory / "inbox" / ("read" if name in acked else "") / name, body_bytes(item))
            elif sk == "HEF":
                write_file(directory / WORKER_NAMES["HEF"].format(n=number),
                           "".join(line["body"] for line in lines).encode("utf-8"))
            elif sk in WORKER_NAMES:
                write_file(directory / WORKER_NAMES[sk].format(n=number), body_bytes(item))
            else:
                continue
            written += 1
    for item in items:
        if item["sk"].startswith("FILE#") and blob_dir:
            source = Path(blob_dir) / "sha256" / item["sha256"][:2] / item["sha256"]
            if source.is_file():
                write_file(directory / item["sk"][5:], source.read_bytes())
                written += 1
    return written


def empty_directory(path):
    """path as an empty directory, created if absent."""
    path = Path(path)
    if path.exists() and any(path.iterdir()):
        raise SystemExit(f"export destination {path} is not empty")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def export_ledger(store, dest, blob_dir=None):
    dest = empty_directory(dest)
    files = tasks = 0
    for task_id in task_ids(store):
        files += export_task(store, task_id, dest, blob_dir)
        tasks += 1
    for index in store.query("IDX#LIN"):
        origin_key = index["origin_key"]
        lines = store.query("LIN#" + origin_key, prefix="E#")
        write_file(dest / ".quota-lineage" / (origin_key + ".jsonl"), "".join(item["line"] for item in lines).encode())
        files += 1
    if (dest / ".quota-lineage").exists():
        os.chmod(dest / ".quota-lineage", 0o700)
    for name, key in RECORDS.items():
        item = store.get(*model.record_key(key))
        if item:
            write_file(dest / name, body_bytes(item))
            files += 1
    for index in store.query("IDX#JOURNAL"):
        day = index["day"]
        lines = store.query(model.journal_pk(day))
        write_file(dest / "journal" / (day + ".md"), "".join(item["text"] for item in lines).encode("utf-8"))
        files += 1
    receipt = {"tasks": tasks, "files": files}
    items = export_items(store, dest)
    if items:
        receipt.update(files=files + 1, items=items)
    months = store.query("IDX#SKR")
    if months:
        receipt.update(files=receipt["files"] + len(months), skills_records=0)
    for month in months:
        rows = store.query(model.skills_month_pk(month["month"]))
        write_file(dest / SKILLS_DIR / (month["month"] + ".jsonl"), skills_file(rows))
        receipt["skills_records"] += len(rows)
    return receipt


def export_items(store, dest):
    """items/events.jsonl from the item events in the order IDX#ITEMLOG holds them (the order the files had or the
    store appended them), one stored doc per line; the number of items written, 0 (and no file) when there are none."""
    lines, items = [], set()
    for row in store.query("IDX#ITEMLOG"):
        stored = store.get(*model.item_event_key(row["item"], row["seq"]))
        if stored is None:
            raise SystemExit(f"item log names a missing event: {row['item']} seq {row['seq']}")
        lines.append(stored["doc"] + "\n")
        items.add(row["item"])
    if not lines:
        return 0
    write_file(dest / ITEMS_DIR / ITEM_LOG, "".join(lines).encode("utf-8"))
    os.chmod(dest / ITEMS_DIR, 0o700)
    return len(items)


class ServiceTasks:
    """The task records of the ledger service, read at most once per `pace` seconds.

    A request that did not reach the service is sent again. A throttled one is not: the run then takes more of the
    table than it may, so it ends (model.Unavailable)."""

    def __init__(self, remote, pace=PACE_SECONDS):
        self.remote, self.pace, self.requests = remote, pace, 0

    def _ask(self, request):
        for left in reversed(range(TRIES)):
            if self.requests:
                time.sleep(self.pace)
            self.requests += 1
            try:
                return request(time.monotonic() + REQUEST_SECONDS)
            except model.Unavailable as error:
                if not left or error.kind not in {"network", "busy"}:
                    raise

    def ids(self):
        found, after = [], None
        while True:
            page = self._ask(lambda deadline: self.remote.task_list(after, deadline=deadline))
            if not all(map(model.TASK_ID.fullmatch, page["tasks"])):   # each one becomes a directory name
                raise model.Rejected("the service lists an id that is no task id")
            found += page["tasks"]
            after = page["next"]
            if after is None:
                return found

    def task(self, task_id):
        """The task as the service holds it; None when it has no such task."""
        try:
            answer = self._ask(lambda deadline: self.remote.record(task_id, deadline=deadline))
        except model.Rejected as error:
            if "unknown task" in str(error):
                return None
            raise
        task = answer["task"]
        if task.get("id") != task_id or model.task_digest(task) != answer["sha256"]:
            raise model.Unavailable("network", f"the record of {task_id} does not match its digest")
        return task


def with_service(work, pace):
    """work(ServiceTasks) for the service of the client config, as an exit code: 2 when the service gave no complete
    answer."""
    import ledger_client as client   # here: an export from SQLite needs no client
    try:
        return work(ServiceTasks(client.open_remote(client.read_config()), pace))
    except (model.LedgerError, client.ConfigError, client.Forbidden) as error:
        print(json.dumps({"error": type(error).__name__, "detail": str(error)}), file=sys.stderr)
        return 2


def export_service(service, dest):
    tasks = 0
    for task_id in service.ids():
        task = service.task(task_id)
        if task is None:
            raise model.Rejected(f"the service lists task {task_id} and has no record of it")
        write_file(dest / task_id / "task.json", model.render_task(task))
        tasks += 1
    print(json.dumps({"tasks": tasks, "files": tasks}))
    return 0


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--from", dest="source", required=True)
    cli.add_argument("--to", required=True)
    cli.add_argument("--blobs")
    cli.add_argument("--tasks-only", action="store_true", help="the task records alone: what --from service exports")
    cli.add_argument("--pace", type=float, default=PACE_SECONDS,
                     help="--from service: seconds between requests (default %(default)s)")
    args = cli.parse_args(argv)
    service = args.source == "service"
    if not (service or args.source.startswith("sqlite:")) or service != args.tasks_only \
            or not args.to.startswith("files:"):
        raise SystemExit("usage: --from sqlite:<path> --to files:<dir>, "
                         "or --from service --tasks-only --to files:<dir>")
    if service:
        dest = empty_directory(args.to[len("files:"):])
        return with_service(lambda tasks: export_service(tasks, dest), args.pace)
    path = args.source[len("sqlite:"):]
    store = SqliteItemStore(path)
    blob_dir = args.blobs or str(Path(path).expanduser().parent / "blobs")
    print(json.dumps(export_ledger(store, args.to[len("files:"):], blob_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

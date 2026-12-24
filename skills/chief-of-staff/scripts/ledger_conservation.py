#!/usr/bin/env python3
"""Conservation checks C1-C10, C12, C14 and C15 (first ledger design section 9, adapted by the ledger design section 14).

The checks compare a frozen copy of the file ledger with the items an import produced and with the files
an export wrote back. Each check returns pass/fail and the counts behind it; `negative_controls` injects
one loss per check into a copy of the store (or the export) and requires that check to fail.

Usage:
  ledger_conservation.py --frozen <dir> --store sqlite:<path> --blobs <dir> --work <dir>
                         [--parity-endpoint http://127.0.0.1:8000] [--negative-controls] [--out <json>]
  ledger_conservation.py --freeze <dir> --to files:<dir> [--out <json>]
  ledger_conservation.py --frozen <dir> --service --tasks-only [--pace <seconds>] [--out <json>]

--parity-endpoint names a DynamoDB Local server on this machine. C12 deletes and re-creates --parity-table there, so an
endpoint is refused before anything runs (exit 2) unless its host is localhost, 127.x.x.x or [::1]. The calls go to it
directly, whatever proxy the environment names.

--freeze makes the frozen copy: the files that the importer reads, and no others. C10 compares every file, so it fails
on a copy that holds more, such as an envelope-1.fixed.json. It counts the files left out of the directories that the
importer reads from; --out names them. The work trees below a task directory are not searched.

--service compares the frozen task.json files, byte for byte, with the records of the ledger service that the client
config names (M9 plan d6f96c738c684dad T5, gate G3b). It only reads. Exit 1: a task is diverged or missing. Exit 2:
the service gave no complete answer, so there is no verdict. A task that changes after the freeze is diverged.

C11 (restore drill) and C13 (work boundary) run at M4w/M12 and are not part of this module. C14 is the item version
(unified ledger, plan section 4.2): the item records of the frozen copy against the store's, event for event. It runs
only when the frozen copy or the store holds an item, so a ledger without items reports C1-C10 as before. C15 compares
the skills records in the same way, and runs only when either side holds one.
"""

import argparse
from collections import Counter
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit
import urllib.request

import ledger_model as model
from ledger_export import PACE_SECONDS, empty_directory, export_ledger, with_service, write_file
from ledger_import import Importer, ITEM_LOG, ITEMS_DIR, SKILLS_DIR, TASK_DIR, WORKER_FILES, INBOX_ATTEMPT, RECORDS, \
    body_bytes, evidence_paths
from ledger_core import item_store_events
from item_store import SqliteItemStore
from ledger_store import OWNER_INDEX

HERE = Path(__file__).resolve().parent


def load_tasks_module():
    if "tasks" in sys.modules:
        return sys.modules["tasks"]
    sys.path.insert(0, str(HERE))
    spec = importlib.util.spec_from_file_location("tasks", HERE / "tasks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["tasks"] = module
    spec.loader.exec_module(module)
    return module


def frozen_tasks(root):
    result = {}
    for path in sorted(Path(root).iterdir()):
        if TASK_DIR.fullmatch(path.name) and (path / "task.json").is_file():
            raw = (path / "task.json").read_bytes()
            result[path.name] = (json.loads(raw), raw)
    return result


def freeze(source, dest):
    """Copy the files of the ledger at source that the importer reads to dest: {"files", "kept", "left_out_files"}.

    The importer itself runs over source, with every item it makes thrown away, and each file it reads is written to
    dest as it was read. So the copy follows the importer's rules without stating them here."""
    source, dest = Path(source), empty_directory(dest)
    kept = set()

    class Copied(type(source)):
        """A path whose read_bytes also writes the copy. The paths derived from it are of this class too."""

        def read_bytes(self):
            data = super().read_bytes()
            name = self.relative_to(source)
            if name not in kept:
                write_file(dest / name, data)
                kept.add(name)
            return data

    # store: anything but None, which means the remote mode. That mode withholds a task with a secret-shaped value.
    importer = Importer(store=(), sink=lambda items, guard=None: [{"status": "added"}] * len(items))
    root = Copied(source)
    folders = [path for path in sorted(root.iterdir()) if TASK_DIR.fullmatch(path.name)
               and (path / "task.json").is_file()]
    tasks = [task for task in [importer.task(root, folder) for folder in folders] if task]
    importer.lineage(root, tasks)
    importer.records(root)
    importer.journal(root)
    importer.items(root)
    importer.skills_records(root)
    # A file that the importer reads but cannot parse is in the copy too, and the import of the copy reports it.
    beside = {path.relative_to(source) for folder in {Path(), *(name.parent for name in kept)}
              for path in (source / folder).iterdir() if path.is_file()}
    return {"files": len(kept | beside), "kept": len(kept), "left_out_files": sorted(map(str, beside - kept))}


def compare_service(frozen, service):
    """The frozen tasks against the records of a ledger_export.ServiceTasks: tasks = equal + diverged + missing."""
    listed = set(service.ids())
    diverged, missing = [], []
    for task_id, (_task, raw) in sorted(frozen.items()):
        task = service.task(task_id) if task_id in listed else None
        if task is None:
            missing.append(task_id)
        elif model.render_task(task) != raw:
            diverged.append(task_id)
    return {"tasks": len(frozen), "equal": len(frozen) - len(diverged) - len(missing), "diverged": diverged,
            "missing": missing, "service_only": sorted(listed - set(frozen))}


def store_projection(store, task_id):
    events = [json.loads(item["doc"]) for item in store.query("T#" + task_id, prefix="EV#")]
    return model.project(events) if events else None


def result(name, failures, **counts):
    return {"check": name, "pass": not failures, "failures": failures[:20], "failure_count": len(failures), **counts}


def c1_census(frozen, store):
    want = set(frozen)
    indexed = {item["task"] for item in store.query("IDX#TASK")}
    heads = {task_id for task_id in indexed if store.get(*model.head_key(task_id))}
    failures = sorted(want ^ indexed) + sorted(indexed - heads)
    return result("C1 census", failures, frozen=len(want), indexed=len(indexed), with_head=len(heads))


def counts_of(task):
    attempts = task.get("attempts") or []
    return {"history": len(task.get("history") or []), "attempts": len(attempts),
            "checks": sum(len(a.get("checks") or []) for a in attempts), "prs": len(task.get("pr") or []),
            "linear_history": len((task.get("linear") or {}).get("history") or []),
            "envelope_sha256": task.get("envelope_sha256")}


def c2_counts(frozen, store):
    failures, totals = [], Counter()
    for task_id, (task, _raw) in frozen.items():
        items = store.query("T#" + task_id)
        projection = store_projection(store, task_id) or {}
        head = next((i for i in items if i["sk"] == "HEAD"), {})
        want = counts_of(task)
        have = {"history": sum(len(json.loads(i["doc"])["history"]) for i in items if i["sk"].startswith("EV#")),
                "attempts": sum(1 for i in items if i["sk"].startswith("A#")),
                "checks": sum(1 for i in items if i["sk"].startswith("CK#")),
                "prs": sum(1 for i in items if i["sk"].startswith("PR#")),
                "linear_history": counts_of(projection)["linear_history"],
                "envelope_sha256": head.get("envelope_sha256")}
        for key in want:
            if key != "envelope_sha256":
                totals[key] += want[key]
        if want != have:
            failures.append({"task": task_id, "frozen": want, "store": have})
    return result("C2 per-task counts", failures, **dict(totals))


def c3_projection(frozen, store):
    tasks = load_tasks_module()
    failures, raw_equal = [], 0
    for task_id, (task, raw) in frozen.items():
        projection = store_projection(store, task_id)
        if projection is None:
            failures.append({"task": task_id, "error": "no events"})
            continue
        left = model.canonical(tasks.normalize_linear(json.loads(json.dumps(projection))))
        right = model.canonical(tasks.normalize_linear(json.loads(raw)))
        if left != right:
            failures.append({"task": task_id})
        if model.render_task(projection) == raw:
            raw_equal += 1
    return result("C3 projection equality", failures, tasks=len(frozen), render_byte_equal=raw_equal)


def frozen_worker_facts(task_dir):
    facts = Counter()
    digests = {}
    inbox = task_dir / "inbox"
    for folder, kind in ((inbox, "unread"), (inbox / "read", "read")):
        if folder.is_dir():
            for path in folder.iterdir():
                if path.is_file() and not path.name.startswith("."):
                    match = INBOX_ATTEMPT.match(path.name)
                    facts[(kind, int(match.group(1)) if match else 0)] += 1
    for path in task_dir.iterdir():
        for pattern, kind in WORKER_FILES.items():
            match = pattern.fullmatch(path.name)
            if match and path.is_file():
                raw = path.read_bytes()
                digests[(kind, int(match.group(1)))] = hashlib.sha256(raw).hexdigest()
                if kind == "HEF":
                    facts[("hook-events", int(match.group(1)))] += len(raw.decode().splitlines())
    return facts, digests


def c4_worker_facts(frozen_root, frozen, store):
    failures, totals = [], Counter()
    for task_id in frozen:
        facts, digests = frozen_worker_facts(Path(frozen_root) / task_id)
        items = store.query("T#" + task_id)
        acked = Counter(int(i["sk"].split("#")[1]) for i in items if i["sk"].startswith("ACK#"))
        partitions = {i["attempt"] for i in items if i["sk"].startswith("WP#")}
        have, have_digests = Counter(), {}
        for number in partitions:
            for item in store.query(model.worker_pk(task_id, number)):
                sk = item["sk"]
                if sk.startswith("MSG#"):
                    have[("messages", number)] += 1
                elif sk.startswith("HE#"):
                    have[("hook-events", number)] += 1
                elif sk in {"CHK", "HOOK", "DIG", "ENV", "HEF"}:
                    have_digests[(sk, number)] = item["sha256"]
        want = Counter()
        for (kind, number), count in facts.items():
            if kind in {"unread", "read"}:
                want[("messages", number)] += count
                totals["messages"] += count
            else:
                want[(kind, number)] += count
                totals[kind] += count
        want_read = Counter({number: count for (kind, number), count in facts.items() if kind == "read"})
        # An empty events file counts zero events. Before Python 3.10 a Counter with a zero count differs from one
        # without the key; the unary plus drops the zero counts.
        if +want != +have or digests != have_digests or +want_read != +acked:
            failures.append({"task": task_id})
        totals["state_files"] += len(digests)
        totals["read"] += sum(want_read.values())
    return result("C4 worker facts", failures, **dict(totals))


def evidence_resolution(root, task):
    marker = "/" + task["id"] + "/"
    rows = []
    for attempt in task.get("attempts") or []:
        for check in attempt.get("checks") or []:
            name = check.get("file") or ""
            if marker not in name:
                rows.append((check.get("id"), "outside"))
                continue
            path = Path(root) / task["id"] / name.split(marker, 1)[1]
            if not path.is_file():
                rows.append((check.get("id"), "missing"))
            elif hashlib.sha256(path.read_bytes()).hexdigest() == check.get("sha256"):
                rows.append((check.get("id"), "resolved"))
            else:
                rows.append((check.get("id"), "changed-since-check"))
    return rows


def c5_evidence(frozen_root, exported_root, frozen):
    failures, totals = [], Counter()
    for task_id, (task, _raw) in frozen.items():
        before = evidence_resolution(frozen_root, task)
        after = evidence_resolution(exported_root, task)
        totals.update(state for _id, state in before)
        if before != after:
            failures.append({"task": task_id, "frozen": before, "exported": after})
        sha = task.get("envelope_sha256")
        if sha:
            attempts = task.get("attempts") or []
            path = Path(frozen_root) / task_id / f"envelope-{len(attempts)}.json"
            exported = Path(exported_root) / task_id / f"envelope-{len(attempts)}.json"
            same = (path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha)
            again = (exported.is_file() and hashlib.sha256(exported.read_bytes()).hexdigest() == sha)
            totals["envelope_sha_resolved" if same else "envelope_sha_unresolved"] += 1
            if same != again:
                failures.append({"task": task_id, "envelope": sha})
    return result("C5 evidence", failures, **dict(totals))


def lineage_view(frozen_root, work):
    """A byte-identical copy of the frozen task.json files and .quota-lineage with the owner-only modes tasks.py
    requires (an index file must be exactly 0600). The frozen copy itself is read-only (0400/0500) and is never
    chmod-ed; only C6 reads it through this view."""
    view = fresh_dir(work, "lineage-view")
    copied = 0
    sources = sorted(Path(frozen_root).glob(".quota-lineage/*.jsonl")) + sorted(Path(frozen_root).glob("*/task.json"))
    for source in sources:
        target = view / source.relative_to(frozen_root)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = source.read_bytes()
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(data).digest():
            raise RuntimeError(f"lineage view copy differs: {source}")
        copied += 1
    return view, copied


def parsed_tasks(tasks, root):
    """Every task record under root, read once for all the lineage snapshots of C6. None when one cannot be read:
    each snapshot then reads the ledger itself, and its outcome holds the error that it meets."""
    try:
        return [tasks.normalize_linear(task) for task in tasks.ledger_at(root).iter_tasks(encoding="utf-8")]
    except (ValueError, OSError, KeyError):
        return None


def c6_lineage(frozen_root, exported_root, frozen, store, view=None):
    """view: lineage_view(frozen_root, work)[0]; tasks.py reads the frozen side through it."""
    tasks = load_tasks_module()
    frozen_root = view or frozen_root
    failures, totals = [], Counter()
    origins = {}
    for task_id, (task, _raw) in frozen.items():
        if task.get("origin"):
            origins.setdefault(model.lineage_origin_key(task["origin"]), task_id)
    sides = [(label, root, parsed_tasks(tasks, root))
             for label, root in (("frozen", frozen_root), ("exported", exported_root))]
    for origin_key, task_id in sorted(origins.items()):
        task = frozen[task_id][0]
        head = store.get(*model.lineage_head_key(origin_key))
        outcome = {}
        for label, root, candidates in sides:
            try:
                index = tasks.read_lineage_index(Path(root), task["origin"])
                outcome[label + "_head"] = index["heads"][-1]
            except (ValueError, OSError) as error:
                outcome[label + "_head"] = "error: " + str(error)
            try:
                outcome[label + "_spent"] = tasks.lineage_snapshot(
                    Path(root), json.loads(json.dumps(task)), _candidates=candidates)["spent"]
            except (ValueError, OSError, KeyError) as error:
                outcome[label + "_spent"] = "error: " + str(error)
        outcome["store_head"] = head.get("chain_head") if head else None
        outcome["store_spent"] = len(head["spent_keys"]) if head else None
        totals["origins"] += 1
        consistent = (outcome["frozen_head"] == outcome["exported_head"]
                      and outcome["frozen_spent"] == outcome["exported_spent"])
        if isinstance(outcome["frozen_head"], str) and not outcome["frozen_head"].startswith("error"):
            consistent = consistent and outcome["store_head"] == outcome["frozen_head"]
        else:
            totals["source_chain_errors"] += 1
        if isinstance(outcome["frozen_spent"], int):
            consistent = consistent and outcome["store_spent"] == outcome["frozen_spent"]
            totals["spent_compared"] += 1
        else:
            totals["source_snapshot_errors"] += 1
        if not consistent:
            failures.append({"origin": origin_key, **outcome})
    return result("C6 lineage", failures, **dict(totals))


def c7_linear(frozen_root, store):
    failures = []
    for name, key in RECORDS.items():
        path = Path(frozen_root) / name
        item = store.get(*model.record_key(key))
        if path.is_file() != (item is not None) or (item and body_bytes(item) != path.read_bytes()):
            failures.append({"record": name})
    return result("C7 linear records", failures, records=len(RECORDS) - len(failures))


def c8_journal(frozen_root, store):
    failures, total = [], 0
    folder = Path(frozen_root) / "journal"
    days = {path.stem: len(path.read_bytes().decode().splitlines()) for path in folder.glob("*.md")} if folder.is_dir() else {}
    have = {item["day"]: len(store.query(model.journal_pk(item["day"]))) for item in store.query("IDX#JOURNAL")}
    if days != have:
        failures.append({"frozen": days, "store": have})
    total = sum(days.values())
    return result("C8 journal", failures, days=len(days), lines=total)


def c9_idempotency(frozen_root, store, blob_dir):
    second = Importer(store, blob_dir).run(frozen_root)
    failures = [] if second["added"] == 0 else [{"added": second["added_by_kind"]}]
    return result("C9 idempotency", failures, second_run_added=second["added"], second_run_existing=second["existing"])


def tree(root):
    """{path: bytes} of every file under root but the owner index, which `list` (tasks_outputs runs it) writes there
    and no store holds."""
    root = Path(root)
    index = {root / OWNER_INDEX, root / (OWNER_INDEX + ".tmp")}
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*")
            if path not in index and path.is_file()}


def tasks_outputs(root, frozen):
    """`tasks.py list --all --owner <o>` for every owner and `show <id>` for every task, through tasks.run."""
    tasks = load_tasks_module()
    parser = tasks.parser()   # one for every command: building it takes longer than a `show`
    outputs = {}
    previous = os.environ.get("COS_STATE_DIR")
    os.environ["COS_STATE_DIR"] = str(root)
    try:
        owners = sorted({task["owner"] for task, _raw in frozen.values()})
        commands = [["list", "--all", "--owner", owner] for owner in owners] + [["show", t] for t in sorted(frozen)]
        for argv in commands:
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    args = parser.parse_args(argv)
                    print(json.dumps(tasks.run(args, Path(root)), ensure_ascii=False))
                except (ValueError, OSError, KeyError, TypeError) as error:
                    print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
            outputs[" ".join(argv)] = (stdout.getvalue(), stderr.getvalue())
    finally:
        if previous is None:
            os.environ.pop("COS_STATE_DIR", None)
        else:
            os.environ["COS_STATE_DIR"] = previous
    return outputs


def c10_round_trip(frozen_root, exported_root, frozen):
    failures = []
    left, right = tree(frozen_root), tree(exported_root)
    for name in sorted(set(left) | set(right)):
        if left.get(name) != right.get(name):
            failures.append({"file": name, "frozen": name in left, "exported": name in right})
    before, after = tasks_outputs(frozen_root, frozen), tasks_outputs(exported_root, frozen)
    for command in before:
        if before[command] != after.get(command):
            failures.append({"command": command})
    errors = sum(1 for out, err in before.values() if err)
    return result("C10 round trip", failures, files=len(left), commands=len(before), command_errors_both_sides=errors)


def frozen_item_lines(root):
    """The lines of <root>/items/events.jsonl, newline kept; [] when the ledger has no item."""
    path = Path(root) / ITEMS_DIR / ITEM_LOG
    return path.read_bytes().decode("utf-8").splitlines(keepends=True) if path.is_file() else []


def c14_items(frozen_root, store):
    """C14 item records: the store holds the frozen item log event for event, in the same order and with the same
    text, one IDX#ITEM entry and one HEAD at the last seq per item, and every item projects as the frozen events do."""
    lines = frozen_item_lines(frozen_root)
    frozen = [json.loads(line) for line in lines]
    failures = []
    try:
        held = item_store_events(store)
    except model.Rejected as error:
        held = []
        failures.append({"log": str(error)})
    docs = [model.event_doc(event) for event in held]
    if [line[:-1] for line in lines] != docs:
        failures.append({"log": "item events differ", "frozen": len(lines), "store": len(docs)})
    want = {item_id: model.project_item(rows) for item_id, rows in _by_item(frozen).items()}
    try:
        have = {item_id: model.project_item(rows) for item_id, rows in _by_item(held).items()}
    except model.Rejected as error:
        have = {}
        failures.append({"projection": str(error)})
    indexed = {row["item"] for row in store.query("IDX#ITEM")}
    for item_id in sorted(set(want) | set(have) | indexed):
        head = store.get(*model.item_head_key(item_id))
        if want.get(item_id) != have.get(item_id):
            failures.append({"item": item_id, "error": "projection differs"})
        if item_id not in indexed or head is None or head.get("seq") != len(_by_item(frozen).get(item_id, [])):
            failures.append({"item": item_id, "error": "index or HEAD differs"})
    return result("C14 items", failures, items=len(want), events=len(frozen))


def frozen_skills_records(root):
    """{month: [line, ...]} of <root>/skills-records/<month>.jsonl; {} when the ledger has no skills record."""
    return {path.stem: path.read_bytes().decode("utf-8").split("\n")[:-1]
            for path in sorted((Path(root) / SKILLS_DIR).glob("*.jsonl"))}


def c15_skills_records(frozen_root, store):
    """C15 skills records: the store lists the frozen months and no other, and holds each frozen record with the same
    text, at the key and with the receive time that the text gives."""
    frozen = frozen_skills_records(frozen_root)
    listed = {row["month"] for row in store.query("IDX#SKR")}
    failures = [{"month": month, "frozen": month in frozen, "listed": month in listed}
                for month in sorted(set(frozen) ^ listed)]
    for month, lines in frozen.items():
        try:
            want = [model.skills_record_item(json.loads(line)) for line in lines]
        except (ValueError, model.Rejected) as error:
            failures.append({"month": month, "error": str(error)})
            continue
        have = store.query(model.skills_month_pk(month))
        if have != want or [row["doc"] for row in have] != lines:
            failures.append({"month": month, "frozen": len(want), "store": len(have)})
    return result("C15 skills records", failures, records=sum(map(len, frozen.values())), months=len(frozen))


def _by_item(events):
    by_item = {}
    for event in events:
        by_item.setdefault(event["item_id"], []).append(event)
    return by_item


def projection_digests(store, task_ids):
    return {task_id: hashlib.sha256(model.canonical(store_projection(store, task_id)).encode()).hexdigest()
            for task_id in task_ids}


def c12_parity(left_store, right_store, task_ids):
    left, right = projection_digests(left_store, task_ids), projection_digests(right_store, task_ids)
    failures = [{"task": t} for t in task_ids if left[t] != right[t]]
    digest = hashlib.sha256(model.canonical(left).encode()).hexdigest()
    return result("C12 backend parity", failures, tasks=len(task_ids), all_projections_sha256=digest)


def replay_into(source_store, target_store, task_ids):
    """Copy every task's event items (the full event log) into another backend, as C12 requires."""
    copied = 0
    for task_id in task_ids:
        for item in source_store.query("T#" + task_id, prefix="EV#"):
            target_store.put_if_absent(item)
            copied += 1
    return copied


def fresh_dir(parent, stem):
    """A new directory under parent; earlier runs are kept, never deleted."""
    parent = Path(parent)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for number in range(1, 10000):
        path = parent / f"{stem}-{number}"
        try:
            path.mkdir(mode=0o700)
            return path
        except FileExistsError:
            continue
    raise RuntimeError(f"no free directory name under {parent}")


def run_all(frozen_root, store, blob_dir, work):
    frozen = frozen_tasks(frozen_root)
    exported = fresh_dir(work, "exported")
    export_receipt = export_ledger(store, exported, blob_dir)
    checks = [c1_census(frozen, store), c2_counts(frozen, store), c3_projection(frozen, store),
              c4_worker_facts(frozen_root, frozen, store), c5_evidence(frozen_root, exported, frozen),
              c6_lineage(frozen_root, exported, frozen, store, lineage_view(frozen_root, work)[0]),
              c7_linear(frozen_root, store),
              c8_journal(frozen_root, store), c9_idempotency(frozen_root, store, blob_dir),
              c10_round_trip(frozen_root, exported, frozen)]
    if frozen_item_lines(frozen_root) or item_store_events(store):
        # C14 only where a side holds an item, so a ledger without items reports C1-C10 as before.
        checks.append(c14_items(frozen_root, store))
    if frozen_skills_records(frozen_root) or store.query("IDX#SKR"):
        checks.append(c15_skills_records(frozen_root, store))
    return {"export": export_receipt, "checks": checks}


# ---------------------------------------------------------------------------------------------------------
# Negative controls: one injected loss per check must make that check fail for that reason.

def copy_store(path, target):
    source = sqlite3.connect(path)
    source.execute(f"VACUUM INTO '{target}'")
    source.close()
    return SqliteItemStore(target, check_modes=False)


def delete_item(store, pk, sk):
    store.connection.execute("DELETE FROM items WHERE pk = ? AND sk = ?", (pk, sk))


def first_item(store, like):
    row = store.connection.execute("SELECT pk, sk FROM items WHERE pk || '|' || sk LIKE ? ORDER BY pk, sk LIMIT 1",
                                   (like,)).fetchone()
    if row is None:
        raise RuntimeError(f"negative control found no item like {like}")
    return row


def negative_controls(frozen_root, store_path, blob_dir, work):
    frozen = frozen_tasks(frozen_root)
    work = fresh_dir(work, "negative")
    view, _copied = lineage_view(frozen_root, work)
    outcomes = []

    def control(name, inject, check):
        target = work / (name.replace(" ", "-") + ".sqlite3")
        mutated = copy_store(store_path, target)
        detail = inject(mutated)
        verdict = check(mutated)
        outcomes.append({"control": name, "injected": detail, "check": verdict["check"],
                         "failed_as_required": not verdict["pass"], "failure_count": verdict["failure_count"]})
        mutated.close()

    def drop(like):
        def inject(store):
            pk, sk = first_item(store, like)
            delete_item(store, pk, sk)
            return f"deleted {pk}/{sk}"
        return inject

    def drop_last_event(store):
        pk, sk = store.connection.execute(
            "SELECT pk, max(sk) FROM items WHERE sk LIKE 'EV#%' AND pk LIKE 'T#%' GROUP BY pk "
            "HAVING count(*) > 1 ORDER BY pk LIMIT 1").fetchone()
        delete_item(store, pk, sk)
        return f"deleted {pk}/{sk}"

    def corrupt_lineage(store):
        pk, sk = first_item(store, "LIN#%|E#000001")
        store.connection.execute("UPDATE items SET body = json_set(body, '$.line', '{}' || char(10)) "
                                 "WHERE pk = ? AND sk = ?", (pk, sk))
        return f"truncated {pk}/{sk}"

    def export_of(store, label):
        destination = work / ("export-" + label)
        export_ledger(store, destination, blob_dir)
        return destination

    control("C1 lost task", drop("IDX#TASK|%"), lambda s: c1_census(frozen, s))
    control("C2 lost history entry", drop_last_event, lambda s: c2_counts(frozen, s))
    control("C3 lost history entry", drop_last_event, lambda s: c3_projection(frozen, s))
    control("C4 lost inbox message", drop("W#%|MSG#%"), lambda s: c4_worker_facts(frozen_root, frozen, s))
    control("C5 lost evidence file", drop("T#%|FILE#%"),
            lambda s: c5_evidence(frozen_root, export_of(s, "c5"), frozen))
    control("C6 truncated lineage chain", corrupt_lineage,
            lambda s: c6_lineage(frozen_root, export_of(s, "c6"), frozen, s, view))
    control("C7 lost linear record", drop("REC#linear|%"), lambda s: c7_linear(frozen_root, s))
    control("C8 lost journal line", drop("J#%|L#%"), lambda s: c8_journal(frozen_root, s))
    control("C9 partial earlier import", drop("T#%|EV#%"), lambda s: c9_idempotency(frozen_root, s, blob_dir))
    control("C10 lost inbox message", drop("W#%|MSG#%"),
            lambda s: c10_round_trip(frozen_root, export_of(s, "c10"), frozen))
    if frozen_item_lines(frozen_root):
        control("C14 lost item event", drop("ITEM#%|EV#%"), lambda s: c14_items(frozen_root, s))
    if frozen_skills_records(frozen_root):
        control("C15 lost skills record", drop("SKR#%|%"), lambda s: c15_skills_records(frozen_root, s))
    return outcomes


def write_report(out, report):
    if out:
        Path(out).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


OCTET = "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
LOOPBACK = re.compile(rf"(localhost|127(\.{OCTET}){{3}}|\[::1\])(:[0-9]{{1,5}})?")


def on_this_machine(endpoint):
    """True for an http(s) URL whose whole netloc is a loopback host and an optional port.

    The netloc is not split further: urlsplit reads the host of `[::1].name` as ::1, and the connection goes to the
    whole name.
    """
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and LOOPBACK.fullmatch(parts.netloc) is not None


@contextlib.contextmanager
def no_proxy():
    """urllib connects directly. A proxy would look for the loopback address on its own machine."""
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    try:
        yield
    finally:
        urllib.request.install_opener(None)


def freeze_main(args):
    report = freeze(args.freeze, args.to[len("files:"):])
    write_report(args.out, report)
    print(json.dumps({"files": report["files"], "kept": report["kept"], "left_out": len(report["left_out_files"])}))
    return 0


def service_main(args):
    frozen = frozen_tasks(args.frozen)
    if not frozen:
        raise SystemExit(f"no task in {args.frozen}")

    def compare(service):
        report = compare_service(frozen, service)
        write_report(args.out, report)
        print(json.dumps(report))
        return 1 if report["diverged"] or report["missing"] else 0
    return with_service(compare, args.pace)


def parity_check(args, store, report):
    """C12 and its negative control, on a table that is deleted before and after."""
    from item_store import DynamoItemStore
    dynamo = DynamoItemStore(args.parity_table, endpoint=args.parity_endpoint)
    dynamo.delete_table()
    dynamo.create_table()
    ids = sorted(frozen_tasks(args.frozen))
    copied = replay_into(store, dynamo, ids)
    parity = c12_parity(store, dynamo, ids)
    parity["events_replayed"] = copied
    report["checks"].append(parity)
    pk, sk = store.connection.execute(
        "SELECT pk, max(sk) FROM items WHERE sk LIKE 'EV#%' GROUP BY pk HAVING count(*) > 1 ORDER BY pk LIMIT 1").fetchone()
    saved = dynamo.get(pk, sk)
    dynamo.call("DeleteItem", {"TableName": dynamo.table, "Key": {"pk": {"S": pk}, "sk": {"S": sk}}})
    negative = c12_parity(store, dynamo, ids)
    report.setdefault("negative_controls", []).append({
        "control": "C12 event dropped from dynamodb-local", "injected": f"deleted {pk}/{sk}",
        "check": negative["check"], "failed_as_required": not negative["pass"],
        "failure_count": negative["failure_count"]})
    dynamo.put_if_absent(saved)
    dynamo.delete_table()


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--freeze", metavar="DIR", help="copy the files of this ledger that the importer reads")
    cli.add_argument("--to", metavar="files:DIR", help="--freeze: an empty or absent directory")
    cli.add_argument("--frozen")
    cli.add_argument("--service", action="store_true", help="compare with the ledger service, not with a store")
    cli.add_argument("--tasks-only", action="store_true", help="the task records alone: what --service compares")
    cli.add_argument("--pace", type=float, default=PACE_SECONDS,
                     help="--service: seconds between requests (default %(default)s)")
    cli.add_argument("--store")
    cli.add_argument("--blobs")
    cli.add_argument("--work")
    cli.add_argument("--parity-endpoint", metavar="URL",
                     help="a DynamoDB Local server on this machine; --parity-table is deleted and re-created there")
    cli.add_argument("--parity-table", default="cos-ledger-c12")
    cli.add_argument("--negative-controls", action="store_true")
    cli.add_argument("--out")
    args = cli.parse_args(argv)
    if args.parity_endpoint and not on_this_machine(args.parity_endpoint):
        cli.error("--parity-endpoint must name localhost, 127.x.x.x or [::1]: its table is deleted")
    if args.freeze is not None:
        if args.frozen or args.service or args.store or not (args.to or "").startswith("files:"):
            cli.error("--freeze <dir> goes with --to files:<dir>")
        return freeze_main(args)
    if args.service or args.tasks_only:
        if not (args.frozen and args.service and args.tasks_only) or args.store or args.negative_controls:
            cli.error("--service compares tasks only: --frozen <dir> --service --tasks-only")
        return service_main(args)
    if not (args.frozen and args.store and args.blobs and args.work):
        cli.error("the checks need --frozen, --store, --blobs and --work")
    path = args.store[len("sqlite:"):]
    store = SqliteItemStore(path, check_modes=False)
    report = run_all(Path(args.frozen), store, args.blobs, args.work)
    if args.parity_endpoint:
        with no_proxy():
            parity_check(args, store, report)
    if args.negative_controls:
        report.setdefault("negative_controls", []).extend(negative_controls(Path(args.frozen), path, args.blobs, args.work))
    write_report(args.out, report)
    summary = {check["check"]: check["pass"] for check in report["checks"]}
    controls = {c["control"]: c["failed_as_required"] for c in report.get("negative_controls", [])}
    print(json.dumps({"checks": summary, "negative_controls": controls}, indent=1))
    ok = all(summary.values()) and all(controls.values())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

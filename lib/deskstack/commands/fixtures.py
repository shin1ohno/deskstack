"""`deskstack fixtures validate|show`: check and read the Sample Co. fixtures (stream C).

validate [--root DIR] [--catalogue FILE]
    Checks every store under the fixture root: the manifest, each file against
    its schema, the record count against the manifest, the eval cases and
    traps each record names, that every person is in the people registry
    (gate GT09: fictional people only) and that no file carries personal or
    company information (the GT07 patterns). Prints a JSON report on stdout
    and `<n> stores, <n> records, <n> errors` on stderr. Exit 0 when there is
    no error, 1 otherwise.

show <store> [--now T] [--root DIR]
    Prints the records the fake connector returns for <store> at time T
    (default DESKSTACK_NOW or the fixture clock), as a JSON array.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

from deskstack import clock, contracts
from deskstack.connectors import fake
from deskstack.connectors.base import Query

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOGUE = REPO_ROOT / "evals" / "catalogue.json"
STORE_COUNT = 15

# store number -> {file: (schema, shape, counted)}. schema "ledger-item" etc.
# names contracts/schemas/<name>.schema.json; "internal#<def>" one of its
# $defs; "board-dump" the Agent Board export shape (contracts/board.md). shape
# is object (one JSON value), array (JSON array of items) or jsonl. Source
# records use "fixture-record", not "record": it refuses an address or link
# outside sample.example and an issue key other than SMP-<n>.
FILE_SPECS: dict[int, dict[str, tuple[str, str, bool]]] = {
    1: {"clock.json": ("internal#clock", "object", False),
        "environments.json": ("internal#environment", "array", True)},
    2: {"people.json": ("internal#person", "array", True),
        "meetings.json": ("internal#meeting", "array", True),
        "aliases.json": ("internal#alias", "array", True)},
    3: {"records.jsonl": ("fixture-record", "jsonl", True)},
    4: {"records.jsonl": ("fixture-record", "jsonl", True)},
    5: {"records.jsonl": ("fixture-record", "jsonl", True)},
    6: {"records.jsonl": ("fixture-record", "jsonl", True)},
    7: {"records.jsonl": ("fixture-record", "jsonl", True)},
    8: {"ledger.jsonl": ("ledger-item", "jsonl", True)},
    9: {"decisions.jsonl": ("decision", "jsonl", True), "journal.jsonl": ("journal", "jsonl", True)},
    10: {"board-dump.json": ("board-dump", "object", True), "board-dump-after.json": ("board-dump", "object", True)},
    11: {"notices.jsonl": ("notice", "jsonl", True), "queue.jsonl": ("notice", "jsonl", True),
         "tracking.jsonl": ("ledger-item", "jsonl", True)},
    12: {"corrections.jsonl": ("internal#team_correction", "jsonl", True)},
    13: {"requests.jsonl": ("internal#request", "jsonl", True)},
    14: {"scripts.jsonl": ("internal#worker_script", "jsonl", True)},
    15: {"tool-classes.json": ("internal#tool_classes", "object", True),
         "practice-repo.json": ("internal#practice_repo", "object", True)},
}
SOURCE_STORES = {3: "calendar", 4: "mail", 5: "chat", 6: "linear", 7: "docs"}

# Fields of an Agent Board export row that deskstack consumes (contracts/board.md).
BOARD_ROW_FIELDS = ("id", "topic", "owner", "controller_tag", "state", "section", "phase", "need", "now",
                    "waiting_on", "progress", "updated_at", "started_at", "recent", "prs", "last_report",
                    "timeline")
BOARD_SECTIONS = {"needs_you", "working", "idle"}
BOARD_PHASES = {"needs", "waiting", "stalled", "working", "queued", "retry", "error", "done", "cancelled"}


def load_catalogue(path: Path = CATALOGUE) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def _schema(name: str) -> tuple[dict, dict]:
    if name.startswith("internal#"):
        root = contracts.load_schema("internal")
        return root["$defs"][name.split("#", 1)[1]], root
    root = contracts.load_schema(name)
    return root, root


def _items(path: Path, shape: str) -> list:
    text = path.read_text(encoding="utf-8")
    if shape == "jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    value = json.loads(text)
    if shape == "array":
        if not isinstance(value, list):
            raise ValueError("expected a JSON array")
        return value
    return [value]


def _board_errors(dump: dict) -> list[str]:
    errors = [f"missing top-level {k!r}" for k in ("generated_at", "needs_you", "groups", "errors") if k not in dump]
    rows = list(dump.get("needs_you", []))
    for group in dump.get("groups", []):
        errors += [f"group missing {k!r}" for k in ("owner", "label", "tag", "counts", "rows") if k not in group]
        rows += group.get("rows", [])
    for row in rows:
        errors += [f"row {row.get('id')}: missing {k!r}" for k in BOARD_ROW_FIELDS if k not in row]
        if row.get("section") not in BOARD_SECTIONS:
            errors.append(f"row {row.get('id')}: section {row.get('section')!r}")
        if row.get("phase") not in BOARD_PHASES:
            errors.append(f"row {row.get('id')}: phase {row.get('phase')!r}")
    return errors


def _board_ids(dump: dict) -> set[str]:
    ids = {row["id"] for row in dump.get("needs_you", []) if "id" in row}
    for group in dump.get("groups", []):
        ids.update(row["id"] for row in group.get("rows", []) if "id" in row)
    return ids


def _person_refs(record: dict):
    people = record.get("people", {})
    if "from" in people:
        yield people["from"]
    for key in ("to", "cc"):
        yield from people.get(key, [])
    for attendee in people.get("attendees", []):
        yield attendee["person"]


def _privacy_module():
    spec = importlib.util.spec_from_file_location("check_privacy", REPO_ROOT / "tools" / "check_privacy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate(root: Path, catalogue: list[dict]) -> dict:
    """Validate every store under `root`. Returns the report dict (errors empty when valid)."""
    errors: list[str] = []
    per_store: dict[str, int] = {}
    manifest_cases: dict[int, set[str]] = {}
    store_items: dict[int, dict[str, list]] = {}
    total = 0
    manifest_schema = contracts.load_schema("fixture-manifest")
    dirs = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    seen_numbers: set[int] = set()

    for store_dir in dirs:
        where = store_dir.name
        manifest_path = store_dir / "manifest.json"
        if not manifest_path.is_file():
            errors.append(f"{where}: manifest.json missing")
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        problems = contracts.validate(manifest, manifest_schema)
        if problems:
            errors += [f"{where}/manifest.json: {p}" for p in problems]
            continue
        no = manifest["no"]
        seen_numbers.add(no)
        if where != f"{no:02d}-{manifest['name']}":
            errors.append(f"{where}: directory name does not match manifest no/name")
        specs = FILE_SPECS[no]
        present = {p.name for p in store_dir.iterdir() if p.is_file()} - {"manifest.json"}
        if set(manifest["files"]) != set(specs) or present != set(specs):
            errors.append(f"{where}: files {sorted(present)} / manifest {manifest['files']} != expected {sorted(specs)}")
        count = 0
        items_by_file: dict[str, list] = {}
        board_ids: set[str] = set()
        for name, (schema_name, shape, counted) in specs.items():
            path = store_dir / name
            if not path.is_file():
                continue
            try:
                items = _items(path, shape)
            except ValueError as exc:
                errors.append(f"{where}/{name}: {exc}")
                continue
            items_by_file[name] = items
            for index, item in enumerate(items, 1):
                if schema_name == "board-dump":
                    problems = _board_errors(item)
                else:
                    schema, schema_root = _schema(schema_name)
                    problems = contracts.validate(item, schema, schema_root)
                errors += [f"{where}/{name}#{index}: {p}" for p in problems]
            if schema_name == "board-dump":
                board_ids |= set().union(*(_board_ids(i) for i in items))
            elif counted:
                count += len(items)
        if no == 10:
            count = len(board_ids)
        if count != manifest["records"]:
            errors.append(f"{where}: {count} records, manifest says {manifest['records']}")
        per_store[where] = count
        total += count
        manifest_cases[no] = set(manifest["cases"])
        store_items[no] = items_by_file

        if no in SOURCE_STORES:
            errors += _check_source_records(where, SOURCE_STORES[no], items_by_file.get("records.jsonl", []), manifest)

    missing = sorted(set(range(1, STORE_COUNT + 1)) - seen_numbers)
    if missing:
        errors.append(f"stores missing: {missing}")
    errors += _check_people(store_items)
    errors += _check_cases(manifest_cases, catalogue)
    errors += _check_privacy(root)
    covered = sorted(c["id"] for c in catalogue if any(c["id"] in manifest_cases.get(n, ()) for n in c["fixtures"]))
    return {"root": root.name, "stores": len(per_store), "records": total, "errors": errors,
            "cases_covered": len(covered), "cases_total": len(catalogue), "per_store": per_store}


def _check_source_records(where: str, store: str, records: list[dict], manifest: dict) -> list[str]:
    errors = []
    trap_ids = {t["id"] for t in manifest["traps"]}
    used_traps: set[str] = set()
    used_cases: set[str] = set()
    ids: set[str] = set()
    for record in records:
        rid = record.get("id", "?")
        if record.get("store") != store or not rid.startswith(store + ":"):
            errors.append(f"{where}: {rid} is not a {store} record")
        if rid in ids:
            errors.append(f"{where}: duplicate id {rid}")
        ids.add(rid)
        meta = record.get("fixture", {})
        for case in meta.get("cases", []):
            used_cases.add(case)
            if case not in manifest["cases"]:
                errors.append(f"{where}: {rid} names case {case} not in the manifest")
        for trap in meta.get("traps", []):
            used_traps.add(trap)
            if trap not in trap_ids:
                errors.append(f"{where}: {rid} names unknown trap {trap}")
    for trap in sorted(trap_ids - used_traps):
        errors.append(f"{where}: trap {trap} is used by no record")
    for case in sorted(set(manifest["cases"]) - used_cases):
        errors.append(f"{where}: manifest case {case} is used by no record")
    return errors


def _check_people(store_items: dict[int, dict[str, list]]) -> list[str]:
    """GT09: every person in the fixtures is registered in 02-people-and-map/people.json."""
    registry = {p["person_id"]: p for p in store_items.get(2, {}).get("people.json", [])}
    errors = []
    if not registry:
        return ["people registry (02-people-and-map/people.json) is empty or missing"]
    for no in SOURCE_STORES:
        for record in store_items.get(no, {}).get("records.jsonl", []):
            for ref in _person_refs(record):
                pid = ref.get("person_id")
                if pid is None:
                    if not (record.get("kind") == "message" and record.get("data", {}).get("automated")):
                        errors.append(f"{record['id']}: person {ref.get('display')!r} has no person_id")
                    continue
                known = registry.get(pid)
                if known is None:
                    errors.append(f"{record['id']}: unregistered person {pid}")
                elif ref.get("display") != known["display"] or ref.get("address", known["address"]) != known["address"]:
                    errors.append(f"{record['id']}: {pid} display or address differs from the registry")
    referenced = []
    referenced += [(m["series_id"], m["decider"]) for m in store_items.get(2, {}).get("meetings.json", [])]
    referenced += [(a["phrase"], a["refers_to"]) for a in store_items.get(2, {}).get("aliases.json", [])
                   if a["refers_to"].startswith("p-")]
    for row in store_items.get(8, {}).get("ledger.jsonl", []):
        referenced += [(row["item_id"], row[k]) for k in ("counterpart", "decider") if k in row]
    referenced += [(row["decision"], row["decider"]) for row in store_items.get(9, {}).get("decisions.jsonl", [])]
    referenced += [(row["category"], row["member"]) for row in store_items.get(12, {}).get("corrections.jsonl", [])]
    errors += [f"{where}: unregistered person {pid}" for where, pid in referenced if pid not in registry]
    return errors


def _check_cases(manifest_cases: dict[int, set[str]], catalogue: list[dict]) -> list[str]:
    """Each store lists exactly the catalogue cases that name it; every case names a store."""
    errors = []
    for no in range(1, STORE_COUNT + 1):
        expected = {c["id"] for c in catalogue if no in c["fixtures"]}
        listed = manifest_cases.get(no)
        if listed is None:
            continue
        if listed - expected:
            errors.append(f"store {no:02d}: lists cases that do not use it: {sorted(listed - expected)}")
        if expected - listed:
            errors.append(f"store {no:02d}: does not list cases that use it: {sorted(expected - listed)}")
    errors += [f"case {c['id']}: names no fixture store" for c in catalogue if not c["fixtures"]]
    return errors


def _check_privacy(root: Path) -> list[str]:
    privacy = _privacy_module()
    files = privacy.all_files(root)
    return [f"privacy: {finding}" for finding in privacy.scan_files(root, files, privacy.denylist())]


def _cmd_validate(args) -> int:
    root = Path(args.root) if args.root else fake.fixture_root()
    report = validate(root, load_catalogue(Path(args.catalogue) if args.catalogue else CATALOGUE))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"{report['stores']} stores, {report['records']} records, {len(report['errors'])} errors; "
          f"cases covered {report['cases_covered']}/{report['cases_total']}", file=sys.stderr)
    return 0 if not report["errors"] else 1


def _cmd_show(args) -> int:
    if args.now:
        clock.parse(args.now)  # reject a timestamp without an offset before using it
        os.environ["DESKSTACK_NOW"] = args.now
    config = {"fixtures": args.root} if args.root else {}
    connector = fake.FakeConnector(args.store, config)
    print(json.dumps(connector.list(Query(limit=10_000)), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="deskstack fixtures", description="Sample Co. fixtures")
    sub = parser.add_subparsers(dest="command")
    p_validate = sub.add_parser("validate", help="check every fixture store")
    p_validate.add_argument("--root", help="fixture root (default DESKSTACK_FIXTURES or fixtures/sample-co)")
    p_validate.add_argument("--catalogue", help="evaluation catalogue (default evals/catalogue.json)")
    p_show = sub.add_parser("show", help="records the fake connector returns for a store")
    p_show.add_argument("store", choices=sorted(fake.STORE_DIRS))
    p_show.add_argument("--now", help="RFC 3339 time with offset (sets DESKSTACK_NOW)")
    p_show.add_argument("--root", help="fixture root")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    if args.command == "validate":
        return _cmd_validate(args)
    if args.command == "show":
        try:
            return _cmd_show(args)
        except ValueError as exc:
            print(f"deskstack fixtures show: {exc}", file=sys.stderr)
            return 2
    parser.print_usage(sys.stderr)
    return 2

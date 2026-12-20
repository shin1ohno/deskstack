"""Eval coverage check (contracts/evals.md, "Coverage check"; gate GT13, stream C).

Fails unless: the case files are exactly the catalogue's 50 ids, each valid;
every case's scope, owner and stores equal the catalogue; every store a case
names exists and its manifest lists the case; every `scope: first` case names
a driver in the module that ownership.json gives to the case's owner stream;
and the fixture record total is between 180 and 210.
"""

from __future__ import annotations

import json
from pathlib import Path

from deskstack.commands import fixtures as fixtures_cmd
from deskstack.connectors.fake import DEFAULT_ROOT
from deskstack.contracts import REPO_ROOT
from deskstack.evals.runner import CASES_DIR, load_cases

RECORD_RANGE = (180, 210)
CATALOGUE_SIZE = 50
OWNERSHIP = REPO_ROOT / "contracts" / "ownership.json"


def driver_path(reference: str) -> str:
    module = reference.partition(":")[0]
    return "lib/" + module.replace(".", "/") + ".py"


def owner_of(path: str, owners: dict) -> set[str]:
    return {stream for stream, entries in owners.items()
            for entry in entries if path == entry or (entry.endswith("/") and path.startswith(entry))}


def check(cases_dir: Path = CASES_DIR, fixture_root: Path | None = None,
          catalogue_path: Path | None = None, ownership_path: Path = OWNERSHIP) -> dict:
    fixture_root = Path(fixture_root or DEFAULT_ROOT)
    catalogue = fixtures_cmd.load_catalogue(catalogue_path) if catalogue_path else fixtures_cmd.load_catalogue()
    owners = json.loads(Path(ownership_path).read_text(encoding="utf-8"))["owners"]
    errors: list[str] = []

    cases, load_errors = load_cases(cases_dir)
    errors.extend(load_errors)
    by_id = {c["id"]: c for c in cases}
    expected = {c["id"]: c for c in catalogue}
    if len(expected) != CATALOGUE_SIZE:
        errors.append(f"catalogue has {len(expected)} cases, not {CATALOGUE_SIZE}")
    file_ids = {p.stem for p in Path(cases_dir).glob("*.json")}
    errors.extend(f"{i}: catalogue case has no case file" for i in sorted(set(expected) - file_ids))
    errors.extend(f"{i}: case file is not in the catalogue" for i in sorted(file_ids - set(expected)))

    manifests = {}
    for store in sorted(fixture_root.glob("[0-9][0-9]-*")):
        manifests[int(store.name[:2])] = json.loads((store / "manifest.json").read_text(encoding="utf-8"))
    total = sum(m.get("records", 0) for m in manifests.values())

    for case_id, case in sorted(by_id.items()):
        entry = expected.get(case_id)
        if entry is None:
            continue
        for key in ("scope", "owner", "group"):
            if case[key] != entry[key]:
                errors.append(f"{case_id}: {key} {case[key]!r} differs from the catalogue {entry[key]!r}")
        if sorted(case["fixtures"]) != sorted(entry["fixtures"]):
            errors.append(f"{case_id}: stores {case['fixtures']} differ from the catalogue {entry['fixtures']}")
        for number in case["fixtures"]:
            manifest = manifests.get(number)
            if manifest is None:
                errors.append(f"{case_id}: store {number:02d} does not exist")
            elif case_id not in manifest.get("cases", []):
                errors.append(f"{case_id}: store {number:02d} manifest does not list the case")
        if case["scope"] == "first":
            driver = case.get("driver")
            if not driver:
                errors.append(f"{case_id}: first-scope case names no driver")
            elif case["owner"] not in owner_of(driver_path(driver), owners):
                errors.append(f"{case_id}: driver {driver} is not in a module owned by stream {case['owner']}")
        elif not case.get("later_reason"):
            errors.append(f"{case_id}: later case has no later_reason")

    low, high = RECORD_RANGE
    if not low <= total <= high:
        errors.append(f"fixture record total {total} is outside {low}..{high}")
    return {"cases": len(file_ids), "catalogue": len(expected), "records": total, "errors": errors}

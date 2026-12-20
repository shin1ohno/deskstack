"""Monthly real-account run: the plan only (docs/real-run.md; stream C).

`plan(date)` lists the 12 `real_run` cases, the source records to insert with
their dates moved so that the fixture day 2027-01-12 becomes `date`, a
`test_marker` on every record, and a cleanup that removes only marked records.
The plan carries no answer key (the `fixture` object is dropped; its
`visible_from` becomes `insert_at`).

Executing the plan is refused: the test accounts do not exist yet, and the
eval runner itself never uses a live connector (gate GT11).
"""

from __future__ import annotations

import copy
import json
from datetime import date as date_type, timedelta
from pathlib import Path

from deskstack import clock, contracts
from deskstack.connectors.fake import DEFAULT_ROOT, STORE_DIRS
from deskstack.evals.runner import CASES_DIR, load_cases

MARKER = "deskstack-test"
FIXTURE_DAY = date_type(2027, 1, 12)
REAL_RUN_SIZE = 12
EXECUTE_REFUSAL = "テスト用アカウント未作成: realrun --execute は使えません（docs/real-run.md）"


def _shift(value, delta: timedelta):
    if isinstance(value, dict):
        return {k: _shift(v, delta) for k, v in value.items()}
    if isinstance(value, list):
        return [_shift(v, delta) for v in value]
    if isinstance(value, str) and contracts.is_date_time(value):
        return (clock.parse(value) + delta).isoformat()
    return value


def plan(run_date: str, cases_dir: Path = CASES_DIR, fixtures: Path = DEFAULT_ROOT) -> dict:
    day = date_type.fromisoformat(run_date)
    delta = timedelta(days=(day - FIXTURE_DAY).days)
    cases, errors = load_cases(cases_dir)
    if errors:
        raise ValueError("invalid case files:\n" + "\n".join(errors))
    chosen = [c for c in cases if c.get("real_run")]
    case_rows = [{"id": c["id"], "status": "ready" if c["scope"] == "first" else "pending",
                  "reason": "" if c["scope"] == "first" else c.get("later_reason", "later scope"),
                  "clock": _shift(c["clock"], delta)} for c in chosen]
    stores = sorted({n for c in chosen for n in c["fixtures"]})
    inserts = []
    for store, directory in STORE_DIRS.items():
        number = int(directory[:2])
        if number not in stores:
            continue
        path = Path(fixtures) / directory / "records.jsonl"
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            record = json.loads(raw)
            hidden = record.pop("fixture", {})
            row = _shift(copy.deepcopy(record), delta)
            row["test_marker"] = MARKER
            row["insert_at"] = _shift(hidden.get("visible_from") or record.get("updated_at"), delta)
            inserts.append(row)
    return {
        "date": day.isoformat(),
        "shift_days": delta.days,
        "marker": MARKER,
        "cases": case_rows,
        "ready": sum(1 for r in case_rows if r["status"] == "ready"),
        "pending": sum(1 for r in case_rows if r["status"] == "pending"),
        "inserts": inserts,
        "insert_counts": {s: sum(1 for r in inserts if r["id"].startswith(s + ":")) for s in STORE_DIRS},
        "cleanup": {"select": {"test_marker": MARKER}, "stores": [s for s, d in STORE_DIRS.items() if int(d[:2]) in stores],
                    "rule": "remove only records that carry the marker; never touch an unmarked record"},
    }

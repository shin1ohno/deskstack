"""Eval driver for stream C: fixture coverage of one case (contracts/evals.md).

`fixture_data` checks, for the case in the RunContext, that every store the
case names exists, lists the case in its manifest, and holds at least one
record or file entry. It is the driver of the `scope: later` cases, whose
product drivers are not in the first scope.
"""

from __future__ import annotations

import json


def fixture_data(ctx) -> dict:
    case_id = ctx.case["id"]
    missing = []
    for number in ctx.case["fixtures"]:
        stores = sorted(ctx.fixtures.glob(f"{number:02d}-*"))
        if not stores:
            missing.append(f"{number:02d}: store missing")
            continue
        manifest = json.loads((stores[0] / "manifest.json").read_text(encoding="utf-8"))
        if case_id not in manifest.get("cases", []):
            missing.append(f"{number:02d}: manifest does not list {case_id}")
        if not manifest.get("records"):
            missing.append(f"{number:02d}: store is empty")
    output = "; ".join(missing) if missing else f"{case_id}: {len(ctx.case['fixtures'])} stores ready"
    return {"assertions": {"fixture_data_present": not missing}, "output": output}

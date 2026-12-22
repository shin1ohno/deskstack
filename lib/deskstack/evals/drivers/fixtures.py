"""Eval drivers for stream C (contracts/evals.md): fixture coverage, and the structuring cases.

`fixture_data` checks, for the case in the RunContext, that every store the
case names exists, lists the case in its manifest, and holds at least one
record or file entry. It is the driver of the `scope: later` cases, whose
product drivers are not in the first scope.

`u2_1` and `u2_2` run the deterministic half of the structuring cases: the
route, the worker's brief and the journal line. The secretary's choice of work
type and tags is the model's job, so the driver takes it from the matching
example in evals/worktypes/structure.json; the agent tier checks the real one.
"""

from __future__ import annotations

import json

from deskstack import journal, routing, worker_brief
from deskstack.contracts import REPO_ROOT

WORKTYPES = REPO_ROOT / "evals" / "worktypes"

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


def _structure_case(ctx) -> dict:
    text = ctx.case["input"]["text"]
    examples = json.loads((WORKTYPES / "structure.json").read_text(encoding="utf-8"))["examples"]
    chosen = next(e for e in examples if e["request"] == text)
    facts = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1,
             "independent_check": False, "answerable_from_context": False}
    decision = routing.route(facts, chosen["work_type"], approved=ctx.env["approved_models"],
                             harness_model=ctx.env["harness_model"], tags=tuple(chosen["tags"]))
    brief = worker_brief.build({"goal": text, "success": chosen["rules"][:1], "acceptance": chosen["rules"],
                                "work_type": decision["work_type"], "tags": chosen["tags"]})
    line = journal.end(journal.begin("user", subject=text), lane=decision["lane"],
                       work_type=decision["work_type"], model=decision["model"]["chosen"],
                       skills_given=decision["skills"],
                       skills_used=[{"skill": s, "used": True} for s in decision["skills"]])
    lines = brief.splitlines()
    ready = "Skills: structure" in lines and "まだ中身のないスキル" not in brief
    return {"assertions": {
        "light_with_structure_only": decision["lane"] == "light" and decision["skills"] == ["structure"],
        "brief_ready": ready and all(f"- [ ] {rule}" in lines for rule in chosen["rules"]),
        "skill_usage_recorded": [u["skill"] for u in line.get("skills_used", [])] == line["skills_given"],
    }, "output": brief}


def u2_1(ctx) -> dict:
    return _structure_case(ctx)


def u2_2(ctx) -> dict:
    return _structure_case(ctx)

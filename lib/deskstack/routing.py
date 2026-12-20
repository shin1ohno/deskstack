"""Routing: the model supplies facts, the table decides (principles 3, 4, 5, 6).

Lanes:

- `direct`: the secretary answers from what it has, with links and the time
  it read them.
- `light`: a subagent in the same session, given the skills of
  `skills_index.select` and the model of `models.choose`.
- `heavy`: a Chief of Staff controller in another session. The secretary
  returns a receipt first (`acknowledge_first`).

Gates:

- GT19: any heavy condition, or `unsure`, sends the request to the heavy lane.
- GT18: a light request whose acceptance check failed twice goes to the heavy
  lane; the light lane retries once at most.
"""

from __future__ import annotations

import json
from functools import lru_cache

from deskstack import contracts, models, skills_index
from deskstack.contracts import REPO_ROOT

WORK_TYPES = ("direct", "dig", "write", "expand", "structure", "review", "develop")


@lru_cache(maxsize=None)
def table() -> dict:
    return json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))


def _fact_flags(facts: dict) -> dict[str, bool]:
    return {
        "writes_repo": bool(facts.get("writes_repo")),
        "outbound_or_irreversible": bool(facts.get("outbound_or_irreversible")),
        "deliverables_gt_1": facts.get("deliverables", 0) > 1,
        "independent_check": bool(facts.get("independent_check")),
        "unsure": bool(facts.get("unsure")),
    }


def lane_for(facts: dict, work_type: str, light_failures: int = 0) -> tuple[str, list[str]]:
    """(lane, reasons) from the facts, the work type and failed light attempts."""
    rules = table()
    flags = _fact_flags(facts)
    reasons = [name for name in rules["heavy_if_any"] if flags.get(name)]
    if table()["work_type_lane"].get(work_type) == "heavy" and not reasons:
        reasons = ["writes_repo"]
    if reasons:
        return "heavy", reasons
    if facts.get(rules["direct_if"]):
        return "direct", [rules["direct_if"]]
    if light_failures >= rules["light_failures_before_heavy"]:
        return "heavy", ["retry_exhausted"]
    return "light", ["light_default"]


def guess_work_type(text: str) -> str:
    """First guess of the work type from the request text (config/routing.json hints)."""
    hints = table()["work_type_hints"]
    for work_type, words in hints["order"]:
        if any(word in text for word in words):
            return work_type
    return hints["default"]


def guess_tags(text: str) -> tuple[str, ...]:
    """Skill-index tags whose hint words appear in the text."""
    hints = {k: v for k, v in table()["tag_hints"].items() if k != "note"}
    return tuple(tag for tag, words in hints.items() if any(word in text for word in words))


def route(facts: dict, work_type: str, *, approved: list[str], harness_model: str,
          tags: tuple[str, ...] = (), light_failures: int = 0,
          producer_model: str | None = None) -> dict:
    """A routing decision valid against contracts/schemas/route.schema.json."""
    if work_type not in WORK_TYPES:
        raise ValueError(f"unknown work type {work_type!r}")
    lane, reasons = lane_for(facts, work_type, light_failures)
    effective_type = "direct" if lane == "direct" else work_type
    if lane == "heavy":
        model = {"chosen": "chief-of-staff", "first_choice": "chief-of-staff"}
        skills: list[str] = []
    else:
        model = models.choose(effective_type, approved, harness_model, producer_model)
        skills = skills_index.select(effective_type, tags) if lane == "light" else []
    decision = {
        "v": 1, "facts": facts, "work_type": effective_type, "lane": lane,
        "reasons": reasons, "model": model, "skills": skills,
        "acknowledge_first": lane == "heavy",
    }
    errors = contracts.validate(decision, contracts.load_schema("route"))
    if errors:
        raise contracts.SchemaError(errors)
    return decision

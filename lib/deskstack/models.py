"""Model choice per work type (principle 35, G3).

`choose` returns the highest-ranked model of `config/models.json` that the
company approved. Gate GT17: it never returns a model outside the approved
list; with none approved it returns the harness model and says so.
"""

from __future__ import annotations

import json
from functools import lru_cache

from deskstack.contracts import REPO_ROOT

DELEGATED = {"develop": "chief-of-staff"}


@lru_cache(maxsize=None)
def table() -> dict:
    return json.loads((REPO_ROOT / "config" / "models.json").read_text(encoding="utf-8"))


def vendor(model: str) -> str | None:
    known = table()["vendors"].get(model)
    if known:
        return known
    for prefix, name in (("claude", "anthropic"), ("gpt", "openai"), ("gemini", "google")):
        if model.startswith(prefix):
            return name
    return None


def ranking(work_type: str, producer_model: str | None = None) -> list[str]:
    """Candidates in order for a work type. `review` depends on who made the output."""
    entry = table()["work_types"][work_type]
    if isinstance(entry, list):
        return list(entry)
    if "other_vendor_than_producer_from" in entry:
        base = list(table()["work_types"][entry["other_vendor_than_producer_from"]])
        if not producer_model:
            return base
        producer = vendor(producer_model)
        others = [m for m in base if vendor(m) != producer]
        same = [m for m in table()["vendors"] if vendor(m) == producer and m != producer_model]
        return others + same
    return []


def choose(work_type: str, approved: list[str], harness_model: str,
           producer_model: str | None = None) -> dict:
    """{"chosen", "first_choice", "fallback_reason"?} for route.schema.json `model`."""
    if work_type == "direct":
        return {"chosen": harness_model, "first_choice": harness_model}
    if work_type in DELEGATED:
        return {"chosen": DELEGATED[work_type], "first_choice": DELEGATED[work_type]}
    candidates = ranking(work_type, producer_model)
    first = candidates[0] if candidates else harness_model
    allowed = set(approved)
    for model in candidates:
        if model in allowed:
            result = {"chosen": model, "first_choice": first}
            if model != first:
                result["fallback_reason"] = "not_approved"
            return result
    return {"chosen": harness_model, "first_choice": first, "fallback_reason": "harness_default"}

"""Which skills a worker gets (principle 2): `config/skill-index.json`."""

from __future__ import annotations

import json
from functools import lru_cache

from deskstack.contracts import REPO_ROOT


@lru_cache(maxsize=None)
def index() -> list[dict]:
    data = json.loads((REPO_ROOT / "config" / "skill-index.json").read_text(encoding="utf-8"))
    return data["skills"]


def select(work_type: str, tags: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Names of the skills whose `use_for` names the work type or one of the tags."""
    wanted = {f"type:{work_type}"} | {f"tag:{t}" for t in tags}
    return [s["name"] for s in index() if wanted & set(s["use_for"])]


def entry(name: str) -> dict | None:
    return next((s for s in index() if s["name"] == name), None)


def tokens(names: list[str]) -> int:
    """Expected tokens loaded when these skills are given (journal `tokens_loaded`)."""
    return sum(entry(n)["tokens"] for n in names if entry(n))

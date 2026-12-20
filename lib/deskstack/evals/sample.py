"""Weekly human sample of judged results (contracts/evals.md, "Judges"; stream C).

`deskstack eval sample --n 5` picks up to n judged checks (status pass, fail or
needs_judge on a `judge` check) from a results directory, reproducibly with
DESKSTACK_SEED, for the owner to confirm. The owner's disagreements go to
`evals/results/human.jsonl` (git-ignored) with `record`.
"""

from __future__ import annotations

import json
import os
import random
from pathlib import Path

from deskstack import clock
from deskstack.evals.runner import CASES_DIR, RESULTS_DIR, load_cases

HUMAN_LOG = RESULTS_DIR / "human.jsonl"


def latest_results(root: Path = RESULTS_DIR) -> Path | None:
    runs = sorted(p for p in Path(root).glob("*") if p.is_dir() and p.name != "work")
    return runs[-1] if runs else None


def judged_checks(cases_dir: Path = CASES_DIR) -> dict[str, set[str]]:
    cases, _ = load_cases(cases_dir)
    return {c["id"]: {p["check"] for p in c["pass"] if p["judge"] == "judge"} for c in cases}


def sample(results: Path, n: int = 5, cases_dir: Path = CASES_DIR) -> list[dict]:
    judged = judged_checks(cases_dir)
    pool = []
    for path in sorted(Path(results).glob("*.json")):
        result = json.loads(path.read_text(encoding="utf-8"))
        for check in result.get("checks", []):
            if check["check"] in judged.get(result.get("case"), set()) and check["status"] != "skipped":
                pool.append({"case": result["case"], "tier": result["tier"], "check": check["check"],
                             "status": check["status"], "score": check.get("score"),
                             "detail": check.get("detail", ""), "result": path.name})
    rng = random.Random(int(os.environ.get("DESKSTACK_SEED", "0") or 0))
    return rng.sample(pool, min(n, len(pool)))


def record(case: str, check: str, agree: bool, note: str = "", log: Path = HUMAN_LOG) -> dict:
    line = {"at": clock.stamp(), "case": case, "check": check, "agree": agree, "note": note[:300]}
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as out:
        out.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line

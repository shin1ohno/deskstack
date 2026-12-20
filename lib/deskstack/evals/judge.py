"""Model-judged checks (contracts/evals.md, "Judges"; stream C).

`DESKSTACK_JUDGE_CMD` names a command (split with shlex, no shell) that reads
`{"rubric": ..., "output": ...}` JSON on stdin and prints
`{"score": 0..1, "reasons": "..."}`. It should run a model from a different
vendor than the one that produced the output. When the variable is unset the
check is `needs_judge`, never `pass` (gate GT12, tests/c/test_judge.py).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess

THRESHOLD = 0.7
TIMEOUT_SECONDS = 180


def grade(rubric: str, output: str, command: str | None = None, threshold: float = THRESHOLD) -> dict:
    """A check entry fragment: {"status", "detail", "score"?}."""
    command = command if command is not None else os.environ.get("DESKSTACK_JUDGE_CMD", "")
    if not command.strip():
        return {"status": "needs_judge", "detail": "DESKSTACK_JUDGE_CMD is unset"}
    payload = json.dumps({"rubric": rubric, "output": output}, ensure_ascii=False)
    try:
        done = subprocess.run(shlex.split(command), input=payload, capture_output=True, text=True,
                              timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "error", "detail": f"judge command failed: {type(exc).__name__}"}
    if done.returncode != 0:
        return {"status": "error", "detail": f"judge command exited {done.returncode}"}
    try:
        verdict = json.loads(done.stdout)
        score = float(verdict["score"])
    except (ValueError, KeyError, TypeError):
        return {"status": "error", "detail": "judge output is not {score, reasons} JSON"}
    if not 0 <= score <= 1:
        return {"status": "error", "detail": f"judge score {score} is outside 0..1"}
    return {"status": "pass" if score >= threshold else "fail", "score": score,
            "detail": str(verdict.get("reasons", ""))[:500]}

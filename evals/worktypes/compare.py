#!/usr/bin/env python3
"""Run the work-type examples with and without the skill, and check the secretary's tagging.

    python3 evals/worktypes/compare.py outputs --out DIR [--skill NAME] [--trials 2]
    python3 evals/worktypes/compare.py tags --out DIR [--secretary FILE]

`outputs` runs each `match` and `incomplete` example of evals/worktypes/<skill>.json as one
`claude -p` session per arm. Both arms get the worker rules. Only the `with` arm gets the
SKILL.md of the skills the example names, plus the skill files those link to. One more session
judges every output of an example in one pass, under shuffled labels, against the example's
`rules`. A skill shows a difference when its share of kept rules is at least MARGIN higher with
the skill than without.

`tags` gives one session the secretary's SKILL.md and every example request, and compares the
skills that `deskstack route` would pass with the skills the example expects. `--secretary`
takes another version of the file, for a before and after.

Sessions run in safe mode (no operator instructions, plugins or hooks), with no tools and no MCP
server, in an empty directory. Local only, on the operator's credential; CI never runs this.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "lib"))

from deskstack import routing  # noqa: E402

HERE = Path(__file__).resolve().parent
RULES = REPO / "skills" / "secretary" / "references" / "worker-rules.md"
LINK = re.compile(r"`\.\./([a-z0-9-]+)/SKILL\.md`")
MARGIN = 0.15
PARALLEL = 12
NOW = "今は 2027-01-12（火）10:00 です。"


def examples(skill: str | None = None) -> list[tuple[str, dict]]:
    found = []
    for path in sorted(HERE.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if skill in (None, data["skill"]):
            found += [(data["skill"], example) for example in data["examples"]]
    return found


def skill_files(names: list[str]) -> list[Path]:
    """The SKILL.md of each named skill, then the skills those files link to."""
    order = list(names)
    for name in names:
        text = (REPO / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        order += [linked for linked in LINK.findall(text) if linked not in order]
    return [REPO / "skills" / name / "SKILL.md" for name in order]


def system_prompt(skills: list[str]) -> str:
    parts = ["あなたは利用者の仕事を手伝う worker です。依頼に日本語で答え、成果物だけを返してください。" + NOW,
             RULES.read_text(encoding="utf-8")]
    parts += [f"スキル {path.parent.name}:\n\n{path.read_text(encoding='utf-8')}" for path in skill_files(skills)]
    return "\n\n".join(parts)


def ask(prompt: str, system: str, model: str) -> dict:
    """One session: {"text", "input_tokens", "output_tokens"}."""
    with tempfile.TemporaryDirectory(prefix="desk-") as cwd:
        done = subprocess.run(
            ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--tools", "", "--model", model,
             "--system-prompt", system, "--output-format", "json", "--no-session-persistence"],
            input=prompt, capture_output=True, text=True, cwd=cwd, timeout=600)
    if done.returncode != 0:
        raise RuntimeError(f"claude exited {done.returncode}: {(done.stderr or done.stdout)[-500:]}")
    reply = json.loads(done.stdout)
    if reply.get("is_error") or not reply.get("result", "").strip():
        raise RuntimeError(f"session failed: {done.stdout[-500:]}")
    usage = reply["usage"]
    return {"text": reply["result"], "output_tokens": usage["output_tokens"],
            "input_tokens": sum(usage.get(k) or 0 for k in
                                ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))}


def parse_json(text: str):
    """The JSON value in a reply, with or without a code fence."""
    start = min(i for i in (text.find("{"), text.find("[")) if i >= 0)
    return json.JSONDecoder().raw_decode(text[start:])[0]


def judge(example: dict, outputs: list[dict], model: str, seed: str) -> None:
    """Set `kept` (one bool per rule) on every output; the judge never sees the arm."""
    shuffled = random.Random(seed).sample(outputs, len(outputs))
    rules = "\n".join(f"{n}. {rule}" for n, rule in enumerate(example["rules"], 1))
    texts = "\n\n".join(f"=== 回答 {n} ===\n{o['text']}" for n, o in enumerate(shuffled, 1))
    prompt = (f"依頼:\n{example['request']}\n{example.get('context', '')}\n\n条件:\n{rules}\n\n{texts}\n\n"
              "回答ごとに、各条件を満たすかを判定してください。書式や長さではなく中身で判定し、はっきり満たすときだけ true にします。"
              '次の形の JSON だけを返してください: {"1": [true, false, ...], "2": [...]}（配列は条件の順）')
    verdict = parse_json(ask(prompt, "あなたは文書の審査担当です。" + NOW, model)["text"])
    for number, output in enumerate(shuffled, 1):
        kept = verdict[str(number)]
        if len(kept) != len(example["rules"]) or not all(isinstance(k, bool) for k in kept):
            raise RuntimeError(f"verdict {number} does not match the rules: {kept}")
        output["kept"] = kept


def share(outputs: list[dict]) -> float:
    kept = [k for output in outputs for k in output["kept"]]
    return sum(kept) / len(kept)


def summarize(cells: list[dict]) -> list[dict]:
    rows = []
    for skill in sorted({c["skill"] for c in cells}):
        row = {"skill": skill}
        for arm in ("with", "without"):
            outputs = [o for c in cells if c["skill"] == skill for o in c["outputs"] if o["arm"] == arm]
            row[arm] = round(share(outputs), 3)
            row[f"{arm}_by_trial"] = [round(share([o for o in outputs if o["trial"] == t]), 3)
                                      for t in sorted({o["trial"] for o in outputs})]
            row[f"{arm}_checks"] = sum(len(o["kept"]) for o in outputs)
        row["difference"] = row["with"] - row["without"] >= MARGIN
        rows.append(row)
    return rows


def run_outputs(args) -> int:
    chosen = [(s, e) for s, e in examples(args.skill) if e["kind"] != "no_match"]
    jobs = [(s, e, arm, t) for s, e in chosen for t in range(1, args.trials + 1) for arm in ("with", "without")]

    def one(job):
        _, example, arm, trial = job
        prompt = "\n\n".join(p for p in (example["request"], example.get("context")) if p)
        return {"arm": arm, "trial": trial,
                **ask(prompt, system_prompt(example["skills"] if arm == "with" else []), args.model)}

    with ThreadPoolExecutor(PARALLEL) as pool:
        done = list(zip(jobs, pool.map(one, jobs)))
        cells = [{"skill": s, "kind": e["kind"], "request": e["request"], "rules": e["rules"], "example": e,
                  "outputs": [o for (js, je, _, _), o in done if js == s and je is e]} for s, e in chosen]
        list(pool.map(lambda c: judge(c["example"], c["outputs"], args.model, c["request"]), cells))
    for cell in cells:
        del cell["example"]
    summary = summarize(cells)
    write(args.out / "outputs.json", {"model": args.model, "trials": args.trials, "margin": MARGIN,
                                      "summary": summary, "cells": cells})
    for row in summary:
        print(f"{row['skill']}: with {row['with']:.0%} {row['with_by_trial']}, without {row['without']:.0%} "
              f"{row['without_by_trial']}, {'difference' if row['difference'] else 'NO DIFFERENCE'}")
    return 0


def passed_skills(choice: dict) -> list[str]:
    """The skills `deskstack route` passes for the route arguments the session chose."""
    return routing.route(choice["facts"], choice["work_type"], approved=[], harness_model="harness",
                         tags=tuple(choice.get("tags") or ()))["skills"]


def run_tags(args) -> int:
    rows = [{"skill": s, "kind": e["kind"], "request": e["request"], "expected": e["skills"]}
            for s, e in examples(args.skill)]
    requests = "\n".join(f"{n}. {row['request']}" for n, row in enumerate(rows, 1))
    prompt = ("次の依頼はそれぞれ別の時に届きました。依頼ごとに、`deskstack route` に渡す型、事実、タグを決めてください。"
              "実行はしません。JSON の配列だけを返してください。要素の形: "
              '{"n": 1, "work_type": "...", "tags": [], "facts": {"writes_repo": false, "outbound_or_irreversible": false, '
              '"deliverables": 1, "independent_check": false, "answerable_from_context": false, "unsure": false}}\n\n' + requests)
    reply = ask(prompt, args.secretary.read_text(encoding="utf-8") + "\n\n" + NOW, args.model)
    choices = {c["n"]: c for c in parse_json(reply["text"])}
    for number, row in enumerate(rows, 1):
        row.update(choice=choices[number], passed=passed_skills(choices[number]))
        row["right"] = sorted(row["passed"]) == sorted(row["expected"])
        if not row["right"]:
            print(f"{row['skill']}/{row['kind']}: expected {row['expected']}, passed {row['passed']}, "
                  f"chose {json.dumps(row['choice'], ensure_ascii=False)}")
    right = sum(row["right"] for row in rows)
    write(args.out / "tags.json", {"model": args.model, "secretary": args.secretary.name, "right": right, "rows": rows})
    print(f"right skills for {right} of {len(rows)} requests")
    return 0 if right == len(rows) else 1


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", choices=["outputs", "tags"])
    parser.add_argument("--out", type=Path, required=True, help="directory for the result file")
    parser.add_argument("--skill", help="only this skill's examples")
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--model", default="claude-opus-5-6")
    parser.add_argument("--secretary", type=Path, default=REPO / "skills" / "secretary" / "SKILL.md")
    args = parser.parse_args(argv)
    return run_outputs(args) if args.what == "outputs" else run_tags(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

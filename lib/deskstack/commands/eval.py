"""deskstack eval run|coverage|sample|record|smoke (contracts/evals.md; stream C).

Exit codes: 0 ok, 1 a check failed, 2 usage, 3 refused (real-run or a live
connector, gate GT11).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from deskstack.connectors.fake import DEFAULT_ROOT
from deskstack.evals import coverage, runner, sample

REFUSAL = "deskstack eval: evals use the fake connector only; --real-run and --connector live are later scope (docs/real-run.md)"


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="deskstack eval")
    sub = top.add_subparsers(dest="action", required=True)

    run = sub.add_parser("run", help="run eval cases")
    run.add_argument("--tier", choices=["unit", "agent"], default="unit")
    run.add_argument("--case", action="append", default=[], help="case id or glob; repeatable")
    run.add_argument("--env", choices=["all", "no-gpt", "claude-only", "opus-only"], default=None,
                     help="environment for cases that do not name one")
    run.add_argument("--json", type=Path, help="also write all results as one JSON array here")
    run.add_argument("--results-dir", type=Path, help="default evals/results/<timestamp>/")
    run.add_argument("--cases-dir", type=Path, default=runner.CASES_DIR)
    run.add_argument("--fixtures", type=Path, default=DEFAULT_ROOT)
    run.add_argument("--allow-pending", action="store_true",
                     help="local use only: do not fail on pending first-scope cases (CI never sets this)")
    run.add_argument("--real-run", action="store_true", help="refused in v1 (exit 3)")
    run.add_argument("--connector", default="fake", help="only 'fake' is accepted")

    cov = sub.add_parser("coverage", help="check the 50 cases against the catalogue and fixtures")
    cov.add_argument("--cases-dir", type=Path, default=runner.CASES_DIR)
    cov.add_argument("--fixtures", type=Path, default=DEFAULT_ROOT)

    smp = sub.add_parser("sample", help="pick judged results for the owner to confirm")
    smp.add_argument("--n", type=int, default=5)
    smp.add_argument("--results", type=Path, help="results directory (default: the latest)")

    rec = sub.add_parser("record", help="record the owner's verdict on a sampled check")
    rec.add_argument("case")
    rec.add_argument("check")
    rec.add_argument("verdict", choices=["agree", "disagree"])
    rec.add_argument("--note", default="")

    smoke = sub.add_parser("smoke", help="one claude -p session that must call fake-desk calendar_list")
    smoke.add_argument("--results-dir", type=Path)
    return top


def main(argv: list[str]) -> int:
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if args.action == "run":
        return do_run(args)
    if args.action == "coverage":
        report = coverage.check(args.cases_dir, args.fixtures)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(f"coverage: {report['cases']} case files, catalogue {report['catalogue']}, "
              f"{report['records']} records, {len(report['errors'])} errors", file=sys.stderr)
        return 0 if not report["errors"] else 1
    if args.action == "sample":
        results = args.results or sample.latest_results()
        if results is None:
            print("deskstack eval sample: no results yet", file=sys.stderr)
            return 1
        print(json.dumps(sample.sample(results, args.n), ensure_ascii=False, indent=2))
        return 0
    if args.action == "record":
        print(json.dumps(sample.record(args.case, args.check, args.verdict == "agree", args.note), ensure_ascii=False))
        return 0
    return do_smoke(args)


def do_run(args) -> int:
    if args.real_run or args.connector != "fake":
        print(REFUSAL, file=sys.stderr)
        return 3
    try:
        results, results_dir = runner.run(args.tier, args.case or None, args.env, args.cases_dir,
                                          args.fixtures, args.results_dir)
    except ValueError as exc:
        print(f"deskstack eval: {exc}", file=sys.stderr)
        return 2
    if args.json:
        args.json.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    first = [r for r in results if r["status"] != "later"]
    counts = runner.summarize(first)
    later = len(results) - len(first)
    summary = {"tier": args.tier, "results_dir": str(results_dir), "cases": len(results),
               "first": counts, "later": later}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    order = ["pass", "fail", "error", "pending", "needs_judge"]
    print(f"{args.tier}: first {len(first)}: " + ", ".join(f"{k} {counts.get(k, 0)}" for k in order)
          + f"; later {later}", file=sys.stderr)
    for result in first:
        if result["status"] != "pass":
            detail = next((c.get("detail", "") for c in result["checks"] if c["status"] != "pass"), "")
            print(f"  {result['case']}: {result['status']} {detail[:160]}", file=sys.stderr)
    return runner.exit_code(results, args.allow_pending)


def do_smoke(args) -> int:
    from deskstack.evals import agent

    work = args.results_dir or Path(tempfile.mkdtemp(prefix="deskstack-smoke-"))
    try:
        outcome = agent.smoke(work, DEFAULT_ROOT)
    except runner.PendingError as exc:
        print(f"deskstack eval smoke: pending: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return 0 if outcome["status"] == "pass" else 1

#!/usr/bin/env python3
"""Read-only scan for chief-of-staff ledger tasks that disagree with the world.

Classes reported (a task never closes itself; a controller session asks the owner):
  merged-pr     non-terminal task whose recorded pull requests are all MERGED
  stale         needs-user task with no ledger update for --stale-hours
  linear-lag    `linear-audit` task mismatch (needs --owner), plus parents whose children are all closed
With an hc --owner (hc:<namespace>#<terminal>), it also reads the read-only
`tasks.py retirable`, which starts from hc and reads any ledger root a worker names:
  retirement-due  a worker the owner should retire now (retire-now, retire-finished, retire-outside)
  orphan-worker   a worker whose owner terminal is finished or absent, in any root (adopt it first)
  outside-open    an outside-the-ledger worker of the owner, settled for --outside-hours, with no outcome
An hc error leaves these out and records `retirement_error` in the report.
Writes <state>/reconcile-report.json atomically and prints one summary line.
Runs `tasks.py list` / `linear-audit` / `retirable` (offline) and `gh pr view`; changes nothing else.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_store  # noqa: E402
from tasks import RETIRE_CLASSES, TERMINAL, hc_owner, root_dir  # noqa: E402

TASKS = Path(__file__).with_name("tasks.py")


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def gh_pr_state(url):
    """MERGED / OPEN / CLOSED, or None when gh cannot answer."""
    proc = subprocess.run(["gh", "pr", "view", url, "--json", "state", "--jq", ".state"],
                          capture_output=True, text=True, timeout=30)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def scan(tasks, pr_state, now, stale_hours):
    findings = []
    for task in tasks:
        if task["state"] in TERMINAL:
            continue
        urls = [p["url"] for p in task.get("pr") or []]
        states = [pr_state(u) for u in urls]
        base = {"task": task["id"], "state": task["state"], "topic": task["topic"][:120]}
        if urls and all(s == "MERGED" for s in states):
            findings.append({**base, "class": "merged-pr", "prs": urls})
        age = (now - parse_time(task["updated_at"])).total_seconds() / 3600
        if task["state"] == "needs-user" and age >= stale_hours:
            findings.append({**base, "class": "stale", "age_hours": round(age)})
    return findings


def retirement_findings(report, now, outside_hours):
    """Findings from one `tasks.py retirable` report: what is due, orphaned or left open."""
    findings = []
    now_ms = now.timestamp() * 1000
    for row in report["terminals"]:
        base = {"address": row["address"], "terminal_class": row["class"], "task": row["task_id"],
                "state": row["task_state"], "command": row["next"]}
        if row["class"] in RETIRE_CLASSES:
            findings.append({"class": "retirement-due", **base})
        elif row["class"] == "orphan":
            findings.append({"class": "orphan-worker", **base, "root": row["root"], "owner": row["owner"],
                             "owner_state": row["owner_state"]})
        elif row["class"] == "outside-open" and isinstance(row.get("since_ms"), int):
            age = (now_ms - row["since_ms"]) / 3600000
            if age >= outside_hours:
                findings.append({"class": "outside-open", **base, "age_hours": round(age)})
    return findings


def read_tasks(store):
    """Every task.json under the state directory, any owner; unreadable ones are skipped. From the read
    function when the client config selects remote reads for this root (design 13, M7), else the files."""
    return ledger_store.read_tasks(store, command="reconcile-scan", skip_unreadable=True)


def run_json(*args):
    proc = subprocess.run([sys.executable, str(TASKS), *args], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--owner", help="verified controller owner; adds the owner-scoped linear-audit")
    parser.add_argument("--stale-hours", type=float, default=72)
    parser.add_argument("--outside-hours", type=float, default=6,
                        help="report an outside-the-ledger worker left without an outcome this long")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    store = ledger_store.open(root_dir())
    tasks = read_tasks(store)
    findings = scan(tasks, gh_pr_state, now, args.stale_hours)
    parents, retirement_error = [], None
    if args.owner:
        audit = run_json("linear-audit", "--owner", args.owner)
        findings += [{"class": "linear-lag", **item} for item in audit["tasks"]]
        parents = [p["parent"] for p in audit["parents"]]
        namespace = hc_owner(args.owner)
        if namespace:
            try:
                retirable = run_json("retirable", "--owner", args.owner, "--hc-session", namespace[0])
                findings += retirement_findings(retirable, now, args.outside_hours)
            except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as error:
                detail = getattr(error, "stderr", None) or str(error)
                retirement_error = "%s: %s" % (type(error).__name__, detail.strip()[:300])
    report = {"generated_at": now.isoformat(timespec="seconds"),
              "owner": args.owner, "tasks_scanned": len(tasks), "findings": findings,
              "parents_to_review": parents}
    if retirement_error:
        report["retirement_error"] = retirement_error
    path = store.replace_root_text("reconcile-report.json", json.dumps(report, ensure_ascii=False, indent=1))
    counts = {}
    for f in findings:
        counts[f["class"]] = counts.get(f["class"], 0) + 1
    print(f"reconcile: {len(findings)} findings {counts or ''} ; {len(parents)} parents with closed children -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

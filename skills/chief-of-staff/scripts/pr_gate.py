#!/usr/bin/env python3
"""Chief of Staff PR window gate: a pull request is open 10 minutes, at most 25 while checks run.

The pull request is the last step of a task. Review and the full tests run on the
pushed branch head first; the controller then opens the pull request through
this script, which merges it at green or closes it, keeping the branch.

`pr_gate.py open <task> --owner O --repo-dir D --branch B --sha S --title T
--body-file F [--merge-mode controller|owner] [--authorization A]
[--also-require CHECK]` refuses unless the base is the repository default
branch, the branch is pushed and its remote head equals --sha, the branch
merges cleanly with origin/<base>, no open Chief of Staff pull request (a ledger
`pr` entry with neither a merge nor a close) shares a file with it, no pull
request is already open for the branch, at least one check is required (by the
base branch's ruleset or --also-require), and controller mode names an existing
authorization file. It then runs `gh pr create` (never a draft), records the
pull request with its deadline (createdAt + 10 minutes) through `tasks.py pr`,
and starts a detached guard whose pid and log sit in the task directory. Its
output names close_by (createdAt + 9:30) and cap_close_by (createdAt + 24:30).

`pr_gate.py guard <task> --url U` polls every 15 s. It merges with
`gh pr merge --squash --subject "<title> (#<n>)" --match-head-commit <head>
--delete-branch` once every required check (the base branch's ruleset plus
--also-require) is COMPLETED with conclusion SUCCESS, the head is unchanged and
mergeStateStatus is CLEAN, UNSTABLE or HAS_HOOKS, and it records `tasks.py
merged` only after the pull request reads MERGED. It closes the pull request
with `gh pr close` (never --delete-branch) and records `tasks.py pr-closed` at
once on a failed required check, a head change, a conflict (DIRTY) or a draft,
and otherwise at the end of the window (owner decision 2026-12-12). The window
ends at createdAt + 9:30, unless no required check has failed and any check is
queued or running (a required verdict job does not exist until the jobs it needs
have ended), or a required one is missing and the last check ended less than a
minute ago (GitHub has yet to create the verdict job), or all required ones are
green (the merge guards, the owner's merge in owner mode, can still settle): then
the pull request stays open up to the cap, createdAt + 24:30. In every other case,
and with required checks that cannot be read, the 10-minute window holds. Owner
mode never merges.
Each outcome also appends one journal line and one event that wakes the owner's
`watch.py run`.

`pr_gate.py sweep [--owner O | --all]` is one idempotent pass over the ledger:
every armed (opened through `open`), open pull request past its deadline whose
window the guard's rule does not extend is closed and recorded; one already
MERGED is recorded as merged. It is the backstop for a guard that died, run once
per controller wake by `watch.py run`; there is no timer.

`pr_gate.py report --repo R [--no-ci]` lists open pull requests with age and
ledger tie. It exits 1 when an armed pull request is past its window (its
deadline, or its cap while the checks extend it), else 2
when the p90 wall time of the required checks over the last 20 pull-request
runs exceeds 8.5 minutes.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

try:
    import ledger_store
except ModuleNotFoundError as error:  # run with -I, or loaded by path: the module beside this file
    if error.name != "ledger_store":
        raise
    spec = importlib.util.spec_from_file_location("ledger_store", Path(__file__).with_name("ledger_store.py"))
    ledger_store = importlib.util.module_from_spec(spec)
    sys.modules["ledger_store"] = ledger_store
    spec.loader.exec_module(ledger_store)

DEADLINE = 600
CAP = 1500
MARGIN = 30
POLL = 15
GIVE_UP = 1800
SETTLE = 60   # GitHub creates a verdict job within a second or two of the last job it needs; the rest is margin
GH_TIMEOUT = 60
CI_P90_LIMIT = 8.5 * 60
CI_RUNS = 20
MERGEABLE = ("CLEAN", "UNSTABLE", "HAS_HOOKS")
FAILED = "red"
VIEW_FIELDS = ("state,number,url,title,createdAt,headRefOid,headRefName,baseRefName,isDraft,"
               "mergeStateStatus,mergeCommit,statusCheckRollup")
SHA = re.compile(r"[0-9a-f]{40}")
PR_URL = re.compile(re.escape("https://github.com/") + r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
                    r"([A-Za-z0-9._-]{1,100})/pull/([1-9][0-9]{0,9})")
SCRIPTS = Path(__file__).resolve().parent


class Refused(ValueError):
    """A preflight refusal: nothing was created."""


class Env:
    """The gh/git runner, clock and process spawner; tests replace it."""

    def run(self, argv, cwd=None, timeout=GH_TIMEOUT):
        try:
            result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                    timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            return 127, "", type(error).__name__ + ": " + str(error)
        return result.returncode, result.stdout, result.stderr

    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)

    def spawn(self, argv, log, cwd):
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=descriptor,
                                       stderr=descriptor, start_new_session=True, close_fds=True)
        finally:
            os.close(descriptor)
        return process.pid


def state_root():
    return ledger_store.default_root()


def state_store():
    """The ledger store (ledger_store.open reads <root>/config.json)."""
    return ledger_store.open(state_root())


def owner_key(owner):
    """The key watch.py uses for this owner's files under <state>/watchers/."""
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()[:16]


def epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def tasks_module():
    try:
        return sys.modules["tasks"]
    except KeyError:
        pass
    spec = importlib.util.spec_from_file_location("tasks", SCRIPTS / "tasks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["tasks"] = module
    spec.loader.exec_module(module)
    return module


def ledger(argv):
    """One tasks.py command, in process and under the ledger lock; returns its JSON result."""
    tasks = tasks_module()
    root = tasks.root_dir()
    parser = tasks.parser()
    parser.exit_on_error = False
    try:
        args = parser.parse_args(argv)
    except (argparse.ArgumentError, SystemExit) as error:
        raise ValueError("ledger arguments refused: " + " ".join(argv[:2])) from error
    tasks.load_before_lock(args, root)
    with tasks.locked(root):
        return tasks.run(args, root)


def read_task(store, task_id):
    if not re.fullmatch(r"[0-9a-f]{16}", task_id or ""):
        raise ValueError("invalid task ID")
    return store.read_task(task_id)


def owner_text(owner):
    """The bytes a cached record of one of owner's tasks always holds (CacheFile lines are json.dumps output)."""
    return b'"owner": ' + json.dumps(owner, ensure_ascii=False).encode("utf-8")


def matching_tasks(store, reads, command, *needles):
    """[(directory name, record)] in name order from reads (ledger_client.RemoteReads), leaving out tasks whose
    record cannot hold every needle (bytes of its JSON); raises reads.Fallback. The caller still tests the
    records: a needle may match text of another field.

    Parsing the whole cache is most of a read's time, and a caller wants a few tasks of some 1,100. A task is left
    out unparsed only when its cached line lacks a needle and ends with the fingerprint task.json has now: that
    line was checked equal to this very file when it was cached. This holds for a task the feed names as well,
    because the file is the answer whenever the service differs from it. Any other line takes the normal path."""
    fingerprint = sys.modules[type(reads).__module__].fingerprint
    stats = {}

    def scan():   # called by the read once it has loaded the cache file, while the service answers
        stats.update(ledger_store.task_dir_stats(store.root))
        cached = reads.store.raw if reads.cursor is not None else {}   # no cursor: another service's cache
        for task_id, line in cached.items():
            info = stats.get(task_id)
            if info is None or not stat.S_ISREG(info.st_mode) or all(needle in line for needle in needles):
                continue
            tail = b'"file": ' + json.dumps(fingerprint(info)).encode("ascii") + b"}"
            if line.endswith((tail, tail + b"}")):   # a service record, or a file's own under "local"
                del stats[task_id]
        return stats

    found = reads.tasks(None, command=command, scan=scan)
    local, reads.local_records = reads.local_records, {}   # the records go to the caller; the reader keeps none
    rows = []
    for name in sorted(stats):
        task = found.get(name, local.get(name))
        if task is None:
            try:
                task = json.loads(store.read_task_bytes(name))
            except (OSError, ValueError):
                continue
        rows.append((name, task))
    return rows


def armed_entries(store, remote=False, owner=None):
    """(task, entry) for every ledger pull request opened through `open`; task files without one are skipped
    from their bytes, so a sweep over a large ledger parses only the few files that can match.

    remote (the sweep): when the client config selects remote reads (design 13, M7), the task records come from
    the read function through ledger_client.RemoteReads (matching_tasks; the files answer whenever the service
    cannot, and a task it does not know is read from its file). Every task is considered, not only those of
    the PR#OPEN index, so a task the service lacks can never hide an overdue pull request from the sweep.
    owner only spares that read the parsing of other controllers' tasks; some of theirs may still be returned."""
    if getattr(store, "backend", None) == "remote":
        try:
            # Not live_tasks: it lacks accepted, reported tasks, whose pull requests may still be open.
            return [(task, entry) for task in store.iter_tasks(skip_unreadable=True)
                    if isinstance(task, dict) and (owner is None or task.get("owner") == owner)
                    for entry in task.get("pr") or []
                    if isinstance(entry, dict) and entry.get("deadline_at") and entry.get("head")]
        except (OSError, ValueError):
            pass
    reads = ledger_store.remote_reads(store.root) if remote and type(store) is ledger_store.FileStore else None
    if reads is not None:
        needles = [b'"deadline_at"'] + ([owner_text(owner)] if owner is not None else [])
        try:
            rows = matching_tasks(store, reads, "pr-gate-sweep", *needles)
        except reads.Fallback:
            pass
        else:
            return [(task, entry) for _name, task in rows if isinstance(task, dict) for entry in task.get("pr") or []
                    if isinstance(entry, dict) and entry.get("deadline_at") and entry.get("head")]
    found = []
    try:
        names = store.task_names()
    except OSError:
        return found
    for name in names:
        try:
            raw = store.read_task_bytes(name)
        except OSError:
            continue
        if b'"deadline_at"' not in raw:
            continue
        try:
            task = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(task, dict):
            continue
        for entry in task.get("pr") or []:
            if isinstance(entry, dict) and entry.get("deadline_at") and entry.get("head"):
                found.append((task, entry))
    return found


def open_entries(store):
    """(task, entry) for every ledger pull request with neither a merge nor a close record."""
    if getattr(store, "backend", None) == "remote":
        try:
            return [(task, entry) for task in store.iter_tasks(skip_unreadable=True)
                    if isinstance(task, dict) and task.get("state") not in ("accepted", "cancelled")
                    for entry in task.get("pr") or []
                    if isinstance(entry, dict) and "merge" not in entry and "closed" not in entry]
        except (OSError, ValueError):
            pass
    found = []
    try:
        names = store.task_names()
    except OSError:
        return found
    for name in names:
        try:
            raw = store.read_task_bytes(name)
        except OSError:
            continue
        if b'"pr"' not in raw:
            continue
        try:
            task = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(task, dict) or task.get("state") in ("accepted", "cancelled"):
            continue
        for entry in task.get("pr") or []:
            if isinstance(entry, dict) and "merge" not in entry and "closed" not in entry:
                found.append((task, entry))
    return found


def activation_time(store):
    """The gate's activation time, or None: armed pull requests recorded earlier are only reported."""
    try:
        record = json.loads(store.read_root_text("pr-gate-activation.json"))
        return epoch(record["activated_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def gh_json(env, argv, cwd=None):
    code, out, _err = env.run(argv, cwd=cwd)
    if code:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def view(env, repo, number, cwd=None):
    data = gh_json(env, ["gh", "pr", "view", str(number), "--repo", repo, "--json", VIEW_FIELDS], cwd)
    return data if isinstance(data, dict) and data.get("state") else None


def required_checks(env, repo, base, cwd=None):
    """Context names the base branch's rules require, or None when they cannot be read."""
    rules = gh_json(env, ["gh", "api", "repos/%s/rules/branches/%s" % (repo, base)], cwd)
    if not isinstance(rules, list):
        return None
    names = set()
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
            for check in (rule.get("parameters") or {}).get("required_status_checks") or []:
                if isinstance(check, dict) and check.get("context"):
                    names.add(check["context"])
    return names


def check_states(rollup, names):
    """Each named check's state on the head: 'green' (COMPLETED with SUCCESS), 'red' (finished otherwise),
    'running' (reported and not finished) or 'absent' (not reported; a commit-status context that GitHub only
    EXPECTS counts as not reported). A queued or running check is running whatever its conclusion field says:
    gh reports a queued check's conclusion as an empty string, not null."""
    latest = {}
    for item in rollup or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name") if item.get("__typename") == "CheckRun" else item.get("context")
        if name not in names:
            continue
        key = item.get("startedAt") or item.get("createdAt") or ""
        if name not in latest or key >= latest[name][0]:
            latest[name] = (key, item)
    states = {}
    for name in sorted(names):
        if name not in latest:
            states[name] = "absent"
            continue
        item = latest[name][1]
        if item.get("__typename") == "CheckRun":
            conclusion = item.get("conclusion") or ""
            if item.get("status") != "COMPLETED" or not conclusion:
                states[name] = "running"
            else:
                states[name] = "green" if conclusion == "SUCCESS" else FAILED
        else:
            value = item.get("state")
            states[name] = ("green" if value == "SUCCESS" else "running" if value == "PENDING"
                            else "absent" if value == "EXPECTED" else FAILED)
    return states


def check_state(rollup, names):
    """'green' when every named check is COMPLETED with SUCCESS on the head, 'red' when one finished otherwise,
    else 'pending' (one is queued, running or not reported yet)."""
    if not names:
        return "pending"
    states = set(check_states(rollup, names).values())
    if FAILED in states:
        return FAILED
    return "green" if states == {"green"} else "pending"


def ended_lately(rollup, now):
    """True when a check on the head completed less than SETTLE seconds before now."""
    ends = [item["completedAt"] for item in rollup or [] if isinstance(item, dict)
            and item.get("status") == "COMPLETED" and item.get("completedAt")]
    return any(now - epoch(end) < SETTLE for end in ends)


def extends(rollup, names, now):
    """True when the checks keep the window open past createdAt + 9:30, up to the cap: no required one has
    failed, and all are green or any check on the head is queued or running. That check need not be a required
    one: GitHub creates a job, such as a required verdict, only when the jobs it needs have ended. For the moment
    between the two nothing runs, so a missing required check also counts as coming while the last check ended
    less than SETTLE seconds ago. False when no required check is known, when one failed, or when a missing one
    has nothing left to wait for."""
    if not names:
        return False
    states = set(check_states(rollup, names).values())
    reported = {item.get("name") or item.get("context") for item in rollup or [] if isinstance(item, dict)}
    running = ("running" in check_states(rollup, reported - {None}).values()
               or ("absent" in states and ended_lately(rollup, now)))
    return FAILED not in states and (running or states == {"green"})


def decide(pr, entry, required, now, authorized):
    """The guard's next action for one view of the pull request."""
    if pr["state"] == "MERGED":
        return ("record-merged", None)
    if pr["state"] != "OPEN":
        return ("gone", None)
    opened = epoch(pr["createdAt"])
    window = "owner-window" if entry["merge_mode"] == "owner" else "deadline"
    if now >= opened + CAP - MARGIN:
        return ("close", window)
    late = now >= opened + DEADLINE - MARGIN
    if pr["headRefOid"] != entry["head"]:
        return ("close", "head-changed")
    if pr.get("isDraft"):
        return ("close", "draft")
    if pr.get("mergeStateStatus") == "DIRTY":
        return ("close", "dirty")
    if required is None:
        return ("close", window) if late else ("wait", "required checks unread")
    names = set(required) | set(entry.get("also_require") or [])
    rollup = pr.get("statusCheckRollup")
    checks = check_state(rollup, names)
    if checks == FAILED:
        return ("close", "red")
    if late and not extends(rollup, names, now):
        return ("close", window)
    if checks != "green":
        return ("wait", "checks, window extended" if late else "checks")
    if entry["merge_mode"] != "controller":
        return ("wait", "owner merges")
    if pr.get("mergeStateStatus") not in MERGEABLE:
        return ("wait", "mergeStateStatus " + str(pr.get("mergeStateStatus")))
    if not authorized:
        return ("wait", "authorization file missing")
    return ("merge", None)


def authorized(entry):
    path = entry.get("authorization")
    if not path:
        return False
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def branch_deleted(env, repo, branch, cwd=None):
    code, _out, err = env.run(["gh", "api", "repos/%s/git/ref/heads/%s" % (repo, branch)], cwd=cwd)
    return code != 0 and ("404" in err or "Not Found" in err)


def notify(store, owner, record):
    """Append one event that wakes the owner's watch.py run."""
    store.append_watcher(owner_key(owner) + ".pr-events.jsonl",
                         (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))


def journal(owner, text):
    try:
        ledger(["journal", "--owner", owner, "--text", text])
    except (ValueError, OSError):
        pass


def record_merged(env, task, entry, pr, cwd, store, by, events):
    sha = (pr.get("mergeCommit") or {}).get("oid") or ""
    if not SHA.fullmatch(sha):
        return None
    argv = ["merged", task["id"], "--owner", task["owner"], "--url", entry["url"], "--sha", sha, "--by", by]
    if branch_deleted(env, entry["repo"], entry["branch"], cwd):
        argv.append("--deleted-branch")
    ledger(argv)
    journal(task["owner"], "PR window: merged %s at %s; task %s" % (entry["url"], sha[:12], task["id"]))
    action = {"action": "merged", "url": entry["url"], "task": task["id"], "sha": sha, "by": by}
    if events:
        notify(store, task["owner"], dict(action, at=iso(env.now())))
    return action


def close(env, task, entry, reason, cwd, store, events):
    """Close the pull request, keeping its branch, then record pr-closed. None when GitHub did not close it."""
    comment = ("Chief of Staff PR window: closed (%s). Branch %s is kept; a retry opens a new pull request."
               % (reason, entry["branch"]))
    env.run(["gh", "pr", "close", str(entry["number"]), "--repo", entry["repo"], "--comment", comment], cwd=cwd)
    after = view(env, entry["repo"], entry["number"], cwd)
    if after is None:
        return None
    if after["state"] == "MERGED":
        return record_merged(env, task, entry, after, cwd, store, "owner" if entry["merge_mode"] == "owner"
                             else "controller", events)
    if after["state"] != "CLOSED":
        return None
    head = after.get("headRefOid") if SHA.fullmatch(after.get("headRefOid") or "") else entry["head"]
    ledger(["pr-closed", task["id"], "--owner", task["owner"], "--url", entry["url"], "--reason", reason,
            "--head", head, "--at", iso(env.now())])
    journal(task["owner"], "PR window: closed %s (%s), branch %s kept; task %s"
            % (entry["url"], reason, entry["branch"], task["id"]))
    action = {"action": "closed", "url": entry["url"], "task": task["id"], "reason": reason}
    if events:
        notify(store, task["owner"], dict(action, at=iso(env.now())))
    return action


def record_external(env, task, entry, pr, store, events):
    """Record a pull request closed outside the gate (by a person, or by a gate run that died before its record),
    so it leaves the armed set and the controller learns of it."""
    head = pr.get("headRefOid") if SHA.fullmatch(pr.get("headRefOid") or "") else entry["head"]
    ledger(["pr-closed", task["id"], "--owner", task["owner"], "--url", entry["url"], "--reason", "external",
            "--head", head, "--at", iso(env.now())])
    journal(task["owner"], "PR window: %s was closed outside the gate, branch %s kept; task %s"
            % (entry["url"], entry["branch"], task["id"]))
    action = {"action": "closed", "url": entry["url"], "task": task["id"], "reason": "external"}
    if events:
        notify(store, task["owner"], dict(action, at=iso(env.now())))
    return action


def find_entry(store, task_id, url):
    task = read_task(store, task_id)
    entry = next((e for e in task.get("pr") or [] if e.get("url") == url), None)
    if entry is None or not entry.get("deadline_at"):
        raise ValueError("no pull request opened through the PR window gate is recorded at " + url)
    return task, entry


def guard(env, task_id, url, out=None):
    """Poll until the pull request is merged or closed; returns the exit code (3: gave up, sweep is the
    backstop)."""
    out = out or sys.stdout
    store = state_store()
    cwd = str(store.entry_dir(task_id))
    required = None
    while True:
        task, entry = find_entry(store, task_id, url)
        if "merge" in entry or "closed" in entry:
            print(json.dumps({"guard": "recorded", "url": url}), file=out, flush=True)
            return 0
        pr = view(env, entry["repo"], entry["number"], cwd)
        now = env.now()
        if pr is not None and required is None:
            required = required_checks(env, entry["repo"], pr.get("baseRefName") or "main", cwd)
        if now >= epoch(entry["deadline_at"]) + GIVE_UP:
            print(json.dumps({"guard": "gave up", "url": url, "at": iso(now)}), file=out, flush=True)
            return 3
        if pr is None:
            env.sleep(POLL)
            continue
        action, why = decide(pr, entry, required, now, authorized(entry))
        print(json.dumps({"guard": action, "why": why, "url": url, "at": iso(now)}), file=out, flush=True)
        try:
            if action == "gone":
                record_external(env, task, entry, pr, store, True)
                return 0
            if act(env, task, entry, pr, action, why, cwd, store):
                return 0
        except (ValueError, ledger_store.LockBusy) as error:
            # A sweep may have recorded the same pull request first, or the ledger lock stayed busy; the next pass
            # reads the record, or what GitHub says now, and records that.
            print(json.dumps({"guard": "ledger refused", "why": str(error), "url": url}), file=out, flush=True)
        env.sleep(POLL)


def act(env, task, entry, pr, action, why, cwd, store):
    """Carry out one guard decision; True once a merge or close is recorded."""
    if action == "record-merged":
        return bool(record_merged(env, task, entry, pr, cwd, store,
                                  "owner" if entry["merge_mode"] == "owner" else "controller", True))
    if action == "close":
        return bool(close(env, task, entry, why, cwd, store, True))
    if action == "merge":
        subject = "%s (#%s)" % (pr.get("title") or entry["branch"], entry["number"])
        env.run(["gh", "pr", "merge", str(entry["number"]), "--repo", entry["repo"], "--squash", "--subject",
                 subject, "--match-head-commit", entry["head"], "--delete-branch"], cwd=cwd)
        # A merge call that failed or timed out merged nothing: only a MERGED readback is recorded.
        after = view(env, entry["repo"], entry["number"], cwd)
        if after is not None and after["state"] == "MERGED":
            return bool(record_merged(env, task, entry, after, cwd, store, "controller", True))
    return False


def cached_required(env, cache, repo, base, cwd=None):
    """required_checks once per (repo, base) in one pass; an unreadable answer is not cached."""
    key = (repo, base)
    if cache.get(key) is None:
        cache[key] = required_checks(env, repo, base, cwd)
    return cache[key]


def sweep(env, owner=None):
    """One pass: close every armed, open, overdue pull request; record a merge a dead guard missed."""
    store = state_store()
    now = env.now()
    activated = activation_time(store)
    actions = []
    rules = {}
    for task, entry in armed_entries(store, remote=True, owner=owner):
        if owner is not None and task.get("owner") != owner:
            continue
        if "merge" in entry or "closed" in entry:
            continue
        if activated is not None and epoch(entry.get("added_at") or entry["deadline_at"]) < activated:
            continue
        deadline = epoch(entry["deadline_at"])
        if now < deadline - MARGIN:
            continue
        cwd = str(store.entry_dir(task["id"]))
        pr = view(env, entry["repo"], entry["number"], cwd)
        if pr is None:
            actions.append({"action": "unread", "url": entry["url"], "task": task["id"]})
            continue
        try:
            if pr["state"] == "MERGED":
                done = record_merged(env, task, entry, pr, cwd, store,
                                     "owner" if entry["merge_mode"] == "owner" else "controller", False)
            elif pr["state"] == "OPEN":
                required = cached_required(env, rules, entry["repo"], pr.get("baseRefName") or "main", cwd)
                action, why = decide(pr, entry, required, now, authorized(entry))
                if action != "close":
                    continue  # in its window (extended, or the guard merges); a later pass closes it at the cap
                done = close(env, task, entry, why, cwd, store, False)
            elif pr["state"] == "CLOSED":
                done = record_external(env, task, entry, pr, store, False)
            else:
                continue
        except (ValueError, ledger_store.LockBusy) as error:
            # A guard may have recorded it in the meantime, or the ledger lock stayed busy; one entry never stops
            # the pass, and the next pass sees an entry without a record again.
            done = {"action": "ledger refused", "url": entry["url"], "task": task["id"], "reason": str(error)}
        actions.append(done or {"action": "close failed", "url": entry["url"], "task": task["id"]})
    return {"actions": actions}


def preflight(env, store, args):
    """Every refusal of `open`; returns (task, repo, base). Nothing is created here."""
    task = read_task(store, args.task_id)
    if task.get("owner") != args.owner:
        raise Refused("the task belongs to another controller")
    if not SHA.fullmatch(args.sha):
        raise Refused("--sha must be a 40-hex commit")
    if args.merge_mode == "controller":
        if not args.authorization or not os.path.isabs(args.authorization) or not authorized(
                {"authorization": args.authorization}):
            raise Refused("controller mode needs an existing merge authorization file (--authorization)")
    repo_dir = str(args.repo_dir)
    code, _out, err = env.run(["git", "-C", repo_dir, "fetch", "--quiet", "origin"])
    if code:
        raise Refused("git fetch origin failed: " + err.strip()[:200])
    info = gh_json(env, ["gh", "repo", "view", "--json", "nameWithOwner,defaultBranchRef"], repo_dir)
    if not isinstance(info, dict) or not info.get("nameWithOwner"):
        raise Refused("gh repo view failed in " + repo_dir)
    repo = info["nameWithOwner"]
    default = (info.get("defaultBranchRef") or {}).get("name")
    base = args.base or default
    if base != default:
        raise Refused("base %s is not the default branch %s: stacked pull requests are not opened" % (base, default))
    names = required_checks(env, repo, base, repo_dir)
    if names is None:
        raise Refused("cannot read the required checks of %s in %s, and the gate never merges without them"
                      % (base, repo))
    names |= set(args.also_require or [])
    if not any(check.strip() for check in names):
        raise Refused("no check is required, so the gate would close the pull request unmerged at the end of its "
                      "window: name the check that must pass with --also-require <check>, or add a required status "
                      "check to the ruleset of %s in %s" % (base, repo))
    code, out, _err = env.run(["git", "-C", repo_dir, "ls-remote", "origin", "refs/heads/" + args.branch])
    pushed = out.split()[0] if not code and out.split() else None
    if pushed is None:
        raise Refused("branch %s is not pushed to origin" % args.branch)
    if pushed != args.sha:
        raise Refused("the pushed head of %s is %s, not --sha %s" % (args.branch, pushed, args.sha))
    code, _out, err = env.run(["git", "-C", repo_dir, "merge-tree", "--write-tree", "origin/" + base, args.sha])
    if code == 1:
        raise Refused("%s does not merge cleanly with origin/%s; merge origin/%s into the branch first"
                      % (args.branch, base, base))
    if code:
        raise Refused("git merge-tree failed: " + err.strip()[:200])
    code, out, err = env.run(["git", "-C", repo_dir, "diff", "--name-only", "origin/%s...%s" % (base, args.sha)])
    if code:
        raise Refused("git diff failed: " + err.strip()[:200])
    files = {line for line in out.splitlines() if line}
    same = gh_json(env, ["gh", "pr", "list", "--repo", repo, "--head", args.branch, "--state", "open", "--json",
                         "url"], repo_dir)
    if not isinstance(same, list):
        raise Refused("gh pr list failed for " + repo)
    if same:
        raise Refused("a pull request is already open for %s: %s" % (args.branch, same[0].get("url")))
    for other_task, entry in open_entries(store):
        if entry.get("repo") != repo:
            continue
        other = gh_json(env, ["gh", "pr", "view", str(entry["number"]), "--repo", repo, "--json", "state,files"],
                        repo_dir)
        if not isinstance(other, dict):
            raise Refused("cannot read %s to check overlap" % entry["url"])
        if other.get("state") != "OPEN":
            continue
        shared = sorted(files & {f.get("path") for f in other.get("files") or [] if isinstance(f, dict)})
        if shared:
            raise Refused("overlaps open Chief of Staff pull request %s (task %s) in %s; wait until it closes, "
                          "then merge origin/%s forward" % (entry["url"], other_task["id"], ", ".join(shared[:5]),
                                                             base))
    return task, repo, base


def abandon(env, repo, number, cwd, why):
    """Close a pull request that open created but could not arm; True when GitHub accepted the close."""
    code, _out, _err = env.run(["gh", "pr", "close", str(number), "--repo", repo, "--comment",
                                "Chief of Staff PR window: closed at once because %s." % why], cwd)
    return code == 0


def open_pr(env, args):
    store = state_store()
    task, repo, base = preflight(env, store, args)
    repo_dir = str(args.repo_dir)
    code, out, err = env.run(["gh", "pr", "create", "--repo", repo, "--base", base, "--head", args.branch,
                              "--title", args.title, "--body-file", str(args.body_file)], repo_dir)
    match = PR_URL.search(out or "")
    if code or not match:
        raise ValueError("gh pr create failed: " + (err or out).strip()[:300])
    url = match.group(0)
    number = int(match.group(3))
    pr = view(env, repo, number, repo_dir)
    if pr is None:
        # Never leave an open pull request that no ledger entry, guard or sweep knows about.
        closed = abandon(env, repo, number, repo_dir, "it could not be read back after it was opened")
        raise ValueError("opened %s but cannot read it back; %s" % (url, "closed it" if closed else
                                                                     "the close failed too, close it by hand"))
    deadline = iso(epoch(pr["createdAt"]) + DEADLINE)
    record = ["pr", task["id"], "--owner", args.owner, "--url", url, "--head", args.sha, "--branch", args.branch,
              "--deadline-at", deadline, "--merge-mode", args.merge_mode]
    if args.authorization:
        record += ["--authorization", args.authorization]
    for check in args.also_require or []:
        record += ["--also-require", check]
    try:
        ledger(record)
    except (ValueError, OSError) as error:
        closed = abandon(env, repo, number, repo_dir, "the ledger record failed")
        raise ValueError("ledger record failed, pull request %s: %s" % ("closed" if closed else
                                                                        "NOT closed, close it by hand", error)) from error
    journal(args.owner, "PR window: opened %s at %s, deadline %s (cap %s while required checks run); task %s"
            % (url, args.sha[:12], deadline, iso(epoch(pr["createdAt"]) + CAP), task["id"]))
    task_dir = store.entry_dir(task["id"])
    log = task_dir / ("pr-gate-%d.log" % number)
    pid = env.spawn([sys.executable, str(Path(__file__).resolve()), "guard", task["id"], "--url", url], str(log),
                    str(task_dir))
    store.write_artifact_text(task["id"], "pr-gate-%d.pid" % number, "%d\n" % pid)
    return {"url": url, "number": number, "created_at": pr["createdAt"], "deadline_at": deadline,
            "close_by": iso(epoch(pr["createdAt"]) + DEADLINE - MARGIN),
            "cap_close_by": iso(epoch(pr["createdAt"]) + CAP - MARGIN), "guard_pid": pid, "log": str(log)}


def p90(values):
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * 9 // 10) - 1)] if ordered else None


def ci_p90(env, repo, workflow, required):
    runs = gh_json(env, ["gh", "run", "list", "--repo", repo, "--workflow", workflow, "--event", "pull_request",
                         "--status", "success", "--limit", str(CI_RUNS), "--json", "databaseId,createdAt"])
    if not isinstance(runs, list):
        return None
    walls = []
    for run in runs:
        jobs = gh_json(env, ["gh", "run", "view", str(run.get("databaseId")), "--repo", repo, "--json", "jobs"])
        ends = [epoch(job["completedAt"]) for job in (jobs or {}).get("jobs") or []
                if job.get("name") in required and job.get("completedAt")]
        if ends and run.get("createdAt"):
            walls.append(max(ends) - epoch(run["createdAt"]))
    return p90(walls)


def report(env, args):
    store = state_store()
    now = env.now()
    listed = gh_json(env, ["gh", "pr", "list", "--repo", args.repo, "--state", "open", "--limit", "100", "--json",
                           "number,url,createdAt,headRefName,isDraft"])
    if not isinstance(listed, list):
        raise ValueError("gh pr list failed for " + args.repo)
    ledger_ties = {}
    for task, entry in open_entries(store):
        ledger_ties[entry.get("url")] = (task, entry)
    rows = []
    overdue = False
    rules = {}
    for pr in listed:
        task, entry = ledger_ties.get(pr.get("url"), (None, None))
        armed = bool(entry and entry.get("deadline_at"))
        late = armed and now >= epoch(entry["deadline_at"])
        if late and now < epoch(pr["createdAt"]) + CAP:
            live = view(env, args.repo, pr.get("number"))
            names = cached_required(env, rules, args.repo, (live or {}).get("baseRefName") or "main")
            if live is not None and names is not None and extends(
                    live.get("statusCheckRollup"), set(names) | set(entry.get("also_require") or []), now):
                late = False
        overdue = overdue or late
        rows.append({"number": pr.get("number"), "url": pr.get("url"), "branch": pr.get("headRefName"),
                     "draft": pr.get("isDraft"), "age_min": round((now - epoch(pr["createdAt"])) / 60, 1),
                     "task": task["id"] if task else None, "armed": armed,
                     "deadline_at": entry.get("deadline_at") if armed else None, "overdue": late})
    result = {"open": rows, "overdue": overdue}
    code = 1 if overdue else 0
    if not args.no_ci:
        required = required_checks(env, args.repo, "main") or set()
        wall = ci_p90(env, args.repo, args.workflow, required)
        result["required_ci_p90_min"] = round(wall / 60, 1) if wall is not None else None
        if not code and wall is not None and wall > CI_P90_LIMIT:
            code = 2
    return code, result


def parser():
    top = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = top.add_subparsers(dest="command", required=True)
    opener = sub.add_parser("open", help="Preflight, open (never draft), record with a deadline, start the guard")
    opener.add_argument("task_id")
    opener.add_argument("--owner", required=True)
    opener.add_argument("--repo-dir", required=True, type=Path, help="a checkout of the repository")
    opener.add_argument("--branch", required=True)
    opener.add_argument("--sha", required=True, help="the reviewed, pushed branch head")
    opener.add_argument("--title", required=True, help="English; the squash subject is '<title> (#<n>)'")
    opener.add_argument("--body-file", required=True, type=Path)
    opener.add_argument("--base", help="must be the repository default branch (the default)")
    opener.add_argument("--merge-mode", choices=("controller", "owner"), default="controller")
    opener.add_argument("--authorization", help="absolute path of the merge authorization file")
    opener.add_argument("--also-require", action="append", metavar="CHECK")
    watcher = sub.add_parser("guard", help="Merge at green or close; run detached by open")
    watcher.add_argument("task_id")
    watcher.add_argument("--url", required=True)
    sweeper = sub.add_parser("sweep", help="One idempotent pass closing armed, open, overdue pull requests")
    scope = sweeper.add_mutually_exclusive_group(required=True)
    scope.add_argument("--owner")
    scope.add_argument("--all", action="store_true")
    reporter = sub.add_parser("report", help="Read-only: open pull requests, deadlines and the required-CI p90")
    reporter.add_argument("--repo", required=True)
    reporter.add_argument("--workflow", default="test-setup.yml")
    reporter.add_argument("--no-ci", action="store_true")
    return top


def main(argv=None, env=None):
    args = parser().parse_args(argv)
    env = env or Env()
    try:
        if args.command == "open":
            result = open_pr(env, args)
        elif args.command == "guard":
            return guard(env, args.task_id, args.url)
        elif args.command == "sweep":
            result = sweep(env, None if args.all else args.owner)
        else:
            code, result = report(env, args)
            print(json.dumps(result, ensure_ascii=False))
            return code
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Refused as error:
        print(json.dumps({"refused": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

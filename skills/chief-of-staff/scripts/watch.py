#!/usr/bin/env python3
"""Standard Chief of Staff watcher: wake the controller when a live worker needs it.

`watch.py run --owner OWNER` watches every task of OWNER in state starting or
running whose latest attempt has no ended_at, all routes included. It reads the
ledger and asks hc about the terminals every 30 s; in between it looks for new
worker messages, envelopes and pull request events every second. A file found
then is judged against its task.json read at that moment, and a task that was
retried, ended or handed over since the last ledger read causes the next one at
once. It exits 0 with one line naming the cause when one of these appears:

- envelope-<attempt>.json in the task directory;
- an unread inbox message of kind question, done, failed, blocked or wait that
  `tasks.py inbox` would list as a message: the same file name, attempt, nonce
  and field checks (step and note never wake; a rejected or ignored file never
  wakes; a message acknowledged with `tasks.py inbox-ack` has left inbox/);
- an hc-route terminal that `hc get --json` reports blocked, or confirms absent
  (exit 3 with error kind not_found, or a terminal no longer live);
- an event the PR window gate's guard (pr_gate.py) appended to
  <state>/watchers/<key>.pr-events.jsonl: a pull request it merged or closed.
  <key>.pr-seen.json counts the events already reported. An event counts once its wake line is written, so one
  whose line could not be written wakes the next watcher;
- the time limit (heartbeat).

After each wake (not after a signal) it runs the sweep of `pr_gate.py sweep
--owner OWNER` once, the backstop that closes this owner's armed, open, overdue
pull requests when their guard died; there is no timer. Each sweep action adds
one line "sweep: <action> <url> (<reason>)" after the wake line; a sweep that
does nothing prints nothing, and one that fails, or has not returned after
SWEEP_TIMEOUT, prints "sweep: failed (...)". It runs in this process, which
already holds the read connection, on a thread that the watcher can leave behind.

Agent-route attempts have no terminal: only their files are watched. An `hc get`
that fails any other way (an unreachable machine, a timeout) does not wake. A
terminal condition this owner's watcher already reported is kept in
<state>/watchers/<key>.seen.json and does not wake a re-armed watcher; it is
forgotten once the terminal is seen healthy again. An empty watch set exits at
once with "no live attempts".

While it runs, <state>/watchers/<key>.json (key: the first 16 hex digits of
sha256(owner)) holds {owner, pid, started_at, expires_at, tasks}, written
atomically and removed on every exit path, SIGTERM included. One watcher per
owner: a new one takes the record over, and the one before it, which may belong to
a session that ended, sees that within a second, prints "superseded: ..." and
exits 0 without a sweep.

With "reads": "remote" in the ledger client config (design 13, M7), `run` takes its live set from the read
function and its change feed (watched_attempts) and records the source in the client state's
feed-<controller>.json for the hooks; worker messages and envelopes are still files until M8.

Ledger work mode (design 9.4 step 5): while `run` polls, it renews the credential file of every live attempt
that `tasks.py worker-open --ledger-mode work` opted in, once the file is within 15 minutes of its 1-hour expiry
(so about every 45 minutes), through cosl's renew_credentials. A renewal never wakes the controller; a failed
one prints one line on stderr and is tried again after RENEW_RETRY seconds. A removed file (receive, retry)
is never reissued. `status` never renews.

`watch.py status [--owner OWNER]` is read-only. It prints {owner, live,
unguarded, armed}: live attempts, the non-agent ones among them (the harness
notifies the controller when an agent-route worker finishes), and whether a
watcher record for the owner names a live pid and an unexpired time. Without
--owner it first checks whether any owner has a live non-agent attempt; only
then does it resolve this terminal's owner with the Herdr skill's
`caller-context.py resolve` (about 0.7 s). When none has, it prints owner, live
and armed as null and unguarded as [], so the Stop and post-compaction hooks
stay silent without paying for the resolution.

With an owner, `status` also prints `retirement`: what `tasks.py retirable`
(read-only and driven by hc; its prune check reads the owner of every task.json
in the root a worker's argv names, once per root) lists for an hc owner, as
{due, finished, outside, outside_open, orphan, blocked} address lists and
`retire`, the retire-now/retire-finished/retire-outside rows with the task
state and the exact command. It is null for a non-hc owner and on any error
(an unreachable hc included): the rest of `status` is unchanged.
`watch.py status --retirement-only [--owner OWNER]` prints only {owner,
retirement} and skips status's own scan for unguarded attempts; the retirement Stop hook
(hooks/warn-cos-retirement-due.rb) uses it.
"""

import hashlib
import json
import os
import sys

try:
    import ledger_store
except ModuleNotFoundError as error:  # run with -I, or loaded by path: the module beside this file
    if error.name != "ledger_store":
        raise
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("ledger_store", Path(__file__).with_name("ledger_store.py"))
    ledger_store = importlib.util.module_from_spec(spec)
    sys.modules["ledger_store"] = ledger_store
    spec.loader.exec_module(ledger_store)


LIVE_STATES = ("starting", "running")
WAKE_KINDS = ("question", "done", "failed", "blocked", "wait")
HC_TIMEOUT = 10
CALLER_TIMEOUT = 4
# tasks.py writes task.json with json.dump(indent=2): the top-level keys, and only
# they, sit on lines that start with exactly two spaces and a quote.
LAYOUT = b'{\n  "'
STATE_LINE = b'\n  "state": "'
LIVE_VALUES = tuple(state.encode() for state in LIVE_STATES)
SWEEP_TIMEOUT = 120
FILE_CHECK = 1   # seconds between two looks at the workers' files; --interval is the time between ledger reads


def state_root():
    return ledger_store.default_root()


def caller_context():
    """The program that names this terminal's controller for `status`, which only reads: no proof depends on it, so
    COS_CALLER_CONTEXT may replace it on any ledger. The commands that need a proof use placement.caller_context.
    status does not import placement.py: the hooks give it a few seconds, and may have only ledger_store.py beside it."""
    from pathlib import Path
    return Path(os.environ.get(
        "COS_CALLER_CONTEXT", "~/.agents/skills/herdr/caller-context.py")).expanduser()


def owner_key(owner):
    import hashlib
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()[:16]


def record_name(owner):
    return owner_key(owner) + ".json"


def seen_name(owner):
    return owner_key(owner) + ".seen.json"


def pr_events_name(owner):
    return owner_key(owner) + ".pr-events.jsonl"


def pr_seen_name(owner):
    return owner_key(owner) + ".pr-seen.json"


def pr_gate_path():
    from pathlib import Path
    return Path(os.environ.get("COS_PR_GATE") or Path(__file__).resolve().with_name("pr_gate.py"))


def pr_gate_module(path=None):
    """pr_gate.py beside this file, loaded once; or the stand-in at path."""
    import importlib.util
    from pathlib import Path
    own = Path(__file__).resolve().with_name("pr_gate.py")
    path = path or own
    loaded = sys.modules.get("pr_gate")
    if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == path:
        return loaded
    spec = importlib.util.spec_from_file_location("pr_gate" if path == own else "cos_pr_gate_stand_in", path)
    module = importlib.util.module_from_spec(spec)
    if path == own:
        sys.modules["pr_gate"] = module
    spec.loader.exec_module(module)
    return module


def iso(moment):
    return moment.isoformat(timespec="seconds")


def may_be_live(raw):
    """False only when the raw task.json shows a top-level state outside LIVE_STATES.

    Decides from the bytes for files in the layout tasks.py writes; any other
    layout, an escaped state value or no state line means "parse it". It never
    answers False for a file whose parsed state is starting or running.
    """
    if not raw.startswith(LAYOUT):
        return True
    start = raw.find(STATE_LINE)
    if start < 0:
        return True
    while start >= 0:
        begin = start + len(STATE_LINE)
        end = raw.find(b'"', begin)
        value = raw[begin:end]
        if end < 0 or b"\\" in value or value in LIVE_VALUES:
            return True
        start = raw.find(STATE_LINE, end)
    return False


def scan(store):
    """Every task, of any owner, in a live state whose latest attempt has not ended."""
    try:
        names = store.task_names()
    except OSError:
        return []
    found = []
    for name in names:
        try:
            raw = store.read_task_bytes(name)
        except OSError:
            continue
        if not may_be_live(raw):
            continue
        try:
            task = json.loads(raw)
        except ValueError:
            continue
        item = live_item(task, name)
        if item is not None:
            found.append(item)
    return found


def known_envelope_digests(task, attempt):
    """SHA-256 digests of envelopes already received or invalidated for this attempt."""
    records = [attempt] + [entry for entry in task.get("history") or ()
                           if isinstance(entry, dict) and entry.get("attempt") in (None, attempt.get("number"))]
    values = [task.get("envelope_sha256")]
    for record in records:
        values += [record.get("envelope_sha256"), record.get("previous_envelope_sha256")]
        invalidated = record.get("invalidated_envelope_sha256")   # a list (tasks.py bind --rebind)
        values += invalidated if isinstance(invalidated, list) else [invalidated]
    return frozenset(value for value in values if isinstance(value, str))


def live_item(task, name):
    """The watch item of a task in a live state whose latest attempt has not ended, else None."""
    if not isinstance(task, dict):
        return None
    attempts = task.get("attempts")
    if task.get("state") not in LIVE_STATES or not isinstance(attempts, list) or not attempts:
        return None
    last = attempts[-1]
    if not isinstance(last, dict) or last.get("ended_at"):
        return None
    return {"task": task.get("id") or name,
            "attempt": last.get("number") or len(attempts),
            "route": last.get("route") or "herdr",
            "terminal": last.get("terminal_id") or last.get("pane"),
            "owner": task.get("owner"),
            "count": len(attempts),
            "nonce": last.get("nonce"),
            "ledger_state": ledger_state(last),
            "known_envelopes": known_envelope_digests(task, last)}


def ledger_state(attempt):
    """The client state directory of a work-mode attempt's credential file, else None."""
    ledger = attempt.get("ledger")   # written only by worker-open --ledger-mode work
    if isinstance(ledger, dict) and not ledger.get("creds_removed_at"):
        state = ledger.get("state")
        return state if isinstance(state, str) and state.startswith("/") else None
    return None


def file_item(store, name):
    """live_item of one task, from the authoritative store on RemoteStore else as scan() reads it."""
    if getattr(store, "backend", None) == "remote":
        try:
            return live_item(store.read_task(name), name)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            pass
    try:
        task = json.loads(store.read_task_bytes(name))
    except (OSError, ValueError):
        return None
    return live_item(task, name)


def live_attempts(store, owner):
    """Tasks of owner in a live state whose latest attempt has not ended."""
    return [item for item in scan(store) if item["owner"] == owner]


def watched_attempts(store, owner):
    """live_attempts for `run`. On RemoteStore, reads through store.live_tasks(owner) with export fallback.
    When the client config selects remote reads for a FileStore root (design 13 M7 and
    7.2), the task records come from the read function through the read cache that the change feed keeps
    current (one `changes` request per poll when nothing changed), only owner's are parsed
    (pr_gate.matching_tasks), and feed-<controller>.json in the client state records the source, with stale: true
    when the files had to answer. Otherwise, and whenever the service cannot answer or pr_gate.py cannot be used
    (the sweep reports that after the wake line), the files are scanned as before. `status` never calls this: the
    hooks run it and must not wait on the network. A client config that turns unreadable or invalid while the
    watcher runs leaves it on the files, as before M7 (the other commands report the bad config)."""
    if getattr(store, "backend", None) == "remote":
        try:
            rows = store.live_tasks(owner)
        except (OSError, ValueError):
            return live_attempts(store, owner)
        return [item for item in (live_item(task, task.get("id")) for task in rows)
                if item is not None and item["owner"] == owner]
    try:
        reads = ledger_store.remote_reads(store.root) if type(store) is ledger_store.FileStore else None
    except (ledger_store.ConfigError, OSError):
        reads = None
    if reads is None:
        return live_attempts(store, owner)
    try:
        gate = pr_gate_module()
        matching_tasks, needle = gate.matching_tasks, gate.owner_text(owner)
    except Exception:  # noqa: BLE001 - a broken or older pr_gate.py must not cost the wake line
        reads.record_feed(owner)
        return live_attempts(store, owner)
    try:
        rows = matching_tasks(store, reads, "watch", needle)
        items = [item for item in (live_item(task, name) for name, task in rows)
                 if item is not None and item["owner"] == owner]
    except reads.Fallback:
        items = live_attempts(store, owner)
    reads.record_feed(owner)
    return items


RENEW_RETRY = 60


def ledger_cosl():
    """scripts/cosl beside this file (loaded only when a live attempt is in ledger work mode)."""
    from importlib.machinery import SourceFileLoader
    import importlib.util
    from pathlib import Path
    loader = SourceFileLoader("cos_cosl_for_watch", str(Path(__file__).resolve().with_name("cosl")))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def renew_ledger_credentials(items, retry_at, *, now=None, issue=None):
    """Renew the credential files of the live work-mode attempts that are due. retry_at maps (task, attempt) to
    the time a failed renewal may be tried again. Returns {(task, attempt): outcome}; never raises."""
    import time
    now = now or time.time
    outcomes = {}
    for item in items:
        state = item.get("ledger_state")
        key = (item["task"], item["attempt"])
        if not state or retry_at.get(key, 0) > now():
            continue
        try:
            outcomes[key] = ledger_cosl().renew_credentials(item["task"], item["attempt"], state=state, issue=issue,
                                                            now=now)
        except Exception as error:  # noqa: BLE001 - CredentialError, Refused, Unavailable, OSError: retry later
            retry_at[key] = now() + RENEW_RETRY
            outcomes[key] = "failed"
            print("ledger: credential renewal for %s attempt %s failed: %s" % (
                item["task"], item["attempt"], type(error).__name__), file=sys.stderr)
    return outcomes


def public(item):
    return {key: item[key] for key in ("task", "attempt", "route")}


def inbox_contract():
    """The worker-side inbox.py beside this file, as tasks.py loads it."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().with_name("inbox.py")
    spec = importlib.util.spec_from_file_location("cos_inbox", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inbox_kind(store, name, item, box):
    """The kind of a message `tasks.py inbox` would list (its inbox_item checks), else None."""
    if not box.NAME.fullmatch(name) or int(name.split("-", 1)[0]) != item["count"]:
        return None
    data = store.read_inbox_file(item["task"], name, box.FILE_LIMIT)
    if data is None or len(data) > box.FILE_LIMIT:
        return None
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or set(body) != box.KEYS or body["kind"] not in box.KINDS:
        return None
    if type(body["attempt"]) is not int or not all(
            isinstance(body[key], str) for key in ("task_id", "nonce", "kind", "text", "at")):
        return None
    if any(body[key] is not None and not isinstance(body[key], str) for key in ("on", "step")):
        return None
    if body["task_id"] != item["task"] or body["attempt"] != item["count"]:
        return None
    if not item["nonce"] or body["nonce"] != item["nonce"]:
        return None
    if body["step"] is not None and not box.STEP.fullmatch(body["step"]):
        return None
    if not box.clean(body["text"], box.TEXT_LIMIT):
        return None
    return body["kind"]


def inbox_wake(store, item, seen, box):
    """Kind of the first unseen waking message, marking each message seen."""
    try:
        names = store.inbox_names(item["task"])
    except OSError:
        return None
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        kind = inbox_kind(store, name, item, box)
        if kind in WAKE_KINDS:
            return kind
    return None


def has_new_envelope(store, item):
    """Whether item has an envelope-<attempt>.json whose SHA-256 is not already received or invalidated."""
    name = "envelope-%s.json" % item["attempt"]
    if not store.has_artifact(item["task"], name):
        return False
    known = item.get("known_envelopes")
    if not known:
        return True
    root = getattr(store, "root", None)
    if root is None:
        return True
    try:
        digest = hashlib.sha256((root / item["task"] / name).read_bytes()).hexdigest()
    except OSError:
        return False
    return digest not in known


def file_wake(store, item, seen, box):
    """The wake text for item's envelope, else for its first unseen waking message, else None."""
    label = "%s attempt %s" % (item["task"], item["attempt"])
    if has_new_envelope(store, item):
        return "envelope " + label
    kind = inbox_wake(store, item, seen, box)
    return "%s from %s" % (kind, label) if kind else None


def has_new_file(store, item, seen):
    """Whether file_wake has anything to judge: a new envelope, or an inbox entry not yet in seen."""
    if has_new_envelope(store, item):
        return True
    try:
        return any(name not in seen for name in store.inbox_names(item["task"]))
    except OSError:
        return False


def check_files(store, items, seen_inbox, box):
    """The look between two ledger reads: (wake text or None, whether the ledger must be read now).

    items may be up to one interval old, and a message judged against an older attempt would be marked seen and
    lost. So a new file is judged only once its task.json, read now, still gives the same item."""
    for item in items:
        seen = seen_inbox.setdefault(item["task"], set())
        if not has_new_file(store, item, seen):
            continue
        if file_item(store, item["task"]) != item:
            return None, True
        wake = file_wake(store, item, seen, box)
        if wake:
            return wake, False
    return None, False


def terminal_condition(terminal):
    """'blocked', 'gone', 'ok', or None when hc cannot tell (no wake)."""
    import subprocess
    try:
        result = subprocess.run(["hc", "get", "--json", terminal], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=HC_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        info = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    if result.returncode:
        error = info.get("error")
        absent = result.returncode == 3 and isinstance(error, dict) and error.get("kind") == "not_found"
        return "gone" if absent else None
    state = info.get("state")
    if not isinstance(state, str):
        return None
    if state != "live":
        return "gone"
    status = info.get("status")
    return "blocked" if isinstance(status, dict) and status.get("state") == "blocked" else "ok"


def pr_event(store, owner):
    """(the count of reported events once this one is, its wake text) for the first PR window event not yet
    reported, else None.

    `store` may also be a ledger root path: test_pr_gate and other callers outside watch.py pass one."""
    if not isinstance(store, ledger_store.FileStore):
        store = ledger_store.open(store)
    try:
        lines = store.read_watcher_bytes(pr_events_name(owner)).splitlines()
    except OSError:
        return None
    seen = store.read_watcher(pr_seen_name(owner), 0)
    if type(seen) is not int or not 0 <= seen <= len(lines):
        seen = 0
    if seen >= len(lines):
        return None
    try:
        event = json.loads(lines[seen])
    except ValueError:
        event = None
    if not isinstance(event, dict):
        event = {}
    detail = event.get("reason") or str(event.get("sha") or "")[:12] or "?"
    return seen + 1, "pull request %s %s (%s; task %s)" % (event.get("action") or "event", event.get("url") or "?",
                                                           detail, event.get("task") or "?")


def report_pr_event(store, owner):
    """Print the wake line of the first PR window event not yet reported, and only then count it as reported.
    False when there is none; OSError when the line cannot be written, and then the event stays unreported."""
    event = pr_event(store, owner)
    if event is None:
        return False
    count, text = event
    print("wake: " + text, flush=True)
    store.write_watcher(pr_seen_name(owner), count)
    return True


def successor(store, owner):
    """The pid of the live watcher that took this owner's record over from this process, else None."""
    record = store.read_watcher(record_name(owner), None)
    pid = record.get("pid") if isinstance(record, dict) else None
    return pid if pid != os.getpid() and pid_alive(pid) else None


def sweep_once(owner):
    """Run the PR window sweep once for this wake: (the lines to print, whether it is still running).

    A daemon thread, not an alarm signal: the wait for it ends on time whatever the sweep is blocked in, and
    no `except` inside the sweep can swallow the timeout. Nothing it raises or prints reaches the wake lines;
    the texts are those of the separate process the sweep used to be."""
    import contextlib
    import io
    import threading
    lines = ["sweep: failed (exit 1)"]

    def work():
        nonlocal lines
        try:
            gate = pr_gate_module(pr_gate_path())
            lines = ["sweep: %s %s (%s)" % (action["action"], action["url"], action.get("reason") or
                                             str(action.get("sha") or "")[:12] or action.get("task"))
                     for action in gate.sweep(gate.Env(), owner)["actions"]]
        except BaseException:  # noqa: BLE001 - SystemExit included: the line above reports it
            pass

    thread = threading.Thread(target=work, name="cos-pr-sweep", daemon=True)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            thread.start()
        except RuntimeError as error:   # no thread to be had
            return ["sweep: failed (%s)" % type(error).__name__], False
        thread.join(SWEEP_TIMEOUT)
        if thread.is_alive():
            return ["sweep: failed (TimeoutExpired)"], True
    return lines, False


def run(args):
    import contextlib
    code = wait(args)
    if code is None:   # superseded: the sweep belongs to the watcher whose lines the controller reads
        return 0
    with contextlib.suppress(OSError):   # the wake line is out before anything the sweep may do to this process
        sys.stdout.flush()
    lines, running = sweep_once(args.owner)
    for line in lines:
        print(line)
    if running:   # leave as the timeout left the former process: without waiting for what the sweep waits for
        with contextlib.suppress(OSError):
            sys.stdout.flush()
        os._exit(code)
    return code


def wait(args):
    """Watch until something wakes the controller: 0 after the wake line, None once a newer watcher took over."""
    from datetime import datetime, timedelta, timezone
    import signal
    import time
    store = ledger_store.open(state_root())
    owner = args.owner
    items = watched_attempts(store, owner)
    if not items:
        print("wake: no live attempts for " + owner)
        return 0
    box = inbox_contract()
    record = record_name(owner)
    started = datetime.now(timezone.utc)
    pid = os.getpid()

    def remove_record():
        if store.read_watcher(record, {}).get("pid") == pid:
            store.remove_watcher(record)

    def superseded():
        newer = successor(store, owner) if written is not None else None
        if newer is not None:
            print("superseded: watcher %d now watches for %s" % (newer, owner))
        return newer is not None

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, terminate)
    deadline = time.monotonic() + args.max_seconds
    written = None
    seen_inbox = {}
    renew_retry = {}
    next_read = None   # None: items were read just now
    try:
        while True:
            if superseded():
                return None
            if next_read is not None:
                now = time.monotonic()
                if now < next_read and now < deadline:
                    if report_pr_event(store, owner):
                        return 0
                    wake, read_now = check_files(store, items, seen_inbox, box)
                    if wake:
                        print("wake: " + wake)
                        return 0
                    if not read_now:
                        time.sleep(max(0, min(FILE_CHECK, next_read - now, deadline - now)))
                        continue
                items = watched_attempts(store, owner)
            if not items:
                print("wake: no live attempts for " + owner)
                return 0
            renew_ledger_credentials(items, renew_retry)
            tasks = [public(item) for item in items]
            if tasks != written:
                if superseded():   # one that started during the ledger read above, which can take seconds
                    return None
                store.write_watcher(record, {"owner": owner, "pid": pid, "started_at": iso(started),
                                    "expires_at": iso(started + timedelta(seconds=args.max_seconds)),
                                    "tasks": tasks})
                written = tasks
            if report_pr_event(store, owner):
                return 0
            reported = store.read_watcher(seen_name(owner), [])
            reported = [r for r in reported if isinstance(r, dict)] if isinstance(reported, list) else []
            for item in items:
                seen = seen_inbox.setdefault(item["task"], set())
                if has_new_file(store, item, seen) and file_item(store, item["task"]) != item:
                    continue   # retried since items were read: check_files has the ledger read again within a second
                wake = file_wake(store, item, seen, box)
                if wake:
                    print("wake: " + wake)
                    return 0
                if item["route"] != "hc" or not item["terminal"]:
                    continue
                condition = terminal_condition(item["terminal"])
                key = {"task": item["task"], "attempt": item["attempt"], "terminal": item["terminal"]}
                if condition == "ok":
                    kept = [r for r in reported if {k: r.get(k) for k in key} != key]
                    if kept != reported:
                        store.write_watcher(seen_name(owner), kept)
                        reported = kept
                elif condition in ("blocked", "gone"):
                    entry = dict(key, condition=condition)
                    if entry not in reported:
                        print("wake: terminal %s is %s (%s attempt %s)" % (item["terminal"], condition,
                                                                           item["task"], item["attempt"]), flush=True)
                        store.write_watcher(seen_name(owner), reported + [entry])
                        return 0
            now = time.monotonic()
            if now >= deadline:
                print("wake: heartbeat after %d s" % args.max_seconds)
                return 0
            next_read = now + args.interval
            time.sleep(min(FILE_CHECK, args.interval, deadline - now))
    finally:
        remove_record()


def resolve_owner():
    import subprocess
    result = subprocess.run([sys.executable, str(caller_context()), "resolve"], capture_output=True,
                            text=True, stdin=subprocess.DEVNULL, timeout=CALLER_TIMEOUT)
    found = json.loads(result.stdout) if result.returncode == 0 else {}
    if isinstance(found, dict) and found.get("verified"):
        if found.get("owner"):
            return found["owner"]
        if found.get("socket") and found.get("pane_id"):
            return found["socket"] + "#" + found["pane_id"]
    raise ValueError("caller context is not verified")


def pid_alive(pid):
    if type(pid) is not int or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def armed(store, owner):
    from datetime import datetime, timezone
    record = store.read_watcher(record_name(owner), None)
    if not isinstance(record, dict) or record.get("owner") != owner:
        return False
    try:
        expires = datetime.fromisoformat(record["expires_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if expires.tzinfo is None or expires <= datetime.now(timezone.utc):
        return False
    return pid_alive(record.get("pid"))


def ledger_module():
    """tasks.py beside this file (its siblings placement.py, agy.py and quota.py importable)."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().with_name("tasks.py")
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    loaded = sys.modules.get("tasks")
    if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == path:
        return loaded
    spec = importlib.util.spec_from_file_location("cos_watch_tasks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def retirement(owner):
    """The `retirement` part of status for an hc owner, or None (non-hc owner or any error)."""
    try:
        tasks = ledger_module()
        parts = tasks.hc_owner(owner)
        if not parts:
            return None
        report = tasks.retirable(owner, parts[0])
    except Exception as error:  # noqa: BLE001 - status still reports the watch; the hook fails open
        print("retirement: %s: %s" % (type(error).__name__, str(error)[:200]), file=sys.stderr)
        return None
    rows = report["terminals"]

    def addresses(test):
        return [row["address"] for row in rows if test(row["class"])]

    return {"due": addresses(lambda kind: kind == "retire-now"),
            "finished": addresses(lambda kind: kind == "retire-finished"),
            "outside": addresses(lambda kind: kind == "retire-outside"),
            "outside_open": addresses(lambda kind: kind == "outside-open"),
            "orphan": addresses(lambda kind: kind == "orphan"),
            "blocked": addresses(lambda kind: kind.startswith("gate-blocked:")),
            "retire": [{"address": row["address"], "class": row["class"], "task_id": row["task_id"],
                        "task_state": row["task_state"], "command": row["next"]} for row in report["retire"]]}


def status(args):
    if args.retirement_only:
        owner = args.owner or resolve_owner()
        print(json.dumps({"owner": owner, "retirement": retirement(owner)}))
        return 0
    root = state_root()
    store = ledger_store.open(root)
    items = scan(store) if root.is_dir() else []
    if not args.owner and all(item["route"] == "agent" for item in items):
        # Nothing of any owner could need guarding: skip the owner resolution.
        print(json.dumps({"owner": None, "live": None, "unguarded": [], "armed": None}))
        return 0
    owner = args.owner or resolve_owner()
    live = [public(item) for item in items if item["owner"] == owner]
    unguarded = [item for item in live if item["route"] != "agent"]
    print(json.dumps({"owner": owner, "live": live, "unguarded": unguarded,
                      "armed": armed(store, owner), "retirement": retirement(owner)}))
    return 0


def positive(value):
    import argparse
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main(argv=None):
    import argparse
    import subprocess
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="Wait until a live worker needs the controller")
    run_parser.add_argument("--owner", required=True)
    run_parser.add_argument("--max-seconds", type=positive, default=3600)
    run_parser.add_argument("--interval", type=positive, default=30, help=argparse.SUPPRESS)
    status_parser = sub.add_parser("status", help="Read-only: live, unguarded and armed")
    status_parser.add_argument("--owner")
    status_parser.add_argument("--retirement-only", action="store_true",
                               help="Print only {owner, retirement}; skip the unguarded-attempt scan")
    args = parser.parse_args(argv)
    try:
        return run(args) if args.command == "run" else status(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, ValueError) else type(error).__name__}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

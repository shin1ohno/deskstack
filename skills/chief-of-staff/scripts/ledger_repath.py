#!/usr/bin/env python3
"""Rewrite the ledger's old place to its new one in the finished tasks, in the files and in the service.

The ledger moved from ~/.local/state/chief-of-staff to ~/.local/state/deskstack/ledger (ledger_move.py), and the old
place stayed as a link. The task records still name the old place, so the link cannot go. This tool rewrites each
task.json, and the kernel's `repath` command (ledger_core.plan_repath) makes the same change to the service's record.
Both places lead to the same directory meanwhile, so commands may run beside it, and a run may stop anywhere.

    --plan             read only the files: how many tasks are ready, live, or left alone, and why
    --apply            rewrite the tasks in a finished state (accepted, cancelled), one after the other
    --verify <run>     check a run: each task can go back to its first bytes, no digest changed, every rewritten path
                       leads to the file that the record proves. ledger_conservation.py --service compares the service
    --rollback <run>   give the tasks of a run their first bytes back, in the files and in the service

--limit N ends --apply or --rollback after N tasks. --apply takes the tasks that name both places first, then the
largest, so that a small first run meets the hard cases. --pace is the time between two reads of the service.

One task: read the file and the service's record, which must agree; keep a verified backup; then, under the ledger
lock, look at the file and the outbox again, save the file and queue the request. The request leaves after the lock is
free, in the outbox's order. A task the service lacks is sent whole (`mirror`). Left alone and reported are:
    diverged            the service holds another record than the file
    outbox              a request of the task is queued or parked. The kernel recognises a late snapshot only by a
                        state that the service held, so no write of the task may still be on its way (review of PR-1)
    too many items      the change needs more operations than one transaction may have
    saved since         (--rollback) another command saved the task after the run; the new place is real, so it may stay
    missing             the task's directory went away during the run, or (--rollback) after it
    another session, not in the save format, unreadable, backup damaged, refused by the kernel
Live tasks wait until they are finished: a command of several steps may be in the middle of one. The kernel does not
check that, only this tool does.

A run lives in <client state>/repath/<run>/: <task>.json, the bytes before the rewrite, and manifest.jsonl, one line per
step of a task. The next --apply or --rollback first finishes what a stopped run began. When another command saved the
task before the request of the rewrite was queued, the service parks that write. Once the parked request is removed,
the next run sends the rewrite and then the file as it is now. "unfinished" are the tasks that cannot be finished yet:
one with a parked request, one whose directory is gone, or one whose file does not go on from the rewrite. Look at the
parked requests (ledger_client.py status), remove them once the cause is gone, and run again. When the service refuses
a rewrite for good, remove its parked request and use --rollback: only the file has the change, so only the file goes
back (reported as "restored"). Never copy a backup over a task.json: the service would then refuse every later write of
the task.

It refuses to run unless both places are the same directory as the ledger in use, and while cos-ledger-import.timer or
its service is active: both write the import manifest, in which this tool replaces the digest of each task.json that it
rewrites. It asks the service first whether it knows `repath`. Once one task holds a repath event, never deploy an
older service: it cannot read that task.

Standard library only. Exit status: 0 done, 1 some tasks were left alone, unfinished or failed the check, 2 the run was
refused or stopped early (the report says why; run it again).
"""

import argparse
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ledger_client as client  # noqa: E402
import ledger_core  # noqa: E402
import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store  # noqa: E402
from item_store import MAX_OPERATIONS, validate_transaction  # noqa: E402
from ledger_export import REQUEST_SECONDS, ServiceTasks  # noqa: E402
from ledger_move import sync_directory  # noqa: E402

IMPORT_UNITS = ("cos-ledger-import.timer", "cos-ledger-import.service")
RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{4}")
HEX64 = re.compile(r"[0-9a-f]{64}")
PACE_SECONDS = 1.0
TRIES = 3            # readings of a task that other commands keep changing
FORWARD, REVERSE = "forward", "reverse"


class Refused(Exception):
    """The run may not start."""


class Stopped(Exception):
    """The run ends here; the next one goes on."""


class Left(Exception):
    """This task is left alone; the text is the reason in the report."""


def file_digest(data):
    return hashlib.sha256(data).hexdigest()


def refuse_unless_one_ledger(root, home):
    """Both places must lead to root: a rewritten path then leads to the file that the old one led to, and back."""
    for place in (home + model.REPATH_OLD, home + model.REPATH_NEW):
        try:
            same = os.path.samefile(place, root)
        except OSError:
            same = False
        if not same:
            raise Refused(f"{place} is not the same directory as the ledger {root} (ledger_move.py --check)")


def refuse_while_importing():
    for unit in IMPORT_UNITS:
        try:
            answer = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
        except FileNotFoundError:
            if sys.platform == "darwin":     # the import timer exists only on Linux hosts
                return
            raise Refused(f"systemctl is not there to tell whether {unit} is stopped") from None
        if answer.stdout.strip() not in ("inactive", "failed", "unknown"):
            raise Refused(f"{unit} is not known to be stopped ({answer.stdout.strip() or answer.stderr.strip()}); "
                          f"run: systemctl --user stop {unit}")


class Run:
    """One run's directory: the backups and the steps of each task's moves."""

    def __init__(self, folder):
        self.folder, self.id = folder, folder.name
        self.moves = {}      # task id -> its moves, each the line that began it with the last step in "step"
        self.manifest = folder / "manifest.jsonl"
        for line in self.manifest.read_text(encoding="utf-8").splitlines() if self.manifest.exists() else []:
            try:
                self._follow(json.loads(line))
            except ValueError:
                continue     # the torn line of a killed run: its step counts as not done

    def _follow(self, line):
        moves = self.moves.setdefault(line["task"], [])
        if line["step"] == "begun":
            moves.append(dict(line))
        elif line["step"] == "void":
            moves.pop()
        else:
            moves[-1]["step"] = line["step"]

    def note(self, step, move, **more):
        """Append one step to the manifest, on the disk before this returns."""
        line = {**move, "step": step} if step == "begun" else \
            {"step": step, "task": move["task"], "request_id": move["request_id"], **more}
        descriptor = os.open(self.manifest, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(descriptor, "ab") as stream:
            size = os.fstat(descriptor).st_size
            torn = size and os.pread(descriptor, 1, size - 1) != b"\n"
            stream.write(b"\n" * bool(torn) + json.dumps(line, separators=(",", ":")).encode("utf-8") + b"\n")
            stream.flush()
            os.fsync(descriptor)
        self._follow(line)

    def last(self, task_id):
        moves = self.moves.get(task_id)
        return moves[-1] if moves else None

    def unfinished(self):
        return [moves[-1] for moves in self.moves.values() if moves and moves[-1]["step"] != "done"]

    def backup(self, task_id):
        return self.folder / f"{task_id}.json"

    def back_up(self, task_id, raw):
        client.private_dir(self.folder)
        path = self.backup(task_id)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(descriptor)
        sync_directory(self.folder)
        if path.read_bytes() != raw:
            raise Stopped(f"the backup {path} does not read back as it was written")


def operations(command, items=()):
    """The operations the kernel would commit for command on a task with items. Raises what the kernel raises."""
    snapshot = ledger_core.Snapshot(items, partitions=["T#" + command["task_id"]])
    while True:
        try:
            return ledger_core.plan(ledger_core.Command(**command), snapshot, ledger_core.context()).ops
        except ledger_core.Missing as missing:
            snapshot.extra.update(dict.fromkeys(missing.keys))


def held_items(task, raw):
    """The items of a task as the service holds it, as far as a repath reads them."""
    events, _digest = ledger_import.task_events(task, raw)
    return [{"pk": "T#" + task["id"], "sk": "HEAD", **model.head_attrs(task, len(events))},
            *({"pk": "T#" + task["id"], "sk": model.event_key(task["id"], event["seq"])[1],
               "doc": model.event_doc(event)} for event in events)]


def repath_command(move):
    return {"type": "repath", "task_id": move["task"], "request_id": move["request_id"], "actor": move["owner"],
            "payload": {name: move[name] for name in ("home", "direction", "skip", "before_sha256", "after_sha256")}}


def request_for(move, target, known):
    """The outbox entry of a move: the repath, or the whole task (target, its new bytes) when the service lacks it."""
    if known:
        return {"v": 1, "function": "control", "op": "submit", "request_id": move["request_id"],
                "task_id": move["task"], "owner": move["owner"], "arguments": {"command": repath_command(move)}}
    entry = client.mirror_request(None, target, "repath")
    entry["request_id"] = entry["arguments"]["command"]["request_id"] = move["request_id"]
    return entry


class Tool:
    def __init__(self, pace=PACE_SECONDS):
        self.config = client.read_config()
        self.root = ledger_store.default_root()
        if self.config.get("backend") != "dual" or client.ledger_root(self.config) != self.root:
            raise Refused(f"the client config does not mirror {self.root} (backend dual, this ledger_root)")
        self.pace, self.home = pace, str(Path.home())
        self.store = ledger_store.open(self.root)
        state = client.state_dir()
        self.folder = state / "repath"
        self.outbox = client.Outbox(state / "outbox")
        self.breaker = client.Breaker(state / "breaker.json")
        self.knows_repath = False
        self.legacy_session = client.site_module().value("legacy_session")
        self.lock_ms, self.service_ms = [], []

    @functools.cached_property
    def service(self):
        return ServiceTasks(client.open_remote(self.config), self.pace)

    @functools.cached_property
    def imports(self):
        return ledger_import.Manifest(client.state_dir() / "import-manifest.json", self.config["urls"]["control"])

    @functools.cached_property
    def runs(self):
        names = sorted(os.listdir(self.folder)) if self.folder.is_dir() else []
        return {name: Run(self.folder / name) for name in names if RUN_ID.fullmatch(name)}

    def run_named(self, name):
        if name not in self.runs:
            raise Refused(f"there is no run {name} in {self.folder}")
        return self.runs[name]

    # --- one task, without the service ---

    def read(self, task_id):
        """The bytes of the task.json, or None when the task is gone."""
        try:
            return self.store.read_task_bytes(task_id)
        except FileNotFoundError:
            return None

    def forward(self, task_id, raw):
        """(move, new bytes) of the rewrite of one task, None when it names no old place, or Left."""
        try:
            task = json.loads(raw)
            rewritten, inverse = model.repath_task(task, self.home, FORWARD)
            if rewritten == task:
                return None
            if task["id"] != task_id or model.render_task(task) != raw:
                raise Left("not in the save format")
        except (ValueError, KeyError, TypeError):
            raise Left("unreadable") from None
        if task.get("state") not in model.TERMINAL:
            raise Left("live")
        return self._checked(task, raw, rewritten, FORWARD, [], inverse)

    def reverse(self, run, task_id, raw):
        """The same for the way back: the first bytes come from the backup."""
        done = run.last(task_id)
        if file_digest(raw) != done["to_file"]:
            raise Left("saved since")
        first = run.backup(task_id).read_bytes()
        if file_digest(first) != done["from_file"]:
            raise Left("backup damaged")
        return self._checked(json.loads(raw), raw, json.loads(first), REVERSE, done["inverse_skip"], done["skip"])

    def _checked(self, task, raw, result, direction, skip, inverse):
        owner = task.get("owner")
        if isinstance(owner, str) and (model.controller_session(owner) or self.legacy_session) != \
                self.config.get("session_name"):
            raise Left("another session")
        if self.queued(task["id"]):
            raise Left("outbox")
        target = model.render_task(result)
        move = {"task": task["id"], "owner": owner, "direction": direction, "home": self.home, "skip": skip,
                "inverse_skip": inverse, "before_sha256": model.task_digest(task),
                "after_sha256": model.task_digest(result), "from_file": file_digest(raw),
                "to_file": file_digest(target), "request_id": client.new_request_id("repath")}
        self._fits(repath_command(move), held_items(task, raw))
        return move, target

    @staticmethod
    def _fits(command, items=()):
        """Left when the service would refuse the command: its request would be parked and stop every later run."""
        try:
            ops = operations(command, items)
            if len(ops) > MAX_OPERATIONS:
                raise Left("too many items")
            validate_transaction(ops)
        except model.LedgerError as error:
            raise Left(f"refused by the kernel: {error}") from None

    def requests(self):
        """("queued" or "parked", entry) for each file in the outbox; entry is None when it cannot be read."""
        for where, folder, names in (("queued", self.outbox.dir, self.outbox.names()),
                                     ("parked", self.outbox.parked_dir, self.outbox.parked())):
            for name in names:
                entry = client.read_json(folder / name)
                if entry is not None or (folder / name).exists():      # else it was sent since the listing
                    yield where, entry if isinstance(entry, dict) else None

    def queued(self, task_id):
        """Whether a request of the task, or one that cannot be read, is queued or parked."""
        return any(entry is None or entry.get("task_id") == task_id for _where, entry in self.requests())

    def request(self, request_id):
        """(where, entry) of the request, or (None, None) when it has left the outbox."""
        return next(((where, entry) for where, entry in self.requests()
                     if entry and entry.get("request_id") == request_id), (None, None))

    def survey(self):
        """What --apply would do, from the files alone."""
        found = {"ready": [], "live": 0, "clean": 0, "left": {}, "kept": 0}
        order = {}
        for task_id in sorted(ledger_store.task_dir_names(self.root)):
            raw = self.read(task_id)
            if raw is None:
                continue      # it went away since the listing
            try:
                prepared = self.forward(task_id, raw)
            except Left as left:
                if str(left) == "live":
                    found["live"] += 1
                else:
                    found["left"].setdefault(str(left), []).append(task_id)
                continue
            found["kept"] += (prepared[1] if prepared else raw).count(model.REPATH_OLD.encode())
            if prepared is None:
                found["clean"] += 1
            else:
                order[task_id] = (not prepared[0]["inverse_skip"], -len(raw), task_id)
        found["ready"] = sorted(order, key=order.get)
        return found

    # --- one task, with the service ---

    def require_repath(self, task_ids):
        """Refused unless the service knows `repath`: a repath of a task to itself, which writes nothing. An answer
        about the task (it lacks it, or holds another state) comes from a kernel that knows the command too. Asked
        once, of the first of task_ids that is still there."""
        if self.knows_repath:
            return
        raw = next((raw for task_id in task_ids if (raw := self.read(task_id)) is not None), None)
        if raw is None:
            return
        task = json.loads(raw)
        digest = model.task_digest(task)
        move = {"task": task["id"], "owner": task["owner"], "home": self.home, "direction": FORWARD, "skip": [],
                "before_sha256": digest, "after_sha256": digest, "request_id": client.new_request_id("repath")}
        try:
            self.service.remote.submit(repath_command(move), time.monotonic() + REQUEST_SECONDS)
        except model.Conflict:
            pass
        except model.Rejected as error:
            if "unknown task" not in str(error):
                raise Refused(f"the service does not take a repath: {error}") from None
        self.knows_repath = True

    def carry(self, run, task_id, prepare):
        """Move one task: prepare(task id, bytes) gives the move. False when there is nothing to do; Left, Stopped."""
        for _try in range(TRIES):
            raw = self.read(task_id)
            if raw is None:
                raise Left("missing")
            prepared = prepare(task_id, raw)
            if prepared is None:
                return False
            move, target = prepared
            held = self.service.task(task_id)
            if held is None and move["direction"] == REVERSE or \
                    held is not None and model.task_digest(held) != move["before_sha256"]:
                continue      # a command may have saved the task between the two readings
            entry = request_for(move, target, held is not None)
            if held is None:
                self._fits(entry["arguments"]["command"])
            if not self.breaker.allows():
                raise Stopped("the client's breaker is open after a failed request; run again in a minute")
            if move["direction"] == FORWARD:
                run.back_up(task_id, raw)
            with self.store.lock():
                started = time.monotonic()
                if self.read(task_id) != raw:
                    continue
                if self.queued(task_id):
                    raise Left("outbox")
                run.note("begun", move, at=time.time())
                self.store.save_task(json.loads(target))
                self.outbox.put(entry)
                self.lock_ms.append((time.monotonic() - started) * 1000)
            self.deliver(run, move)
            return True
        raise Left("diverged")

    def send(self, run, move, *later):
        """Send what the outbox holds, in its order. Stopped when the request of the move, or one of the request IDs
        in later, stays or is parked. Returns whether another request was parked."""
        parked = set(self.outbox.parked())
        started = time.monotonic()
        summary = client.drain(self.outbox, self.service.remote, self.breaker, blocking=True)
        took = (time.monotonic() - started) * 1000
        for request_id in (move["request_id"], *later):
            where, entry = self.request(request_id)
            if where == "queued":
                raise Stopped(f"a request of {move['task']} is still queued: {summary['stopped']}")
            if where == "parked":
                if request_id == move["request_id"]:
                    run.note("refused", move, why=entry.get("parked"))
                raise Stopped(f"a request of {move['task']} was parked: {entry.get('parked')}")
        self.service_ms.append(took)
        return bool(set(self.outbox.parked()) - parked)

    def deliver(self, run, move, *later):
        """Send the requests of a move and settle it."""
        others = self.send(run, move, *later)
        self.settle(run, move)
        if others:
            raise Stopped("a request of another task was parked")

    def settle(self, run, move):
        """The service has the change: the import manifest names the new bytes, and the move is done."""
        if self.imports.imported.get(move["task"]) == move["from_file"]:
            self.imports.record_imported(move["task"], move["to_file"])
        run.note("done", move)

    def finish(self, run, move):
        """Finish a move that a stopped run began; False when it cannot be. The file and the service tell how far it
        came: the file is saved before the request is queued, and the request leaves the outbox once it is applied."""
        task_id = move["task"]
        where, _entry = self.request(move["request_id"])
        if where == "parked":
            return False
        if where == "queued" and self.send(run, move):
            raise Stopped("a request of another task was parked")
        raw = self.read(task_id)
        if raw is None:
            return False
        held = self.service.task(task_id)
        state = held and model.task_digest(held)
        if file_digest(raw) == move["from_file"] and state in (None, move["before_sha256"]):
            run.note("void", move)      # nothing was saved
            return True
        if state == model.task_digest(json.loads(raw)):
            self.settle(run, move)
            return True
        try:
            entries = self.missing_requests(move, raw, held, state)
        except Left:
            return False
        with self.store.lock():
            if self.read(task_id) != raw or self.queued(task_id):
                return False
            for entry in entries:
                self.outbox.put(entry)
        self.deliver(run, move, *(entry["request_id"] for entry in entries))
        return True

    def missing_requests(self, move, raw, held, state):
        """What the service (held, with the digest state) lacks of a file that has the change: the repath, and the
        writes that other commands made after it. Left when the file does not go on from the change."""
        if held is None:
            entry = request_for(move, raw, False)
            self._fits(entry["arguments"]["command"])
            return [entry]
        entries, changed = [], held
        if state == move["before_sha256"]:
            entries.append(request_for(move, raw, True))
            changed, _inverse = model.repath_task(held, move["home"], move["direction"], move["skip"])
        if model.task_digest(changed) != move["after_sha256"]:
            raise Left("diverged")
        target = model.render_task(changed)
        if target != raw:
            entries.append(client.mirror_request(target, raw, "repath"))
            self._fits(entries[-1]["arguments"]["command"], held_items(changed, target))
        return entries

    def restore(self, run, move):
        """--rollback of a rewrite that the service refused: only the file has it, so only the file goes back. False
        when that is not so, or while a request of the task may still reach the service."""
        task_id = move["task"]
        raw = self.read(task_id)
        if raw is None or file_digest(raw) != move["to_file"]:
            return False
        held = self.service.task(task_id)
        first = run.backup(task_id).read_bytes()
        if held is not None and model.task_digest(held) != move["before_sha256"] or \
                file_digest(first) != move["from_file"]:
            return False
        with self.store.lock():
            if self.read(task_id) != raw or self.queued(task_id):
                return False
            self.store.save_task(json.loads(first))
        run.note("void", move)
        return True

    # --- runs ---

    def change(self, act, limit, back=None):
        """--apply and --rollback (of the run back): finish what earlier runs began, then move the tasks of act, up to
        limit. act() gives (run, prepare, task ids, more of the report); it is asked last, because finishing changes
        the answer. The refused rewrites of the run back are restored first, which needs no repath."""
        refuse_unless_one_ledger(self.root, self.home)
        refuse_while_importing()
        with client.directory_lock(self.folder, blocking=False) as alone:
            if not alone:
                raise Refused("another run of this tool is going on")
            began = [(earlier, move) for earlier in self.runs.values() for move in earlier.unfinished()]
            report = {"run": None, "moved": 0, "finished": [], "unfinished": [], "left": {}, "stopped": None}
            if back:
                report["restored"] = []
            try:
                for earlier, move in list(began) if back else ():
                    if earlier is back and (move["direction"], move["step"]) == (FORWARD, "refused") and \
                            self.restore(earlier, move):
                        report["restored"].append(move["task"])
                        began.remove((earlier, move))
                self.require_repath([move["task"] for _run, move in began])
                for earlier, move in began:
                    report["finished" if self.finish(earlier, move) else "unfinished"].append(move["task"])
                run, prepare, tasks, more = act()
                report.update(run=run.id, **more)
                self.require_repath(tasks)
                for task_id in tasks:
                    if limit is not None and report["moved"] >= limit:
                        break
                    refuse_while_importing()
                    try:
                        report["moved"] += self.carry(run, task_id, prepare)
                    except Left as left:
                        report["left"].setdefault(str(left), []).append(task_id)
            except (Stopped, model.LedgerError, client.Forbidden, OSError) as error:
                report["stopped"] = str(error)
            except Refused as error:
                if not any(report.get(done) for done in ("moved", "finished", "restored")):
                    raise
                report["stopped"] = str(error)
        report.update(lock_ms=spread(self.lock_ms), service_ms=spread(self.service_ms))
        return report

    def apply(self, limit):
        def act():
            found = self.survey()
            name = time.strftime("%Y%m%dT%H%M%SZ-", time.gmtime()) + secrets.token_hex(2)
            return Run(self.folder / name), self.forward, found.pop("ready"), found
        return self.change(act, limit)

    def rollback(self, name, limit):
        run = self.run_named(name)

        def act():
            tasks = [task_id for task_id in run.moves
                     if (move := run.last(task_id)) and (move["direction"], move["step"]) == (FORWARD, "done")]
            return run, functools.partial(self.reverse, run), tasks, {}
        return self.change(act, limit, run)

    def plan(self):
        found = self.survey()
        unfinished = [move["task"] for run in self.runs.values() for move in run.unfinished()]
        return {**found, "ready": len(found["ready"]), "first": found["ready"][:5], "unfinished": unfinished}

    def verify(self, name):
        run = self.run_named(name)
        report = {"run": name, "tasks": 0, "failed": {}, "saved_since": [], "restored": 0, "proven_files": 0}
        for task_id in run.moves:
            move = run.last(task_id)
            if move is None:
                continue
            report["tasks"] += 1
            problems = self._verified(run, task_id, move, report)
            if problems:
                report["failed"][task_id] = problems
        found = self.survey()
        report["remaining"] = {"finished": len(found["ready"]) + sum(map(len, found["left"].values())),
                               "live": found["live"]}
        report["kept"] = found["kept"]
        return report

    def _verified(self, run, task_id, move, report):
        if move["step"] != "done":
            return [f"unfinished: {move['step']}"]
        first, raw = run.backup(task_id).read_bytes(), self.read(task_id)
        if raw is None:
            return ["the task is gone"]
        back = move["direction"] == REVERSE
        if file_digest(first) != move["to_file" if back else "from_file"]:
            return ["the backup is not the task before the run"]
        if file_digest(raw) != move["to_file"]:
            report["saved_since"].append(task_id)
            return []
        if back:
            report["restored"] += 1
            return []
        before, after, problems = json.loads(first), json.loads(raw), []
        if model.render_task(model.repath_task(after, move["home"], REVERSE, move["inverse_skip"])[0]) != first:
            problems.append("the way back does not give the first bytes")
        if model.repath_task(after, move["home"], FORWARD, move["skip"])[0] != after:
            problems.append("it still names the old place")
        if HEX64.findall(first.decode("utf-8")) != HEX64.findall(raw.decode("utf-8")):
            problems.append("a digest in the record changed")
        proven, astray = proven_files(before, after)
        report["proven_files"] += proven
        return problems + [f"not the file that the record proves: {path}" for path in astray]


def objects(value):
    """Every JSON object inside value, in document order."""
    if isinstance(value, dict):
        yield value
    for item in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from objects(item)


def digest_of_file(path):
    try:
        if not os.path.isfile(path):
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()
    except (OSError, ValueError):
        return None


def proven_files(before, after):
    """(how many rewritten paths led to a file whose sha256 stands beside the path, those that no longer do)."""
    proven, astray = 0, []
    for old, new in zip(objects(before), objects(after)):
        digests = {value for value in old.values() if isinstance(value, str) and HEX64.fullmatch(value)}
        for key, path in old.items() if digests else ():
            if isinstance(path, str) and path.startswith("/") and path != new[key] and digest_of_file(path) in digests:
                proven += 1
                if digest_of_file(new[key]) not in digests:
                    astray.append(new[key])
    return proven, astray


def spread(values):
    """{"count", "median", "p95", "max"} of milliseconds, or None when there are none."""
    if not values:
        return None
    ordered = sorted(values)
    at = {"median": 0.5, "p95": 0.95, "max": 1.0}
    return {"count": len(ordered),
            **{name: round(ordered[math.ceil(part * len(ordered)) - 1], 1) for name, part in at.items()}}


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = cli.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", action="store_true", help="count the tasks; writes and sends nothing")
    action.add_argument("--apply", action="store_true", help="rewrite the finished tasks")
    action.add_argument("--verify", metavar="RUN", help="check the tasks of a run")
    action.add_argument("--rollback", metavar="RUN", help="give the tasks of a run their first bytes back")
    cli.add_argument("--limit", type=int, help="--apply, --rollback: end after this many tasks")
    cli.add_argument("--pace", type=float, default=PACE_SECONDS,
                     help="--apply, --rollback: seconds between two reads of the service (default %(default)s)")
    args = cli.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        cli.error("--limit is at least 1")
    try:
        tool = Tool(args.pace)
        report = tool.plan() if args.plan else tool.verify(args.verify) if args.verify else \
            tool.apply(args.limit) if args.apply else tool.rollback(args.rollback, args.limit)
    except (Refused, model.LedgerError, client.Forbidden, ValueError, OSError) as error:
        print("ledger_repath.py: refused: " + " ".join(str(error).split()), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1, ensure_ascii=False))
    if report.get("stopped"):
        return 2
    return 0 if args.plan else int(any(report.get(name) for name in ("left", "unfinished", "failed")))


if __name__ == "__main__":
    sys.exit(main())

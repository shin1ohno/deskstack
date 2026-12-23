#!/usr/bin/env python3
"""The store of a ledger whose service is authoritative for the task record (M9 plan d6f96c738c684dad sections 2, 3).

ledger_store.open() returns a RemoteStore when the client config selects backend "remote", which only the in-process
test transport may do until the authority flip. The task record comes from the service and goes to it first; task.json
is the export of it that workers, hooks and brief.py read. Everything else of the ledger (locks, artifacts, inboxes,
journal, named records, watchers, lineage) stays with the files: RemoteStore inherits it from FileStore.

Which method answers from where:
- read_task, iter_tasks, owner_tasks and live_tasks answer from the service, proven current, or raise. They never turn
  to a file, so a decision may rest on them.
- view is for a display only. When the service cannot answer, it returns the exports and says so (stale, reason).
- The methods named after the file layout (task_path, task_names, task_dirs, has_task, read_task_bytes,
  read_task_text) are FileStore's and see the exports. watch.py reads them inside hooks, where nothing may wait for a
  network. They can be behind the service and must not decide anything.

How a record is proven current. Every task has a seq that each commit raises by one; the service reads are strongly
consistent.
- One record (read_task) is read from the service, never from the cache. Its seq travels with it (Record.base) and
  is the expected_seq of the save, so a write in between is a conflict. A save that changes nothing has nothing to
  commit and reads the seq again instead.
- One owner's live tasks (live_tasks): the owner's index rows name every such task and its seq. A cached record is
  served only at the row's seq.
- Every task (iter_tasks): the change feed, which the service writes in the transaction of each commit, names every
  task committed since the cached cursor. A cached record is served only when its seq has reached the last one named.
  The first read, and one whose cursor is older than the feed keeps (2 days), takes the cursor first and lists the ids
  then: the other way round, a task created in between would be in neither. The feed re-reads an overlap of 60 s, so
  this holds while a commit takes less than that and the clocks of the functions agree within 50 s.
- A seq below one already seen, or no task where there was one, means that the service lost writes (a restored table,
  or another one behind the same name). That is an error, "seq_regressed", and stays one. What was seen is in
  <state>/record-cache/seqs-<service>.json: the highest seq of each task that any read or save with this client state
  has met. It is read before the service is asked, so that a write in between cannot look like a loss. A full read
  notices a loss on the tasks it has to fetch and, when its cursor is too old, on every id. An owner's list notices it
  on the tasks that the rows name; a task missing from the rows looks like a finished one.

The records are in <state>/record-cache/cache.jsonl, a ledger_client.CacheFile of {"seq", "sha256", "task"} entries;
one without a task is only known to have reached its seq. It is read before the service is asked and replaced whole
afterwards, without a lock: each file is consistent in itself, so the last writer wins and costs the others a fetch.
The seqs have a file of their own because every read and save needs them, and the records take megabytes.

task.json only moves forward. An export is written under the lock of the seqs file, and only when no higher seq of the
task was seen. An export whose history the service's record does not continue is never replaced, also when the client
state knows no seq: it holds lines that the service has lost.

A save commits to the service and then exports. What a stop leaves behind:
- before the commit: nothing. After it, before the answer: the request is resent with its request_id and gets the
  first answer. After the process is gone, or before the export: the service is ahead of task.json, and the next
  command that reads the task under the ledger lock writes the export again.
- The lease a save needs is kept in <state>/leases/, per controller and holder. The claim is written down before it
  is sent, so the next process resends the same one. A claim that the service refuses leaves the file as it was. Only a
  lease that nobody ever held is claimed unasked; a superseded controller gets "lease_superseded" until somebody calls
  claim_lease.

Standard library only. ledger_client is imported here, so a files host never loads it through the seam.
"""

import collections
import contextlib
import hashlib
import json
import os
from pathlib import Path
import time

import ledger_client as client
import ledger_model as model
import ledger_store

RECORD_SECONDS = 5.0    # the read before a write; 125 events took 520 ms
SAVE_SECONDS = 5.0      # a save or a claim with its resends
LIST_SECONDS = 10.0     # one owner's live tasks
FULL_SECONDS = 60.0     # every task; what was fetched is kept, so the next read goes on from there
VIEW_SECONDS = 2.0      # a display turns to the exports after this
TRIES = 3               # requests per question while the failure may pass
PAUSE = 0.1             # seconds between them
PASSING = frozenset({"network", "busy", "throttled"})
CACHE_DIR = "record-cache"
SOURCE = "ledger-store"  # a save's source when the caller names no tasks.py command

Held = collections.namedtuple("Held", "seq sha256 task")            # a record as the service holds it
View = collections.namedtuple("View", "tasks stale reason")         # what a display gets


class ServiceUnavailable(OSError):
    """The service gave no answer. kind is ledger_model.Unavailable's. Whether a save was committed is then unknown."""

    def __init__(self, kind, detail):
        super().__init__(f"ledger service unavailable: {detail}")
        self.kind = kind


class ServiceFailed(ValueError):
    """The service failed on this very request (HTTP 500), as on a task whose events it cannot replay."""

    kind = "internal"


class ServiceConflict(ValueError):
    """Somebody else was first. reason: conflict or save_diverged (the task), lease_superseded (the lease);
    current_seq is the seq, or the epoch, that the service is at."""

    def __init__(self, reason, current_seq):
        super().__init__(f"{reason}: the ledger service is at {current_seq}")
        self.reason, self.current_seq = reason, current_seq


class SeqRegressed(ValueError):
    """The service is behind a record it has served before, or behind an export."""

    def __init__(self, finding, remedy):
        super().__init__(f"seq_regressed: {finding}. Was the table of the ledger service restored or replaced? "
                         f"{remedy} once that is settled")


class Record(dict):
    """A task record that remembers what it was read as: base is the Held it was copied from."""

    base = None


@contextlib.contextmanager
def service_errors():
    """The client's closed error set as what FileStore's callers handle: ValueError for a refusal, else OSError."""
    try:
        yield
    except model.Conflict as error:
        raise ServiceConflict(error.reason, error.current_seq) from None
    except (model.Rejected, client.Forbidden) as error:
        raise ValueError(str(error)) from None
    except client.InternalError as error:
        raise ServiceFailed(str(error)) from None
    except model.Unavailable as error:
        raise ServiceUnavailable(error.kind, str(error)) from None


def plain(task):
    """A copy of task as JSON reads it back."""
    return json.loads(json.dumps(task, ensure_ascii=False))


def handed_out(held):
    record = Record(plain(held.task))
    record.base = held
    return record


def is_live(task):
    """Whether the owner's index has a row for the task (ledger_model.owned_index)."""
    return task.get("state") not in model.TERMINAL or bool(task.get("report_pending", True))


class RemoteStore(ledger_store.FileStore):
    """FileStore with the service's task records."""

    backend = "remote"

    def __init__(self, root, config, *, state=None, remote_factory=None, clock=time.monotonic, sleep=time.sleep):
        super().__init__(root)
        if self.root.resolve() == Path(ledger_store.DEFAULT_ROOT).expanduser().resolve():
            raise ledger_store.ConfigError(f"backend \"remote\" does not open the default ledger {self.root}: no "
                                           "host's ledger service is authoritative yet; name another \"ledger_root\"")
        self.config = config
        self.identity = client.service_identity(config)
        self.state = state if state is not None else client.state_dir()
        self.cache_file = self.state / CACHE_DIR / client.CACHE_FILE
        self.seqs_file = self.cache_file.with_name(f"seqs-{self.identity}.json")
        self.clock, self.sleep = clock, sleep
        self._remote_factory = remote_factory or (lambda: client.open_remote(config))
        self._remote = None
        self._locked = False
        # task id -> the Held of its first read since its last save here: what a plain dict is saved on. The first, not
        # the last: a dict in hand from an earlier read then conflicts instead of undoing what was written in between.
        self._bases = {}
        self._seqs = {}   # task id -> the highest seq seen, as far as this process has read or met it

    @property
    def remote(self):
        if self._remote is None:
            with service_errors():
                self._remote = self._remote_factory()
        return self._remote

    def _ask(self, request, deadline, patience=None):
        """request(deadline of this try), sent again after a failure that may pass. Every request made here may be
        repeated: it reads, or its request_id makes a resend the same request. patience: seconds one try may take."""
        for left in reversed(range(TRIES)):
            ends = deadline if patience is None else min(deadline, self.clock() + patience)
            try:
                return request(ends)
            except client.InternalError:
                raise
            except model.Unavailable as error:
                if not left or error.kind not in PASSING or self.clock() + PAUSE >= deadline:
                    raise
            self.sleep(PAUSE)

    # --- one record --------------------------------------------------------------------

    @contextlib.contextmanager
    def lock(self):
        with super().lock():
            self._locked = True
            try:
                yield
            finally:
                self._locked = False

    def _fetch(self, task_id, deadline):
        """The Held record of task_id; None when the service does not know the task."""
        try:
            answer = self._ask(lambda ends: self.remote.record(task_id, deadline=ends), deadline)
        except model.Rejected as error:
            if "unknown task" in str(error):
                return None
            raise
        held = Held(answer["seq"], answer["sha256"], answer["task"])
        if held.task.get("id") != task_id or model.task_digest(held.task) != held.sha256:
            raise model.Unavailable("network", f"the record of {task_id} does not match its digest")
        return held

    def read_task(self, task_id):
        """The task as the service holds it now. Under the ledger lock, an export that differs is written again."""
        self.task_path(task_id)   # refuses what is no task ID
        with service_errors():
            held = self._proven(task_id, self.clock() + RECORD_SECONDS)
        if held is None:
            raise FileNotFoundError(f"the ledger service has no task {task_id}")
        self._bases.setdefault(task_id, held)
        if self._locked:
            self._repair(held)
        return handed_out(held)

    def _proven(self, task_id, deadline):
        """_fetch, refused when the service is behind what was seen of the task."""
        known = self._known_seqs().get(task_id, 0)
        held = self._fetch(task_id, deadline)
        if (held.seq if held is not None else 0) < known:
            raise self._regressed(task_id, held, known)
        if held is not None:
            self._remember({task_id: held.seq})
        return held

    def _regressed(self, task_id, held, known):
        found = f"at seq {held.seq}" if held is not None else "no longer"
        return SeqRegressed(f"the ledger service has task {task_id} {found}, but served seq {known} before",
                            f"Remove {self.cache_file.parent}")

    # --- the export --------------------------------------------------------------------

    def _repair(self, held):
        try:
            current = self.read_task_bytes(held.task["id"])
        except OSError:
            current = None
        if current != model.render_task(held.task):
            self._export(held.task, held.seq)

    def _export(self, task, seq):
        """Write task.json, the record at seq, unless a later one was seen: whoever saw it exports that."""
        with self._seqs_lock():
            if seq < self._stored_seqs().get(task["id"], 0):
                return
            if self._has_lost_lines(task["id"], task):
                raise self._lost_lines(task["id"])
            self._store_seqs({task["id"]: seq})
            super().save_task(task)

    def _has_lost_lines(self, task_id, task):
        """Whether the export of task_id has history that task, the service's record or {}, does not continue."""
        try:
            exported = json.loads(self.read_task_bytes(task_id))
        except (OSError, ValueError):
            return False
        lines = exported.get("history") if isinstance(exported, dict) else None
        return isinstance(lines, list) and lines != (task.get("history") or [])[:len(lines)]

    def _lost_lines(self, task_id):
        export = self.task_path(task_id)
        return SeqRegressed(f"{export} has history that the ledger service lacks", f"Move {export} away")

    # --- the save ----------------------------------------------------------------------

    def save_task(self, task, command=None, holder=None):
        """Commit task on the state it was read at, then export it. A record from read_task carries that state; a plain
        dict is saved on this process's first read of the task since its last save, or as a new task.

        command: the tasks.py command, for the event log. holder: who holds the lease of the task's owner; by default
        the owner."""
        task_id = task["id"]
        self.task_path(task_id)
        after = plain(task)
        base = getattr(task, "base", None) or self._bases.get(task_id)
        before = base.task if base is not None else {}
        sha256 = model.task_digest(after)
        deadline = self.clock() + SAVE_SECONDS
        seq = base.seq if base is not None else 0
        unchanged, lost = base is not None and sha256 == base.sha256, self._has_lost_lines(task_id, before)
        if unchanged or lost or seq < self._known_seqs().get(task_id, 0):
            with service_errors():
                self._confirm(task_id, base, deadline)   # raises when a later seq was seen: a conflict or a loss
            if lost:
                raise self._lost_lines(task_id)
            self._export(before, base.seq)   # nothing to commit; its key order is the service's
            return
        actor = (before or after).get("owner") or ""
        with service_errors():
            payload, _whole = client.files_write(before, after, command or SOURCE)
            epoch = self._lease(actor, holder or actor, deadline)
            request_id = client.new_request_id("m9")
            answer = self._ask(lambda ends: self.remote.save(
                task_id, request_id=request_id, actor=actor, lease_epoch=epoch,
                expected_seq=seq, payload=payload, deadline=ends),
                deadline, client.TIMEOUT)
        held = self._bases[task_id] = Held(answer["seq"], sha256, after)
        if isinstance(task, Record):
            task.base = held
        self._export(after, held.seq)

    def _confirm(self, task_id, base, deadline):
        """Conflict unless the service still holds the task as base, the state that a save starts from."""
        held = self._proven(task_id, deadline)
        seq = held.seq if held is not None else 0
        if seq != (base.seq if base is not None else 0):
            raise model.Conflict(seq)
        if held is not None and held.sha256 != base.sha256:
            raise model.Conflict(seq, "save_diverged")

    # --- skills records ------------------------------------------------------------------

    def skills_record(self, controller, record):
        """Store one received attempt's skills record (ledger_core.LocalLedger.skills_record) in the service. ValueError
        when the client config or this host does not send skills records, or when the record is refused. One receive
        time with two bodies is a ServiceConflict, which a resend cannot change."""
        from ledger_core import Posted
        refusal = client.skills_record_refusal(self.config)
        if refusal is not None:
            raise ValueError(refusal)
        with service_errors():
            model.skills_record_item(record)
            answer = self._ask(lambda ends: self.remote.skills_record(controller, record, deadline=ends),
                               self.clock() + SAVE_SECONDS, client.TIMEOUT)
        return Posted(tuple(answer["key"]), existing=answer["existing"], applied=answer["applied"])

    # --- the highest seqs seen -----------------------------------------------------------

    @contextlib.contextmanager
    def _seqs_lock(self):
        """For a writer of the seqs file, and of an export, whose seq it must not fall behind."""
        client.private_dir(self.state)
        try:
            client.plain_private_dir(self.seqs_file.parent)
        except client.ReadFallback as error:
            raise OSError(str(error)) from None
        with client.directory_lock(self.seqs_file.parent, blocking=True):
            yield

    def _seqs_on_file(self):
        """{task id: seq} of the seqs file; None when it is absent or damaged."""
        found = client.read_plain(self.seqs_file, client.CACHE_FILE_LIMIT)
        try:
            seqs = json.loads(found[0]) if found is not None else None
        except ValueError:
            return None
        return seqs if isinstance(seqs, dict) and all(type(seq) is int for seq in seqs.values()) else None

    def _stored_seqs(self):
        """The seqs on file; without them, what the cached records had reached."""
        seqs = self._seqs_on_file()
        if seqs is None:
            cache = self._load_cache()
            seqs = {task_id: cache.entry(task_id).get("seq", 0) for task_id in cache.raw}
        return seqs

    def _store_seqs(self, seqs):
        """Raise the stored seqs to seqs; the caller holds the lock."""
        self._raise_seqs(seqs)
        stored = self._stored_seqs()
        raised = {**stored, **{task_id: seq for task_id, seq in seqs.items() if seq > stored.get(task_id, 0)}}
        if raised != self._seqs_on_file():
            client.write_private(self.seqs_file, raised)

    def _raise_seqs(self, seqs):
        for task_id, seq in seqs.items():
            self._seqs[task_id] = max(seq, self._seqs.get(task_id, 0))

    def _known_seqs(self):
        """The highest seq of each task seen so far. Call it before the service is asked: a seq that another process
        stores later may be of a write that the answer could not have."""
        self._raise_seqs(self._stored_seqs())
        return self._seqs

    def _remember(self, seqs):
        self._raise_seqs(seqs)
        with contextlib.suppress(OSError), self._seqs_lock():   # this process knows them all the same
            self._store_seqs(seqs)

    # --- the lease ---------------------------------------------------------------------

    def claim_lease(self, controller, expected_epoch, holder=None):
        """Take controller's lease, which is at expected_epoch, for holder (the controller itself); the new epoch."""
        with service_errors():
            return self._lease(controller, holder or controller, self.clock() + SAVE_SECONDS, expected_epoch)

    def _lease(self, controller, holder, deadline, expected_epoch=None):
        """The epoch that holder has controller's lease at. Without expected_epoch: the one on file, else the claim on
        file whose answer was lost, else a claim of a lease nobody ever held.

        The file is the lease as it was granted ("epoch"), or a claim without an answer ("epoch" is null) with the
        lease granted before it in "held". The service may still have the claim, so only its refusal ends it."""
        directory = self.state / "leases"
        name = hashlib.sha256(json.dumps([self.identity, controller, holder]).encode()).hexdigest()[:32] + ".json"
        path, asked = directory / name, expected_epoch is not None
        client.private_dir(self.state)
        with client.directory_lock(directory, blocking=True):
            filed = client.read_json(path) or {}
            if not asked:
                if filed.get("epoch"):
                    return filed["epoch"]
                expected_epoch = filed.get("expected_epoch", 0)
            claim, held = filed, filed if filed.get("epoch") else filed.get("held")
            if filed.get("epoch") or filed.get("expected_epoch") != expected_epoch:
                claim = {"controller": controller, "holder": holder, "expected_epoch": expected_epoch, "epoch": None,
                         "request_id": client.new_request_id("lease"), "held": held}
                client.write_private(path, claim)
            try:
                epoch = self._ask(lambda ends: self.remote.claim_lease(
                    controller, holder, expected_epoch, ends, claim["request_id"]), deadline, client.TIMEOUT)
            except (model.Conflict, model.Rejected):
                before = held if claim is filed else filed
                if before:
                    client.write_private(path, before)
                else:
                    path.unlink()
                if not asked and held:
                    return held["epoch"]
                raise
            client.write_private(path, {**{key: value for key, value in claim.items() if key != "held"},
                                        "epoch": epoch})
            return epoch

    # --- lists -------------------------------------------------------------------------

    def live_tasks(self, owner, seconds=LIST_SECONDS):
        """owner's unfinished or unreported tasks, in id order."""
        deadline = self.clock() + seconds
        with service_errors(), self._cache() as cache:
            rows = self._ask(lambda ends: self.remote.live(owner, deadline=ends), deadline)
            found = []
            for task_id, seq in sorted((row["task"], row["seq"]) for row in rows):
                known = self._highest(cache, task_id)
                if seq < known:
                    raise self._regressed(task_id, Held(seq, None, None), known)
                self._reached(cache, task_id, seq)
                held = self._current(cache, task_id, deadline)
                if held.task.get("owner") == owner:   # else handed over since the rows were read
                    found.append(handed_out(held))
            return found

    def iter_tasks(self, encoding=None, skip_unreadable=False, ordered=True):
        """Every task the service holds, in id order; with skip_unreadable, without those it cannot replay."""
        yield from self._every_task(FULL_SECONDS, skip_unreadable)

    def owner_tasks(self, owner):
        return [task for task in self.iter_tasks() if task.get("owner") == owner]

    def view(self, owner=None, seconds=VIEW_SECONDS):
        """For a display only: the live tasks of owner, or every task. stale: these are the exports, for reason."""
        try:
            return View(self._every_task(seconds, True) if owner is None else self.live_tasks(owner, seconds),
                        False, None)
        except (ServiceUnavailable, ServiceFailed) as error:
            exports = [task for task in super().iter_tasks(encoding="utf-8", skip_unreadable=True)
                       if isinstance(task, dict)
                       and (owner is None or task.get("owner") == owner and is_live(task))]
            return View(exports, True, str(error))

    def _every_task(self, seconds, skip_unreadable):
        deadline = self.clock() + seconds
        found = []
        with service_errors(), self._cache() as cache:
            self._follow_feed(cache, deadline)
            for task_id in sorted(self._seen_ids(cache)):
                try:
                    found.append(handed_out(self._current(cache, task_id, deadline)))
                except client.InternalError:
                    if not skip_unreadable:
                        raise
        return found

    # --- the cache -----------------------------------------------------------------------

    @contextlib.contextmanager
    def _cache(self):
        """The cache as a CacheFile; what the read changed in it is written back, also when the read failed. It and
        the seqs are loaded before the service is asked, so that no seq in them can be newer than the answer."""
        self._known_seqs()
        cache = self._load_cache()
        head, raw = dict(cache.head), dict(cache.raw)
        try:
            yield cache
        finally:
            if (cache.head, cache.raw) != (head, raw):
                cache.head.update(version=client.CACHE_VERSION, identity=self.identity)
                with contextlib.suppress(OSError, client.ReadFallback):   # the next read fetches again
                    client.private_dir(self.state)
                    client.plain_private_dir(self.cache_file.parent)
                    client._write_bytes(self.cache_file, cache.dump())
            self._remember({task_id: entry["seq"] for task_id, entry in cache.parsed.items() if "seq" in entry})

    def _load_cache(self):
        """The cache file, or an empty cache when it is absent, damaged or of another service."""
        found = client.read_plain(self.cache_file, client.CACHE_FILE_LIMIT)
        try:
            cache = client.CacheFile.load(found[0]) if found is not None else client.CacheFile()
        except client.CacheCorrupt:
            cache = client.CacheFile()
        return cache if cache.head.get("identity") == self.identity else client.CacheFile()

    def _highest(self, cache, task_id):
        """The highest seq seen of the task."""
        return max(cache.entry(task_id).get("seq", 0), self._seqs.get(task_id, 0))

    def _seen_ids(self, cache):
        """Every task that any read or save has met."""
        return {*cache.raw, *self._seqs}

    @staticmethod
    def _reached(cache, task_id, seq):
        """The service has the task at seq at least: forget a record that is older."""
        if seq > cache.entry(task_id).get("seq", 0):
            cache.put(task_id, {"seq": seq})

    def _current(self, cache, task_id, deadline):
        """The Held record at the highest seq seen of the task, or a later one. The service has named the task, now or
        before, so one it does not have is an error."""
        entry, known = cache.entry(task_id), self._highest(cache, task_id)
        if entry.get("task") is not None and entry["seq"] >= known:
            return Held(entry["seq"], entry["sha256"], entry["task"])
        held = self._fetch(task_id, deadline)
        if held is None or held.seq < known:
            raise self._regressed(task_id, held, known)
        cache.put(task_id, held._asdict())
        return held

    def _follow_feed(self, cache, deadline):
        """Bring the cache's ids and seqs up to the feed, and its cursor after them."""
        cursor = cache.head.get("cursor") or self._start(cache, deadline)
        while True:
            answer = self._ask(lambda ends: self.remote.changes(cursor, deadline=ends), deadline)
            if answer["cursor"].get("refresh"):   # the feed no longer reaches back to the cursor
                cursor = self._start(cache, deadline)
                continue
            for item in answer["changes"]:
                if type(item.get("seq")) is int:   # a commit; a worker's fact has none
                    self._reached(cache, item["task"], item["seq"])
            cursor = cache.head["cursor"] = {key: value for key, value in answer["cursor"].items() if key != "more"}
            if not answer["cursor"].get("more"):
                return

    def _start(self, cache, deadline):
        """A new cursor, and every id the service holds. No cached record is proven then. The seqs seen stay known, so
        the read still asks for a task that is missing from the ids, and fails."""
        cursor = self._ask(lambda ends: self.remote.changes(deadline=ends), deadline)["cursor"]
        ids, after = [], None
        while True:
            page = self._ask(lambda ends: self.remote.task_list(after, deadline=ends), deadline)
            ids += page["tasks"]
            after = page["next"]
            if after is None:
                break
        for task_id in list(cache.raw):
            cache.drop(task_id)
        for task_id in ids:
            cache.put(task_id, {"seq": 1})
        cache.head["cursor"] = cursor
        return cursor

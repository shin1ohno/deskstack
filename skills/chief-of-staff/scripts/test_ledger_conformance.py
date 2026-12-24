"""One conformance suite for every ItemStore backend (ledger design section 4.6).

The same cases run unchanged against LocalLedger(SqliteItemStore) and LocalLedger(DynamoItemStore) on
DynamoDB Local. The DynamoDB fixture runs when COS_LEDGER_DYNAMODB_ENDPOINT names a reachable endpoint
(CI job cos-ledger-conformance); otherwise it is skipped with the reason printed. The SQLite fixture runs
with socket connections disabled, so the whole suite also proves the SQLite backend uses no network.
WorkConfigSqliteConformance runs it once more on the item store of the SqliteStore that ledger_store.open()
selects from a work-boundary client config (step M4w), the way work-mac opens its ledger.
"""

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_client  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store  # noqa: E402
import sqlite_store  # noqa: E402
from ledger_core import Command, Fact, LocalLedger, plan_fact, context  # noqa: E402
from ledger_import import Importer  # noqa: E402
from ledger_model import Conflict, Rejected, SecretDetected, Unavailable  # noqa: E402
from test_ledger_import import skills_record  # noqa: E402
from item_store import (Absent, All, Cancelled, Check, Delete, DynamoItemStore, Eq, FaultyItemStore, In,  # noqa: E402
                        Present, Put, SqliteItemStore, TooLarge)

OWNER = "/run/herdr.sock#w1:p1"
OTHER = "/run/herdr.sock#w9:p1"
REMOTE = "hc:space-2#t7"
ENDPOINT = os.environ.get("COS_LEDGER_DYNAMODB_ENDPOINT", "")
SHA = "a" * 64


class Clock:
    def __init__(self):
        import time
        self.now = time.time()

    def __call__(self):
        return self.now


class RaceStore:
    """Runs a competing writer just before the first transact reaches the inner store."""

    def __init__(self, inner, competitor):
        self.inner, self.competitor, self.fired = inner, competitor, False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def transact(self, ops, token=""):
        if not self.fired:
            self.fired = True
            self.competitor()
        return self.inner.transact(ops, token)


class ReadRaceStore:
    """Runs a competing writer just after the first query has read its rows."""

    def __init__(self, inner, competitor):
        self.inner, self.competitor, self.fired = inner, competitor, False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def query(self, *args, **kwargs):
        rows = self.inner.query(*args, **kwargs)
        if not self.fired:
            self.fired = True
            self.competitor()
        return rows


class CountingStore:
    """Counts transact calls forwarded to the inner store."""

    def __init__(self, inner):
        self.inner, self.transacts = inner, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def transact(self, ops, token=""):
        self.transacts += 1
        return self.inner.transact(ops, token)


def linear_link(child, parent):
    return {"child": child, "parent": parent, "state": None, "history": []}


def tid(number):
    return f"{number:016x}"


def base_task(task_id, state="queued", *, owner=OWNER, attempts=0, pane="w5:p5", contract="legacy", **extra):
    task = {"id": task_id, "owner": owner, "topic": "seeded", "cwd": "/tmp", "scope": "s", "acceptance": ["a"],
            "state": state, "max_attempts": 3,
            "attempts": [{"number": n, "nonce": f"{n:016x}", "pane": pane if n == attempts else f"old:{n}",
                          "created_at": "2026-12-01T00:00:00+00:00"} for n in range(1, attempts + 1)],
            "history": [{"at": "2026-12-01T00:00:00+00:00", "state": state, "note": "seeded", "evidence": []}],
            "fresh_worker": False, "contract": contract, "created_at": "2026-12-01T00:00:00+00:00",
            "last_report": None, "report_pending": False, "updated_at": "2026-12-01T00:00:00+00:00"}
    task.update(extra)
    return task


def next_state(task, state=None, **fields):
    """task.json after one more tasks.py write: a history entry, a new updated_at and the given fields."""
    after = json.loads(json.dumps(task))
    after.update(fields)
    after["state"] = state or after["state"]
    at = f"2026-12-20T00:00:{len(after['history']) % 60:02d}+00:00"
    after["updated_at"] = at
    after["history"].append({"at": at, "state": after["state"], "note": "n", "evidence": ["e"]})
    return after


def save_payload(before, after, source="update"):
    """The payload the client sends for one files write: the shape `save` shares with `mirror`."""
    entry = ledger_client.mirror_request(model.render_task(before) if before else None,
                                         model.render_task(after), source)
    return entry["arguments"]["command"]["payload"]


class ConformanceCases:
    """Mixed into one TestCase per backend; make_store() is the only difference."""

    def setUp(self):
        self.clock = Clock()
        self.store = self.make_store()
        self.ledger = self.make_ledger(self.store)
        self.epoch = self.ledger.claim_lease(OWNER)
        self.requests = 0

    def make_ledger(self, store):
        return LocalLedger(store, clock=self.clock, sleep=lambda seconds: None)

    def cmd(self, kind, task_id, expected=None, *, actor=OWNER, epoch=None, request=None, **payload):
        self.requests += 1
        return Command(kind, task_id, request or f"req-{uuid.uuid4().hex[:12]}", actor,
                       self.epoch if epoch is None else epoch, expected, payload)

    def submit(self, kind, task_id, expected=None, **kwargs):
        return self.ledger.submit(self.cmd(kind, task_id, expected, **kwargs))

    def new(self, task_id, **payload):
        payload = {"topic": "t", "cwd": "/tmp", "scope": "s", "acceptance": ["a"], **payload}
        return self.submit("new", task_id, None, **payload)

    def seed(self, task):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / task["id"]
            directory.mkdir()
            (directory / "task.json").write_bytes(model.render_task(task))
            receipt = Importer(self.store).run(root)
            self.assertEqual(receipt["errors"], [])

    def started(self, task_id, pane="w2:p2", *, actor=OWNER, fresh=True, **payload):
        if actor != OWNER:
            epoch = self.ledger.claim_lease(actor)
        else:
            epoch = self.epoch
        self.ledger.submit(self.cmd("new", task_id, None, actor=actor, epoch=epoch, topic="t", cwd="/tmp",
                                    scope="s", fresh_worker=fresh, **payload))
        reserved = self.ledger.submit(self.cmd("attempt", task_id, None, actor=actor, epoch=epoch, reason="go"))
        if pane:
            self.ledger.submit(self.cmd("bind", task_id, None, actor=actor, epoch=epoch, pane=pane))
        return reserved.response["nonce"]

    def seq(self, task_id):
        return self.ledger.head(task_id)["seq"]

    def save_command(self, before, after, expected, *, actor=OWNER, epoch=None, request=None):
        return Command("save", after["id"], request or f"req-{uuid.uuid4().hex[:12]}", actor,
                       self.epoch if epoch is None else epoch, expected, save_payload(before, after))

    def mirror_command(self, before, after, expected=None, *, actor=OWNER, request=None):
        return Command("mirror", after["id"], request or f"req-{uuid.uuid4().hex[:12]}", actor,
                       None, expected, save_payload(before, after))

    def save(self, before, after, expected, **kwargs):
        return self.ledger.submit(self.save_command(before, after, expected, **kwargs))

    def saved(self, task_id, **fields):
        """A task created by save -> (task, its seq)."""
        task = base_task(task_id, **fields)
        return task, self.save(None, task, 0).seq

    def held(self, task_id):
        return self.ledger.task(task_id), self.seq(task_id)

    # ---------------------------------------------------------------------------------------------------
    # State machine and per-task CAS

    def test_every_transition_pair_is_allowed_or_rejected_with_todays_text(self):
        states = list(model.TRANSITIONS)
        number = 0x100
        for old in states:
            for new in states:
                number += 1
                task_id = tid(number)
                self.seed(base_task(task_id, old, attempts=1))
                kind = "accepted" if new == "accepted" else "update"
                with self.subTest(old=old, new=new):
                    if new in model.TRANSITIONS[old]:
                        self.submit(kind, task_id, 2, state=new, evidence=["observed"], note="n")
                        self.assertEqual(self.ledger.task(task_id)["state"], new)
                    else:
                        with self.assertRaises(Rejected) as caught:
                            self.submit(kind, task_id, 2, state=new, evidence=["observed"], note="n")
                        self.assertEqual(caught.exception.reason, f"invalid transition: {old} -> {new}")
                        self.assertEqual(self.ledger.task(task_id)["state"], old)

    def test_attempt_reservation_only_from_reserve_states(self):
        task_id = tid(1)
        self.started(task_id)
        with self.assertRaises(Rejected) as caught:
            self.submit("attempt", task_id, None, reason="again")
        self.assertEqual(caught.exception.reason, "reconcile the existing attempt before reserving another")

    def test_stale_expected_seq_is_conflict_with_current_seq(self):
        task_id = tid(2)
        self.new(task_id)
        self.submit("update", task_id, 1, state="needs-user", note="n")
        with self.assertRaises(Conflict) as caught:
            self.submit("update", task_id, 1, state="cancelled", note="late")
        self.assertEqual(caught.exception.current_seq, 2)

    def test_two_racing_submitters_exactly_one_wins_and_loser_rereads(self):
        task_id = tid(3)
        self.new(task_id)
        rival = self.make_ledger(self.store)
        outcomes = []

        def competitor():
            outcomes.append(rival.submit(self.cmd("update", task_id, 1, state="needs-user", note="rival")))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Conflict) as caught:
            racer.submit(self.cmd("update", task_id, 1, state="cancelled", note="loser"))
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(caught.exception.current_seq, 2)
        events = self.store.query("T#" + task_id, prefix="EV#")
        self.assertEqual(len(events), 2)
        self.assertEqual(self.ledger.task(task_id)["history"][-1]["note"], "rival")
        retried = self.submit("update", task_id, self.seq(task_id), state="cancelled", note="loser again")
        self.assertEqual(retried.seq, 3)

    def test_event_types_cannot_change_fields_outside_their_registry(self):
        task_id = tid(4)
        self.new(task_id)
        with self.assertRaises(Rejected):
            self.submit("observe", task_id, 1, changes=[{"op": "set", "path": ["owner"], "value": OTHER}])
        with self.assertRaises(Rejected) as caught:
            self.submit("observe", task_id, 1, changes=[{"op": "set", "path": ["state"], "value": "running"}])
        self.assertEqual(caught.exception.reason, "observe may not change state")
        self.assertEqual((self.ledger.task(task_id)["owner"], self.ledger.task(task_id)["state"]), (OWNER, "queued"))
        with self.assertRaises(Rejected):
            self.submit("observe", task_id, 1, changes=[{"op": "set", "path": ["history"], "value": []}])

    # ---------------------------------------------------------------------------------------------------
    # Idempotency

    def test_replayed_request_id_returns_stored_response_and_one_event(self):
        task_id = tid(5)
        self.new(task_id)
        command = self.cmd("update", task_id, 1, request="same-request", state="needs-user", note="n")
        first = self.ledger.submit(command)
        second = self.ledger.submit(command)
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(first.response, second.response)
        self.assertEqual(len(self.store.query("T#" + task_id, prefix="EV#")), 2)

    def test_request_id_reused_for_a_different_command_is_rejected(self):
        task_id = tid(6)
        self.new(task_id)
        self.ledger.submit(self.cmd("update", task_id, 1, request="r", state="needs-user", note="n"))
        with self.assertRaises(Rejected):
            self.ledger.submit(self.cmd("update", task_id, 2, request="r", state="cancelled", note="n"))

    def test_fact_key_is_create_only(self):
        task_id = tid(7)
        nonce = self.started(task_id)
        first = self.ledger.post(Fact(task_id, 1, nonce, "MSG", "1-1-a.json", '{"text":"hi"}'))
        again = self.ledger.post(Fact(task_id, 1, nonce, "MSG", "1-1-a.json", '{"text":"hi"}'))
        self.assertTrue(first.applied)
        self.assertTrue(again.existing)
        with self.assertRaises(Conflict):
            self.ledger.post(Fact(task_id, 1, nonce, "MSG", "1-1-a.json", '{"text":"changed"}'))
        self.assertEqual([m["body"] for m in self.ledger.facts(task_id, 1, "MSG#")], ['{"text":"hi"}'])

    def test_worker_state_is_last_writer_wins_by_seq(self):
        task_id = tid(8)
        nonce = self.started(task_id)
        self.ledger.put_state(Fact(task_id, 1, nonce, "CHK", "", "v2", seq=2))
        stale = self.ledger.put_state(Fact(task_id, 1, nonce, "CHK", "", "v1", seq=1))
        self.assertFalse(stale.applied)
        self.ledger.put_state(Fact(task_id, 1, nonce, "CHK", "", "v3", seq=3))
        self.assertEqual(self.ledger.facts(task_id, 1, "CHK")[0]["body"], "v3")

    # ---------------------------------------------------------------------------------------------------
    # Cross-task invariants

    def test_linear_child_is_unique_across_tasks(self):
        self.new(tid(10))
        self.new(tid(11))
        self.submit("linear-attach", tid(10), None, child="abc-500", parent="ABC-1", note="n")
        with self.assertRaises(Rejected) as caught:
            self.submit("linear-attach", tid(11), None, child="ABC-500", parent="ABC-2", note="n")
        self.assertEqual(caught.exception.reason, "Linear child already belongs to a task")
        self.assertEqual(self.ledger.task(tid(10))["linear"]["child"], "ABC-500")
        self.assertNotIn("linear", self.ledger.task(tid(11)))

    def test_linear_child_race_exactly_one_wins(self):
        self.new(tid(12))
        self.new(tid(13))
        rival = self.make_ledger(self.store)

        def competitor():
            rival.submit(self.cmd("linear-attach", tid(12), None, child="ABC-600", parent="ABC-1", note="r"))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.cmd("linear-attach", tid(13), None, child="ABC-600", parent="ABC-3", note="l"))
        self.assertEqual(caught.exception.reason, "Linear child already belongs to a task")
        self.assertNotIn("linear", self.ledger.task(tid(13)))

    def test_linear_parent_and_child_roles_never_overlap(self):
        for number in (14, 15, 16):
            self.new(tid(number))
        self.submit("linear-attach", tid(14), None, child="ABC-700", parent="ABC-701", note="n")
        with self.assertRaises(Rejected) as caught:
            self.submit("linear-attach", tid(15), None, child="ABC-701", parent="ABC-9", note="n")
        self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")
        with self.assertRaises(Rejected) as caught:
            self.submit("linear-attach", tid(16), None, child="ABC-9", parent="ABC-700", note="n")
        self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")
        self.submit("linear-attach", tid(15), None, child="ABC-702", parent="ABC-701", note="shared parent")
        parent = self.store.get(*model.linear_parent_key("ABC-701"))
        self.assertEqual(parent["tasks"], [tid(14), tid(15)])

    def test_linear_roles_race_exactly_one_wins(self):
        self.new(tid(17))
        self.new(tid(18))
        rival = self.make_ledger(self.store)

        def competitor():
            rival.submit(self.cmd("linear-attach", tid(17), None, child="ABC-801", parent="ABC-800", note="r"))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.cmd("linear-attach", tid(18), None, child="ABC-800", parent="ABC-5", note="l"))
        self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")

    def test_lineage_budget_three_members_race_for_the_last_attempt(self):
        origin = {"request_key": "req", "action_id": "act", "source_sha256": SHA, "receipt_sha256": SHA}
        members = [tid(20), tid(21), tid(22)]
        for task_id in members:
            self.new(task_id, origin=origin, max_attempts=3)
        self.submit("attempt", members[0], None, reason="one")
        self.submit("update", members[0], None, state="needs-user", note="n")
        self.submit("attempt", members[0], None, reason="two")
        # Budget 3, spent 2: members 1 and 2 race for the last attempt while member 0 also takes it.
        rivals = []

        def competitor():
            rival = self.make_ledger(self.store)
            rivals.append(rival.submit(self.cmd("attempt", members[1], None, reason="rival")))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.cmd("attempt", members[2], None, reason="loser"))
        self.assertEqual(caught.exception.reason,
                         "attempt budget exhausted over request lineage; explicit user extension required")
        head = self.store.get(*model.lineage_head_key(model.lineage_origin_key(origin)))
        self.assertEqual(len(head["spent_keys"]), 3)
        self.assertEqual(head["members"], sorted(members))
        lines = [item["line"] for item in self.store.query("LIN#" + head["origin_key"], prefix="E#")]
        entries, heads = model.verify_lineage_chain(lines, origin)
        self.assertEqual(heads[-1], head["chain_head"])
        self.assertEqual([e["kind"] for e in entries].count("reserve"), 3)
        self.assertEqual(self.ledger.task(members[1])["lineage"]["index_head"], head["chain_head"])

    def test_fresh_worker_pane_is_never_reused(self):
        self.started(tid(30), pane="w3:p1")
        with self.assertRaises(Rejected) as caught:
            self.started(tid(31), pane=None)
            self.submit("bind", tid(31), None, pane="w3:p1")
        self.assertEqual(caught.exception.reason, "fresh worker cannot use a previously bound pane")
        with self.assertRaises(Rejected) as caught:
            self.submit("bind", tid(31), None, pane="w1:p1")
        self.assertEqual(caught.exception.reason, "fresh worker cannot use the controller pane")
        self.submit("bind", tid(31), None, pane="w3:p2")

    def test_fresh_worker_pane_is_never_reused_after_handoff(self):
        self.started(tid(32), pane="w4:p1")
        self.ledger.claim_lease(REMOTE)
        self.submit("handoff", tid(32), None, to=REMOTE, evidence=["owner said"])
        epoch = self.ledger.claim_lease(REMOTE, expected_epoch=1)
        self.ledger.submit(self.cmd("new", tid(33), None, actor=REMOTE, epoch=epoch, topic="t", cwd="/tmp",
                                    scope="s"))
        self.ledger.submit(self.cmd("attempt", tid(33), None, actor=REMOTE, epoch=epoch, reason="go"))
        with self.assertRaises(Rejected) as caught:
            self.ledger.submit(self.cmd("bind", tid(33), None, actor=REMOTE, epoch=epoch, pane="w4:p1"))
        self.assertEqual(caught.exception.reason, "fresh worker cannot use a previously bound pane")

    def test_fresh_worker_pane_race_exactly_one_wins(self):
        self.started(tid(34), pane=None)
        self.started(tid(35), pane=None)
        rival = self.make_ledger(self.store)

        def competitor():
            rival.submit(self.cmd("bind", tid(34), None, pane="w6:p6"))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.cmd("bind", tid(35), None, pane="w6:p6"))
        self.assertEqual(caught.exception.reason, "fresh worker cannot use a previously bound pane")

    def test_pr_merge_is_recorded_exactly_once(self):
        task_id = tid(40)
        url = "https://github.com/sample-co/setup/pull/1"
        self.new(task_id)
        self.submit("pr", task_id, None, url=url)
        self.assertEqual([i["url"] for i in self.ledger.open_prs("sample-co/setup")], [url])
        rival = self.make_ledger(self.store)

        def competitor():
            rival.submit(self.cmd("merged", task_id, None, url=url, sha="b" * 40))

        racer = self.make_ledger(RaceStore(self.store, competitor))
        again = racer.submit(self.cmd("merged", task_id, None, url=url, sha="b" * 40))
        self.assertEqual(again.response["added"], False)
        task = self.ledger.task(task_id)
        self.assertEqual(sum(1 for entry in task["history"] if "merge" in entry), 1)
        self.assertEqual(self.ledger.open_prs("sample-co/setup"), [])
        with self.assertRaises(Rejected):
            self.submit("merged", task_id, None, url=url, sha="c" * 40)

    def test_envelope_is_create_only_and_only_the_live_attempt_publishes(self):
        task_id = tid(41)
        nonce = self.started(task_id)
        posted = self.ledger.publish_envelope(task_id, 1, nonce, '{"status":"done"}')
        self.assertTrue(posted.applied)
        self.assertTrue(self.ledger.publish_envelope(task_id, 1, nonce, '{"status":"done"}').existing)
        with self.assertRaises(Conflict):
            self.ledger.publish_envelope(task_id, 1, nonce, '{"status":"failed"}')
        with self.assertRaises(Rejected):
            self.ledger.publish_envelope(task_id, 1, "0" * 16, '{"status":"x"}')
        self.submit("update", task_id, None, state="needs-user", note="n")
        new_nonce = self.submit("attempt", task_id, None, reason="second").response["nonce"]
        with self.assertRaises(Rejected):
            self.ledger.publish_envelope(task_id, 1, nonce, '{"status":"stale"}')
        with self.assertRaises(Rejected):
            self.ledger.publish_envelope(task_id, 2, new_nonce, '{"status":"done"}', artifacts=[SHA])
        self.ledger.blob_commit(SHA, 10)
        self.assertTrue(self.ledger.publish_envelope(task_id, 2, new_nonce, '{"status":"done"}', artifacts=[SHA]).applied)

    def test_receive_binds_the_published_sha(self):
        task_id = tid(42)
        nonce = self.started(task_id)
        body = json.dumps({"status": "done", "criteria": []})
        self.ledger.publish_envelope(task_id, 1, nonce, body)
        with self.assertRaises(Rejected):
            self.submit("receive", task_id, None, sha256="0" * 64)
        sha = model.sha256_text(body)
        received = self.submit("receive", task_id, None, sha256=sha)
        task = self.ledger.task(task_id)
        self.assertEqual(task["envelope_sha256"], sha)
        self.assertEqual(task["envelope"], json.loads(body))
        self.assertEqual(task["envelope_receipt"], received.response["receipt"])

    def test_accepted_needs_the_latest_passing_check_after_the_receipt(self):
        task_id = tid(43)
        nonce = self.started(task_id, contract="envelope-v1")
        body = json.dumps({"status": "done", "criteria": [{"criterion": "c", "status": "pass"}]})
        self.ledger.publish_envelope(task_id, 1, nonce, body)
        self.submit("update", task_id, None, state="running", evidence=["e"], note="n")
        self.submit("update", task_id, None, state="reviewing", evidence=["e"], note="n")
        early = self.submit("check", task_id, None, sha256=SHA, exit_status=0, file="/x").response["check"]
        self.submit("receive", task_id, None, sha256=model.sha256_text(body))
        with self.assertRaises(Rejected) as caught:
            self.submit("accepted", task_id, None, check=early, evidence=["e"])
        self.assertEqual(caught.exception.reason, "record a check after receiving the current envelope")
        failing = self.submit("check", task_id, None, sha256=SHA, exit_status=1, file="/x").response["check"]
        with self.assertRaises(Rejected) as caught:
            self.submit("accepted", task_id, None, check=failing, evidence=["e"])
        self.assertIn("the latest recorded check failed", caught.exception.reason)
        passing = self.submit("check", task_id, None, sha256=SHA, exit_status=0, file="/x").response["check"]
        with self.assertRaises(Rejected):
            self.submit("accepted", task_id, None, check=failing, evidence=["e"])
        self.submit("accepted", task_id, None, check=passing, evidence=["e"])
        self.assertEqual(self.ledger.task(task_id)["state"], "accepted")

    def test_superseded_lease_is_rejected(self):
        task_id = tid(44)
        self.new(task_id)
        old = self.epoch
        self.epoch = self.ledger.claim_lease(OWNER, expected_epoch=old)
        with self.assertRaises(Conflict) as caught:
            self.submit("update", task_id, None, epoch=old, state="needs-user", note="n")
        self.assertEqual(caught.exception.reason, "lease_superseded")
        with self.assertRaises(Conflict):
            self.ledger.claim_lease(OWNER, expected_epoch=old)

    def test_lease_superseded_between_plan_and_commit_is_rejected(self):
        task_id = tid(45)
        self.new(task_id)

        def competitor():
            self.ledger.claim_lease(OWNER, expected_epoch=self.epoch)

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Conflict) as caught:
            racer.submit(self.cmd("update", task_id, None, state="needs-user", note="n"))
        self.assertEqual(caught.exception.reason, "lease_superseded")
        self.assertEqual(self.ledger.task(task_id)["state"], "queued")

    def test_handoff_target_lease_released_between_plan_and_commit_is_rejected(self):
        task_id = tid(49)
        self.new(task_id)
        self.ledger.claim_lease(REMOTE)

        def competitor():
            self.store.transact([Delete(model.lease_key(REMOTE), Present())])

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.cmd("handoff", task_id, None, to=REMOTE, evidence=["owner said"]))
        self.assertEqual(caught.exception.reason, "the target controller holds no lease")
        self.assertEqual(self.ledger.task(task_id)["owner"], OWNER)

    def test_only_the_owner_mutates(self):
        task_id = tid(46)
        self.new(task_id)
        epoch = self.ledger.claim_lease(OTHER)
        with self.assertRaises(Rejected) as caught:
            self.ledger.submit(self.cmd("update", task_id, None, actor=OTHER, epoch=epoch, state="cancelled", note="n"))
        self.assertEqual(caught.exception.reason, "mutation requires this task's verified controller owner")

    def test_worker_plans_write_only_worker_items(self):
        ctx = context(self.clock)
        for fact in (Fact(tid(1), 1, "n", "MSG", "k", "b"), Fact(tid(1), 1, "n", "CHK", "", "b", 1),
                     Fact(tid(1), 1, "n", "ENV", "", "b")):
            writes = [op for op in plan_fact(fact, ctx).ops if not isinstance(op, Check)]
            self.assertTrue(all(op.key[0].startswith(("W#", "FEED#")) for op in writes), fact.kind)

    def test_secret_shaped_values_are_refused_without_echo(self):
        task_id = tid(47)
        nonce = self.started(task_id)
        token = "ghp_" + "A" * 36
        with self.assertRaises(SecretDetected) as caught:
            self.ledger.post(Fact(task_id, 1, nonce, "MSG", "m", "leak " + token))
        self.assertNotIn(token, str(caught.exception))
        with self.assertRaises(SecretDetected):
            self.submit("update", task_id, None, state="needs-user", note="key AKIA" + "B" * 16)

    # ---------------------------------------------------------------------------------------------------
    # Read-after-write (design 7.1)

    def test_every_command_is_visible_to_the_next_read(self):
        task_id = tid(50)
        url = "https://github.com/sample-co/setup/pull/9"
        self.new(task_id)
        self.assertEqual([i["task"] for i in self.ledger.live(OWNER)], [task_id])
        reserved = self.submit("attempt", task_id, None, reason="go")
        self.assertEqual(len(self.ledger.task(task_id)["attempts"]), 1)
        self.submit("bind", task_id, None, pane="w8:p8")
        self.assertEqual(self.ledger.task(task_id)["attempts"][0]["pane"], "w8:p8")
        self.ledger.post(Fact(task_id, 1, reserved.response["nonce"], "MSG", "1-2-x.json", "{}"))
        self.assertEqual([m["sk"] for m in self.ledger.inbox(task_id, 1)], ["MSG#1-2-x.json"])
        self.ledger.inbox_ack(OWNER, self.epoch, task_id, 1, "1-2-x.json")
        self.assertEqual(self.ledger.inbox(task_id, 1), [])
        self.submit("pr", task_id, None, url=url)
        self.assertEqual(len(self.ledger.open_prs()), 1)
        self.submit("pr-closed", task_id, None, url=url, reason="red", head="d" * 40)
        self.assertEqual(self.ledger.open_prs(), [])
        self.submit("linear-attach", task_id, None, child="ABC-90", parent="ABC-91", note="n")
        self.assertEqual(self.store.get(*model.linear_child_key("ABC-90"))["task"], task_id)
        self.ledger.claim_lease(REMOTE)
        self.submit("handoff", task_id, None, to=REMOTE, evidence=["e"])
        self.assertEqual(self.ledger.live(OWNER), [])
        self.assertEqual([i["task"] for i in self.ledger.live(REMOTE)], [task_id])
        epoch = self.ledger.claim_lease(REMOTE, expected_epoch=1)
        self.ledger.submit(self.cmd("update", task_id, None, actor=REMOTE, epoch=epoch, state="cancelled", note="c"))
        self.assertTrue(self.ledger.live(REMOTE)[0]["report_pending"])
        self.ledger.submit(self.cmd("reported", task_id, None, actor=REMOTE, epoch=epoch, note="told"))
        self.assertEqual(self.ledger.live(REMOTE), [])
        month = self.ledger.task(task_id)["last_report"]["at"][:7]
        self.assertEqual([i["sk"] for i in self.ledger.done(month)], [task_id])
        self.ledger.journal("2026-12-09", "a line")
        self.assertEqual([i["text"] for i in self.ledger.journal_lines("2026-12-09")], ["a line\n"])

    # ---------------------------------------------------------------------------------------------------
    # Feed

    def test_feed_delivers_every_change_at_least_once_including_late_keys(self):
        task_id = tid(51)
        changes, cursor = self.ledger.changes()
        self.new(task_id)
        self.clock.now += 1
        self.submit("update", task_id, None, state="needs-user", note="n")
        changes, cursor = self.ledger.changes(cursor)
        self.assertEqual([c["kind"] for c in changes], ["created", "update"])
        late_ms = cursor["ms"] - 30 * 1000
        key = model.feed_key(late_ms, "late")
        self.store.put_if_absent({"pk": key[0], "sk": key[1], "kind": "late", "task": task_id})
        changes, cursor = self.ledger.changes(cursor)
        self.assertEqual([c["kind"] for c in changes], ["late"])
        changes, cursor = self.ledger.changes(cursor)
        self.assertEqual(changes, [])

    # ---------------------------------------------------------------------------------------------------
    # Limits

    def test_a_101_operation_writeset_is_refused_before_the_store(self):
        ops = [Put({"pk": "X", "sk": f"{n:03d}"}, Absent()) for n in range(101)]
        with self.assertRaises(TooLarge):
            self.store.transact(ops)
        self.assertEqual(self.store.query("X"), [])

    def test_an_item_over_400_kb_is_refused(self):
        with self.assertRaises(TooLarge):
            self.store.transact([Put({"pk": "X", "sk": "big", "body": "x" * (401 * 1024)}, Absent())])
        self.assertIsNone(self.store.get("X", "big"))

    def test_an_item_whose_ttl_passed_is_invisible_and_absent(self):
        past = int(self.clock.now) - 5
        self.store.transact([Put({"pk": "X", "sk": "old", "ttl": past}, Absent())])
        self.assertIsNone(self.store.get("X", "old"))
        self.assertEqual(self.store.query("X"), [])
        self.store.transact([Put({"pk": "X", "sk": "old", "ttl": past + 3600}, Absent())])
        self.assertEqual(self.store.get("X", "old")["ttl"], past + 3600)

    def test_conditions_are_all_or_nothing(self):
        self.store.transact([Put({"pk": "X", "sk": "a"}, Absent())])
        with self.assertRaises(Cancelled) as caught:
            self.store.transact([Put({"pk": "X", "sk": "b"}, Absent()), Put({"pk": "X", "sk": "a"}, Absent())])
        self.assertEqual(caught.exception.reasons, [None, "ConditionalCheckFailed"])
        self.assertIsNone(self.store.get("X", "b"))

    def test_condition_edge_cases_behave_the_same(self):
        self.store.transact([Put({"pk": "X", "sk": "c", "state": "a"}, Absent())])
        with self.assertRaises(Cancelled):
            self.store.transact([Check(("X", "c"), In("state", ()))])
        self.store.transact([Check(("X", "c"), All((Eq("state", "a"),)))])
        self.store.transact([Check(("X", "c"), All(()))])
        with self.assertRaises(Cancelled):
            self.store.transact([Check(("X", "c"), All((All((Eq("state", "b"),)),)))])

    def test_a_fact_or_envelope_without_the_attempt_nonce_is_rejected(self):
        # Design 6.2 "Worker facts" and "Envelope create-only": Check A#<n> All(Eq(nonce, n), Absent(ended)).
        task_id = tid(48)
        nonce = self.started(task_id)
        for missing in (None, ""):
            with self.assertRaises(Rejected):
                self.ledger.post(Fact(task_id, 1, missing, "MSG", "1-9-n.json", "{}"))
            with self.assertRaises(Rejected):
                self.ledger.put_state(Fact(task_id, 1, missing, "CHK", "", "v1", seq=1))
            with self.assertRaises(Rejected):
                self.ledger.publish_envelope(task_id, 1, missing, '{"status":"done"}')
        with self.assertRaises(Rejected):
            self.ledger.post(Fact(task_id, 1, "f" * 16, "MSG", "1-9-n.json", "{}"))
        with self.assertRaises(Rejected):
            self.ledger.publish_envelope(task_id, 1, "f" * 16, '{"status":"done"}')
        self.assertEqual(self.ledger.inbox(task_id, 1), [])
        self.assertIsNone(self.store.get(model.worker_pk(task_id, 1), "ENV"))
        self.assertIsNone(self.store.get(model.worker_pk(task_id, 1), "CHK"))
        self.assertTrue(self.ledger.post(Fact(task_id, 1, nonce, "MSG", "1-9-n.json", "{}")).applied)
        self.assertTrue(self.ledger.publish_envelope(task_id, 1, nonce, '{"status":"done"}').applied)

    def test_a_former_owner_cannot_ack_after_a_handoff_commits_before_its_ack(self):
        # Design 6.1 step 2 and 6.2 "Ownership": the owner read in inbox_ack must hold at commit.
        task_id = tid(53)
        nonce = self.started(task_id)
        self.ledger.post(Fact(task_id, 1, nonce, "MSG", "1-3-h.json", "{}"))
        self.ledger.claim_lease(REMOTE)

        def competitor():
            self.submit("handoff", task_id, None, to=REMOTE, evidence=["owner said"])

        racer = self.make_ledger(RaceStore(self.store, competitor))
        with self.assertRaises(Rejected) as caught:
            racer.inbox_ack(OWNER, self.epoch, task_id, 1, "1-3-h.json")
        self.assertEqual(caught.exception.reason, "mutation requires this task's verified controller owner")
        self.assertEqual(self.ledger.task(task_id)["owner"], REMOTE)
        self.assertEqual([m["sk"] for m in self.ledger.inbox(task_id, 1)], ["MSG#1-3-h.json"])
        remote_epoch = self.store.get(*model.lease_key(REMOTE))["epoch"]
        self.assertTrue(self.ledger.inbox_ack(REMOTE, remote_epoch, task_id, 1, "1-3-h.json").applied)
        self.assertEqual(self.ledger.inbox(task_id, 1), [])

    # ---------------------------------------------------------------------------------------------------
    # save: the write of a service-authoritative store (M9 plan 4.1)

    def test_save_creates_and_changes_a_task_byte_for_byte(self):
        first = base_task(tid(70))
        created = self.save(None, first, 0)
        self.assertEqual((created.task_id, created.seq, created.replayed), (tid(70), self.seq(tid(70)), False))
        self.assertEqual(model.render_task(self.ledger.task(tid(70))), model.render_task(first))
        second = next_state(first, "needs-user", topic="renamed", waiting_on={"task": tid(1)})
        topic = second.pop("topic")
        second["topic"] = topic   # tasks.py pop-and-set moves the key: the order is part of the bytes
        changed = self.save(first, second, created.seq)
        self.assertEqual(changed.seq, created.seq + 1)
        self.assertEqual(model.render_task(self.ledger.task(tid(70))), model.render_task(second))
        self.assertEqual([(row["task"], row["state"], row["seq"]) for row in self.ledger.live(OWNER)],
                         [(tid(70), "needs-user", changed.seq)])
        self.assertIn(("save", tid(70), changed.seq),
                      [(c["kind"], c["task"], c["seq"]) for c in self.ledger.changes()[0]])

    def test_save_on_a_superseded_lease_is_refused(self):
        first, seq = self.saved(tid(71))
        old, self.epoch = self.epoch, self.ledger.claim_lease(OWNER, expected_epoch=self.epoch)
        second = next_state(first, "cancelled")
        for after, before, expected in ((second, first, seq), (base_task(tid(72)), None, 0)):
            with self.subTest(task=after["id"]), self.assertRaises(Conflict) as caught:
                self.save(before, after, expected, epoch=old)
            self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("lease_superseded", self.epoch))
        self.assertEqual(self.held(tid(71)), (first, seq))
        self.assertIsNone(self.ledger.head(tid(72)))
        self.assertEqual(self.save(first, second, seq).seq, seq + 1)   # the new holder's epoch commits

    def test_a_save_whose_lease_is_superseded_between_plan_and_commit_is_refused(self):
        first, seq = self.saved(tid(73))
        racer = self.make_ledger(RaceStore(self.store, lambda: self.ledger.claim_lease(OWNER)))
        with self.assertRaises(Conflict) as caught:
            racer.submit(self.save_command(first, next_state(first, "cancelled"), seq))
        self.assertEqual(caught.exception.reason, "lease_superseded")
        self.assertEqual(self.held(tid(73)), (first, seq))

    def test_save_without_seq_or_epoch_is_refused(self):
        first, seq = self.saved(tid(74))
        second = next_state(first, "cancelled")
        payload = save_payload(first, second)
        for epoch, expected in ((None, seq), (self.epoch, None), (None, None)):
            with self.subTest(epoch=epoch, expected=expected), self.assertRaises(Rejected):
                self.ledger.submit(Command("save", tid(74), "req-missing-1", OWNER, epoch, expected, payload))
        self.assertEqual(self.held(tid(74)), (first, seq))
        self.assertEqual(self.save(first, second, seq).seq, seq + 1)

    def test_two_savers_exactly_one_wins(self):
        first, seq = self.saved(tid(75))
        winner, loser = next_state(first, "needs-user"), next_state(first, "cancelled")
        rival = self.make_ledger(self.store)
        racer = self.make_ledger(RaceStore(
            self.store, lambda: rival.submit(self.save_command(first, winner, seq))))
        with self.assertRaises(Conflict) as caught:
            racer.submit(self.save_command(first, loser, seq))
        self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("conflict", seq + 1))
        self.assertEqual(self.held(tid(75)), (winner, seq + 1))
        self.assertEqual(len(self.store.query("T#" + tid(75), prefix="EV#")), seq + 1)

    def test_two_savers_creating_one_task_create_it_once(self):
        mine, theirs = base_task(tid(76), topic="mine"), base_task(tid(76), topic="theirs")
        rival = self.make_ledger(self.store)
        racer = self.make_ledger(RaceStore(
            self.store, lambda: rival.submit(self.save_command(None, theirs, 0))))
        with self.assertRaises(Conflict) as caught:
            racer.submit(self.save_command(None, mine, 0))
        self.assertEqual(caught.exception.current_seq, self.seq(tid(76)))
        self.assertEqual(self.ledger.task(tid(76)), theirs)

    def test_a_save_on_an_old_seq_is_refused_even_when_the_task_looks_the_same(self):
        # A -> B -> A without a history entry: the digest matches again, only the seq tells the writes apart.
        first, seq = self.saved(tid(77))
        other = {**first, "topic": "other"}
        self.save(first, other, seq)
        self.save(other, first, seq + 1)
        with self.assertRaises(Conflict) as caught:
            self.save(first, next_state(first, "cancelled"), seq)
        self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("conflict", seq + 2))
        self.assertEqual(self.held(tid(77)), (first, seq + 2))

    def test_a_save_computed_from_another_task_state_is_refused(self):
        first, seq = self.saved(tid(78))
        imagined = {**first, "topic": "never saved"}
        with self.assertRaises(Conflict) as caught:
            self.save(imagined, next_state(imagined, "cancelled"), seq)
        self.assertEqual(caught.exception.current_seq, seq)
        with self.assertRaises(Conflict) as caught:
            self.save(base_task(tid(79)), next_state(base_task(tid(79)), "cancelled"), 2)
        self.assertEqual(caught.exception.current_seq, 0)   # the service holds no such task
        self.assertEqual(self.held(tid(78)), (first, seq))

    def test_only_the_owner_saves(self):
        first, seq = self.saved(tid(80))
        epoch = self.ledger.claim_lease(OTHER)   # same session, another controller
        with self.assertRaises(Rejected) as caught:
            self.save(first, next_state(first, "cancelled"), seq, actor=OTHER, epoch=epoch)
        self.assertEqual(caught.exception.reason, "mutation requires this task's verified controller owner")
        with self.assertRaises(Rejected):
            self.save(None, base_task(tid(81)), 0, actor=OTHER, epoch=epoch)   # a new task is its actor's
        with self.assertRaises(Rejected):
            self.save(first, next_state(first, owner="mac.mini#w9:p9"), seq)   # nor may it leave the session
        self.assertEqual(self.held(tid(80)), (first, seq))
        self.assertIsNone(self.ledger.head(tid(81)))

    def test_save_checks_every_transition(self):
        number = 0x200
        for old in model.TRANSITIONS:
            for new in model.TRANSITIONS:
                number += 1
                before = base_task(tid(number), old, attempts=1)
                self.seed(before)
                after = next_state(before, new)
                with self.subTest(old=old, new=new):
                    if old == new or new in model.TRANSITIONS[old]:
                        self.save(before, after, 2)
                        self.assertEqual(self.held(tid(number)), (after, 3))
                    else:
                        with self.assertRaises(Rejected) as caught:
                            self.save(before, after, 2)
                        self.assertEqual(caught.exception.reason, f"invalid transition: {old} -> {new}")
                        self.assertEqual(self.held(tid(number)), (before, 2))

    def test_a_save_may_reserve_an_attempt_only_from_the_reserve_states(self):
        number = 0x300
        for old in model.TRANSITIONS:
            number += 1
            before = base_task(tid(number), old, attempts=1)
            self.seed(before)
            attempts = before["attempts"] + [{"number": 2, "nonce": "2" * 16, "pane": None,
                                              "created_at": "2026-12-20T00:00:00+00:00"}]
            after = next_state(before, "starting", attempts=attempts)
            with self.subTest(old=old):
                if old in model.RESERVE_FROM:
                    self.save(before, after, 2)
                    self.assertEqual(self.ledger.head(tid(number))["attempts_n"], 2)
                else:
                    with self.assertRaises(Rejected):
                        self.save(before, after, 2)

    def test_a_save_neither_drops_renumbers_duplicates_nor_over_adds_attempts(self):
        def row(number):
            return {"number": number, "nonce": f"{number:016x}", "pane": None, "created_at": "2026-12-20T00:00:00+00:00"}

        number = 0x320
        one, two = [row(1)], [row(1), row(2)]
        refused = [   # (name, state, attempts held, state after, attempts after, max_attempts)
            ("drop the last", "retry", two, "retry", one, 3),
            ("drop the first", "retry", two, "retry", [row(2)], 3),
            ("drop one while reserving", "retry", two, "starting", one, 3),
            ("renumber", "retry", two, "retry", [row(1), row(3)], 3),
            ("reorder", "retry", two, "retry", [row(2), row(1)], 3),
            ("reserve a number twice", "retry", two, "starting", [*two, row(2)], 3),
            ("skip a number", "retry", two, "starting", [*two, row(4)], 4),
            ("two in one reservation", "needs-user", one, "starting", [*one, row(2), row(3)], 3),
            ("three over a budget of two", "needs-user", one, "starting", [*one, row(2), row(3), row(4)], 2),
            ("one over the budget", "retry", two, "starting", [*two, row(3)], 2),
            ("add without a reservation", "running", one, "running", two, 3),
            ("add while starting", "starting", one, "starting", two, 3),
            ("add beside another step", "running", one, "retry", two, 3)]
        for name, old, held, new, kept, budget in refused:
            number += 1
            before = base_task(tid(number), old, max_attempts=budget)
            before["attempts"] = held
            self.seed(before)
            with self.subTest(name), self.assertRaises(Rejected):
                self.save(before, next_state(before, new, attempts=kept), 2)
            self.assertEqual(self.held(tid(number)), (before, 2))
        with self.assertRaises(Rejected):
            self.save(None, {**base_task(tid(0x340)), "attempts": one}, 0)   # `new` reserves nothing
        self.assertIsNone(self.ledger.head(tid(0x340)))
        # An attempt's own fields stay writable, and the reservation that fills the budget commits.
        before = base_task(tid(0x341), "retry", max_attempts=2)
        before["attempts"] = one
        self.seed(before)
        noted = next_state(before, attempts=[{**row(1), "observed_model": "m"}])
        self.save(before, noted, 2)
        reserved = next_state(noted, "starting", attempts=[*noted["attempts"], row(2)])
        self.save(noted, reserved, 3)
        self.assertEqual(self.held(tid(0x341)), (reserved, 4))

    def reviewed(self, number, **fields):
        """A stored envelope-v1 task in review whose envelope passes and whose last check covers it."""
        task = base_task(tid(number), "reviewing", attempts=1, contract="envelope-v1")
        task["envelope"] = {"status": "done", "criteria": [{"criterion": "a", "status": "pass"}]}
        task["envelope_receipt"] = "r" * 32
        task["attempts"][0]["checks"] = [
            {"id": "c1", "exit_status": 1, "passed": False, "envelope_receipt": "r" * 32},
            {"id": "c2", "exit_status": 0, "passed": True, "envelope_receipt": "r" * 32}]
        task.update(fields)
        task = {key: value for key, value in task.items() if value is not None}
        self.seed(task)
        return task

    def test_a_save_accepts_an_envelope_v1_task_only_as_the_accepted_command_does(self):
        def checks(*rows):
            return [{"number": 1, "nonce": "1" * 16, "pane": "w5:p5", "created_at": "2026-12-01T00:00:00+00:00",
                     "checks": [{"id": f"c{n}", "exit_status": code, "passed": code == 0, "envelope_receipt": receipt}
                                for n, (code, receipt) in enumerate(rows)]}]

        receipt = "r" * 32
        refused = {
            "no envelope": {"envelope": None},
            "empty envelope": {"envelope": {}},
            "envelope not done": {"envelope": {"status": "failed", "criteria": [{"criterion": "a", "status": "pass"}]}},
            "criterion not passed": {"envelope": {"status": "done", "criteria": [{"criterion": "a", "status": "fail"}]}},
            "no check": {"attempts": checks()},
            "last check failed": {"attempts": checks((0, receipt), (1, receipt))},
            "check of an earlier envelope": {"attempts": checks((0, "q" * 32))},
            "no receipt": {"envelope_receipt": None}}
        for number, (name, fields) in enumerate(refused.items(), 0x350):
            before = self.reviewed(number, **fields)
            with self.subTest(name), self.assertRaises(Rejected):
                self.save(before, next_state(before, "accepted"), 2)
            self.assertEqual(self.held(tid(number)), (before, 2))
        before = self.reviewed(0x360, envelope=None)
        with self.assertRaises(Rejected):   # nor by leaving the contract in the same write
            self.save(before, next_state(before, "accepted", contract="legacy"), 2)
        before = self.reviewed(0x361)
        after = next_state(before, "accepted")
        self.save(before, after, 2)
        self.assertEqual(self.held(tid(0x361)), (after, 3))

    def test_a_save_accepts_a_failed_envelope_only_with_the_owner_waiver_it_records(self):
        failed = {"status": "failed", "criteria": [{"criterion": "a", "status": "fail"}]}
        waiver = {"owner": OWNER, "reason": "good enough", "acceptance": ["a"], "envelope": failed}
        for number, envelope, waived in ((0x370, failed, True), (0x371, None, False)):
            before = self.reviewed(number, envelope=envelope)
            after = next_state(before, "accepted")
            after["history"][-1]["owner_waiver"] = waiver
            with self.subTest(envelope=envelope):
                if waived:
                    self.save(before, after, 2)
                    self.assertEqual(self.held(tid(number)), (after, 3))
                else:   # the accepted command needs a received envelope even with a waiver
                    with self.assertRaises(Rejected):
                        self.save(before, after, 2)
        # A waiver recorded by an earlier entry does not cover this acceptance.
        stored = base_task(tid(0x372), "reviewing", attempts=1, contract="envelope-v1", envelope=failed)
        stored["history"][-1]["owner_waiver"] = waiver
        self.seed(stored)
        with self.assertRaises(Rejected):
            self.save(stored, next_state(stored, "accepted"), 2)

    def test_a_save_accepts_a_read_only_review_without_a_check(self):
        attempt = {"number": 1, "nonce": "1" * 16, "pane": "w5:p5", "created_at": "2026-12-01T00:00:00+00:00"}
        failed = {**attempt, "checks": [{"id": "c1", "exit_status": 1, "passed": False, "envelope_receipt": "r" * 32}]}
        review = {"workspace_mode": "repository_read", "task_kind": "review", "attempts": [attempt]}
        for number, (name, fields, accepted) in enumerate((
                ("review", review, True),
                ("review by topic", {**review, "task_kind": None, "topic": "Code review of PR 7"}, True),
                ("read-only, not a review", {**review, "task_kind": "investigation"}, False),
                ("review that may write", {**review, "workspace_mode": "repository_write"}, False),
                ("review with a failed check", {**review, "attempts": [failed]}, False),
                ("review without an envelope", {**review, "envelope": None}, False)), 0x380):
            before = self.reviewed(number, **fields)
            after = next_state(before, "accepted")
            with self.subTest(name):
                if accepted:
                    self.save(before, after, 2)
                    self.assertEqual(self.held(tid(number)), (after, 3))
                else:
                    with self.assertRaises(Rejected):
                        self.save(before, after, 2)
        before = self.reviewed(0x38f, task_kind="build", workspace_mode="repository_read", attempts=[attempt])
        with self.assertRaises(Rejected):   # nor by becoming a review in the same write
            self.save(before, next_state(before, "accepted", task_kind="review"), 2)

    def test_a_save_accepts_owner_deferred_criteria_only_as_the_controller_verified_them(self):
        receipt = "r" * 32
        envelope = {"status": "done", "criteria": [{"criterion": "a", "status": "pass"},
                                                   {"criterion": "b", "status": "unverified"}]}
        deferred = {"owner": OWNER, "reason": "later", "criteria": ["b"], "receipt": receipt}
        good = {"envelope": envelope, "deferred": deferred, "covers": ["b"], "exit": 0, "noted": True, "check": "c1"}
        for number, (name, change) in enumerate({
                "verified": {}, "not recorded as verified": {"noted": False}, "not covered by the check": {"covers": []},
                "failed check": {"exit": 1}, "another check cited": {"check": "c9"},
                "deferral of an earlier envelope": {"deferred": {**deferred, "receipt": "q" * 32}},
                "no deferral": {"deferred": None},
                "a failed criterion": {"envelope": {"status": "done", "criteria": [{"criterion": "b", "status": "fail"}]}},
                "another unverified criterion": {"envelope": {"status": "done", "criteria": [
                    *envelope["criteria"], {"criterion": "c", "status": "unverified"}]}}}.items(), 0x390):
            case = {**good, **change}
            before = self.reviewed(number, envelope=case["envelope"], envelope_deferred=case["deferred"], attempts=[
                {"number": 1, "nonce": "1" * 16, "pane": "w5:p5", "created_at": "2026-12-01T00:00:00+00:00",
                 "checks": [{"id": "c1", "exit_status": case["exit"], "passed": case["exit"] == 0,
                             "envelope_receipt": receipt, "covers": case["covers"]}]}])
            after = next_state(before, "accepted")
            if case["noted"]:
                after["history"][-1]["controller_verified"] = {
                    "criteria": ["b"], "check": case["check"], "deferral": case["deferred"] or deferred}
            with self.subTest(name):
                if name == "verified":
                    self.save(before, after, 2)
                    self.assertEqual(self.held(tid(number)), (after, 3))
                else:
                    with self.assertRaises(Rejected):
                        self.save(before, after, 2)

    def test_a_save_hands_a_task_only_to_a_controller_that_holds_a_lease(self):
        first, seq = self.saved(tid(86))
        handed = next_state(first, owner=OTHER)
        with self.assertRaises(Rejected) as caught:
            self.save(first, handed, seq)
        self.assertEqual(caught.exception.reason, "the target controller holds no lease")
        self.assertEqual(self.held(tid(86)), (first, seq))
        epoch = self.ledger.claim_lease(OTHER)
        self.save(first, handed, seq)
        self.assertEqual(self.held(tid(86)), (handed, seq + 1))
        done = next_state(handed, "cancelled")
        self.save(handed, done, seq + 1, actor=OTHER, epoch=epoch)   # the new owner goes on
        self.assertEqual(self.held(tid(86)), (done, seq + 2))

    def test_a_save_whose_new_owner_loses_the_lease_between_plan_and_commit_is_planned_again(self):
        first, seq = self.saved(tid(87))
        self.ledger.claim_lease(OTHER)
        key = model.lease_key(OTHER)
        racer = self.make_ledger(RaceStore(self.store, lambda: self.store.transact([Delete(key, Present())])))
        with self.assertRaises(Rejected) as caught:
            racer.submit(self.save_command(first, next_state(first, owner=OTHER), seq))
        self.assertEqual(caught.exception.reason, "the target controller holds no lease")
        self.assertEqual(self.held(tid(87)), (first, seq))

    def test_a_save_on_a_seq_the_task_has_not_reached_is_refused(self):
        first, seq = self.saved(tid(88))
        for ahead in (seq + 1, seq + 100, 2 ** 63):
            with self.subTest(ahead=ahead), self.assertRaises(Conflict) as caught:
                self.save(first, next_state(first, "cancelled"), ahead)
            self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("conflict", seq))
        with self.assertRaises(Conflict) as caught:
            self.save(None, base_task(tid(89)), 1)   # the service holds no such task: only 0 creates it
        self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("conflict", 0))
        self.assertEqual(self.held(tid(88)), (first, seq))
        self.assertIsNone(self.ledger.head(tid(89)))

    def test_a_saved_task_starts_queued(self):
        with self.assertRaises(Rejected):
            self.save(None, base_task(tid(82), "accepted"), 0)
        self.assertIsNone(self.ledger.head(tid(82)))
        self.assertGreater(self.saved(tid(82))[1], 0)

    def test_a_lost_save_answer_is_replayed(self):
        first, seq = self.saved(tid(83))
        second = next_state(first, "needs-user")
        command = self.save_command(first, second, seq)
        # Every in-process retry fails too: the caller gets no answer although the first try committed.
        lost = FaultyItemStore(self.store, [("after", Unavailable("region"))])
        with self.assertRaises(Unavailable):
            self.make_ledger(lost).submit(command)
        again = self.ledger.submit(command)
        self.assertEqual((again.seq, again.replayed), (seq + 1, True))
        self.assertEqual(self.held(tid(83)), (second, seq + 1))

    def test_save_duplicate_linear_child_is_rejected_not_busy(self):
        first, seq = self.saved(tid(0x420), linear=linear_link("ABC-900", "ABC-901"))
        existing, existing_seq = self.saved(tid(0x421))
        counted = CountingStore(self.store)
        ledger = self.make_ledger(counted)

        duplicate_commands = [
            ("save new duplicate child",
             self.save_command(None, base_task(tid(0x422), linear=linear_link("ABC-900", "ABC-902")), 0)),
            ("save update duplicate child",
             self.save_command(existing, next_state(existing, linear=linear_link("ABC-900", "ABC-902")), existing_seq)),
            ("mirror new duplicate child",
             self.mirror_command(None, base_task(tid(0x423), linear=linear_link("ABC-900", "ABC-902")))),
            ("mirror update duplicate child",
             self.mirror_command(existing, next_state(existing, linear=linear_link("ABC-900", "ABC-902")))),
        ]
        for label, command in duplicate_commands:
            with self.subTest(case=label):
                with self.assertRaises(Rejected) as caught:
                    ledger.submit(command)
                self.assertEqual(caught.exception.reason, "Linear child already belongs to a task")
                self.assertEqual(counted.transacts, 0)

        self.assertIsNone(self.ledger.head(tid(0x422)))
        self.assertIsNone(self.ledger.head(tid(0x423)))
        self.assertEqual(self.held(tid(0x421)), (existing, existing_seq))
        self.assertEqual(self.store.get(*model.linear_child_key("ABC-900"))["task"], tid(0x420))

        overlap_commands = [
            ("save parent used as child",
             self.save_command(None, base_task(tid(0x424), linear=linear_link("ABC-901", "ABC-909")), 0)),
            ("mirror parent used as child",
             self.mirror_command(None, base_task(tid(0x425), linear=linear_link("ABC-901", "ABC-909")))),
            ("save child used as parent",
             self.save_command(None, base_task(tid(0x426), linear=linear_link("ABC-909", "ABC-900")), 0)),
            ("mirror child used as parent",
             self.mirror_command(None, base_task(tid(0x427), linear=linear_link("ABC-909", "ABC-900")))),
        ]
        for label, command in overlap_commands:
            with self.subTest(case=label):
                with self.assertRaises(Rejected) as caught:
                    ledger.submit(command)
                self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")
                self.assertEqual(counted.transacts, 0)

        for number in range(0x424, 0x428):
            self.assertIsNone(self.ledger.head(tid(number)))

        updated = next_state(first, "needs-user", linear={**first["linear"], "state": "In Progress"})
        seq = self.save(first, updated, seq).seq
        self.assertEqual(self.held(tid(0x420)), (updated, seq))
        synced = next_state(updated, linear={**updated["linear"], "state": "Done"})
        seq = self.ledger.submit(self.mirror_command(updated, synced)).seq
        self.assertEqual(self.held(tid(0x420)), (synced, seq))

        sibling, _ = self.saved(tid(0x428), linear=linear_link("ABC-902", "ABC-901"))
        self.assertEqual(self.ledger.task(tid(0x428)), sibling)
        self.assertEqual(self.store.get(*model.linear_parent_key("ABC-901"))["tasks"], [tid(0x420), tid(0x428)])

    def test_save_linear_races_reject_the_loser_not_busy(self):
        rival = self.make_ledger(self.store)

        with self.subTest(race="duplicate child"):
            racer = self.make_ledger(RaceStore(
                self.store,
                lambda: rival.submit(self.save_command(None, base_task(tid(0x430), linear=linear_link("ABC-910", "ABC-911")), 0))))
            with self.assertRaises(Rejected) as caught:
                racer.submit(self.save_command(None, base_task(tid(0x431), linear=linear_link("ABC-910", "ABC-912")), 0))
            self.assertEqual(caught.exception.reason, "Linear child already belongs to a task")
            self.assertIsNone(self.ledger.head(tid(0x431)))
            self.assertEqual(self.store.get(*model.linear_child_key("ABC-910"))["task"], tid(0x430))

        with self.subTest(race="parent used as child"):
            racer = self.make_ledger(RaceStore(
                self.store,
                lambda: rival.submit(self.save_command(None, base_task(tid(0x432), linear=linear_link("ABC-921", "ABC-920")), 0))))
            with self.assertRaises(Rejected) as caught:
                racer.submit(self.save_command(None, base_task(tid(0x433), linear=linear_link("ABC-920", "ABC-925")), 0))
            self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")
            self.assertIsNone(self.ledger.head(tid(0x433)))

        with self.subTest(race="child used as parent"):
            racer = self.make_ledger(RaceStore(
                self.store,
                lambda: rival.submit(self.save_command(None, base_task(tid(0x434), linear=linear_link("ABC-930", "ABC-931")), 0))))
            with self.assertRaises(Rejected) as caught:
                racer.submit(self.save_command(None, base_task(tid(0x435), linear=linear_link("ABC-935", "ABC-930")), 0))
            self.assertEqual(caught.exception.reason, "Linear parent and child roles must not overlap")
            self.assertIsNone(self.ledger.head(tid(0x435)))

    # ---------------------------------------------------------------------------------------------------
    # lease claims and reads (M9 plan 4.1)

    def test_a_lost_lease_answer_is_replayed(self):
        lost = self.make_ledger(FaultyItemStore(self.store, [("after", Unavailable("network"))]))
        taken = lost.lease(OWNER, "h", self.epoch, "claim-0001")
        self.assertEqual((taken.epoch, taken.replayed), (self.epoch + 1, True))
        resent = self.ledger.lease(OWNER, "h", self.epoch, "claim-0001")
        self.assertEqual((resent.epoch, resent.replayed), (self.epoch + 1, True))
        self.assertEqual(self.store.get(*model.lease_key(OWNER))["epoch"], self.epoch + 1)
        following = self.ledger.lease(OWNER, "h", self.epoch + 1, "claim-0002")
        self.assertEqual((following.epoch, following.replayed), (self.epoch + 2, False))

    def test_a_replaced_claim_never_takes_the_lease_back(self):
        takeovers = {"claim": lambda: self.ledger.lease(REMOTE, request_id="rival-" + uuid.uuid4().hex[:12]),
                     "plain": lambda: self.ledger.claim_lease(REMOTE)}
        for name, takeover in takeovers.items():
            for expected in (None, "held"):
                with self.subTest(takeover=name, expected=expected):
                    lease = self.store.get(*model.lease_key(REMOTE))
                    known = (lease["epoch"] if lease else 0) if expected else None
                    request = "claim-" + uuid.uuid4().hex[:12]
                    mine = self.ledger.lease(REMOTE, expected_epoch=known, request_id=request)
                    takeover()
                    with self.assertRaises(Conflict) as caught:
                        self.ledger.lease(REMOTE, expected_epoch=known, request_id=request)
                    self.assertEqual((caught.exception.reason, caught.exception.current_seq),
                                     ("lease_superseded", mine.epoch + 1))
                    self.assertEqual(self.store.get(*model.lease_key(REMOTE))["epoch"], mine.epoch + 1)

    def test_a_claim_replaced_many_takeovers_ago_is_still_refused(self):
        first = self.ledger.lease(REMOTE, request_id="claim-first")
        for count in range(1, 33):   # 32 replaced claims are remembered
            taken = self.ledger.lease(REMOTE, request_id=f"claim-{count:04d}")
            if count in (2, 3, 32):
                with self.subTest(takeovers=count), self.assertRaises(Conflict) as caught:
                    self.ledger.lease(REMOTE, request_id="claim-first")
                self.assertEqual((caught.exception.reason, caught.exception.current_seq),
                                 ("lease_superseded", taken.epoch))
        self.assertEqual(self.store.get(*model.lease_key(REMOTE))["epoch"], first.epoch + 32)

    def test_racing_resends_of_one_claim_take_the_lease_once(self):
        rival = self.make_ledger(self.store)
        racer = self.make_ledger(RaceStore(
            self.store, lambda: rival.lease(OWNER, "h", self.epoch, "claim-0003")))
        taken = racer.lease(OWNER, "h", self.epoch, "claim-0003")
        self.assertEqual((taken.epoch, taken.replayed), (self.epoch + 1, True))
        self.assertEqual(self.store.get(*model.lease_key(OWNER))["epoch"], self.epoch + 1)

    def test_two_racing_claims_exactly_one_wins(self):
        rival = self.make_ledger(self.store)   # the same holder in the same second: only the claims differ
        racer = self.make_ledger(RaceStore(
            self.store, lambda: rival.lease(OWNER, "h", self.epoch, "claim-0004")))
        with self.assertRaises(Conflict) as caught:
            racer.lease(OWNER, "h", self.epoch, "claim-0005")
        self.assertEqual((caught.exception.reason, caught.exception.current_seq), ("lease_superseded", self.epoch + 1))

    def test_record_carries_the_seq_and_digest_of_the_task(self):
        first, seq = self.saved(tid(84))
        self.assertEqual(self.ledger.record(tid(84)),
                         {"task_id": tid(84), "seq": seq, "sha256": model.task_digest(first), "task": first})
        second = next_state(first, "needs-user")
        self.save(first, second, seq)
        record = self.ledger.record(tid(84))
        self.assertEqual((record["seq"], record["sha256"]), (self.seq(tid(84)), model.task_digest(second)))
        with self.assertRaises(Rejected):
            self.ledger.record(tid(85))

    def test_a_record_read_while_the_task_changes_names_the_seq_of_the_task_it_carries(self):
        first, seq = self.saved(tid(90))
        second = next_state(first, "needs-user")
        rival = self.make_ledger(self.store)
        reader = self.make_ledger(ReadRaceStore(self.store, lambda: rival.submit(self.save_command(first, second, seq))))
        self.assertEqual(reader.record(tid(90)),
                         {"task_id": tid(90), "seq": seq, "sha256": model.task_digest(first), "task": first})
        self.assertEqual(self.held(tid(90)), (second, seq + 1))   # the rival did commit in between

    def test_task_list_after_the_last_possible_id_is_an_empty_page(self):
        self.new(tid(0x411))
        for after in ("\U0010ffff", "\U0010ffffa", "\U0010ffff\U0010ffff", "\U0010ffff" * 32):
            with self.subTest(after=ascii(after)):
                self.assertEqual(self.ledger.task_list(after), {"tasks": [], "next": None})
        self.assertEqual(self.ledger.task_list("0"), {"tasks": [tid(0x411)], "next": None})

    def test_task_list_pages_through_every_task_in_id_order(self):
        ids = [tid(number) for number in (0x405, 0x401, 0x403, 0x402, 0x404)]
        for task_id in ids:
            self.new(task_id)
        self.assertEqual(self.ledger.task_list(), {"tasks": sorted(ids), "next": None})
        self.assertEqual(self.ledger.task_list(limit=5), {"tasks": sorted(ids), "next": None})
        pages, after = [], None
        while not pages or after is not None:
            page = self.ledger.task_list(after, 2)
            pages.append(page["tasks"])
            after = page["next"]
        self.assertEqual(pages, [[tid(0x401), tid(0x402)], [tid(0x403), tid(0x404)], [tid(0x405)]])

    def test_a_limited_query_counts_only_the_rows_it_returns(self):
        past = int(self.clock.now) - 5
        rows = [Put({"pk": "Q", "sk": f"{n:02d}", **({"ttl": past} if n in range(2, 8) else {})}, Absent())
                for n in range(1, 12)]
        self.store.transact(rows)
        self.assertEqual([i["sk"] for i in self.store.query("Q", limit=3)], ["01", "08", "09"])
        self.assertEqual([i["sk"] for i in self.store.query("Q", start="01", limit=2)], ["08", "09"])
        backwards = self.store.query("Q", start="00", end="11", limit=2, reverse=True)
        self.assertEqual([i["sk"] for i in backwards], ["10", "09"])
        self.assertEqual([i["sk"] for i in self.store.query("Q", start="08", limit=9)], ["09", "10", "11"])

    # ---------------------------------------------------------------------------------------------------
    # Skills records: one item per received attempt, listed by the month the attempt was created in

    def records(self, month="2026-12"):
        return self.ledger.skills_records(month)["records"]

    def attempted(self, task_id, attempts=3):
        self.seed(base_task(task_id, "needs-user", attempts=attempts))

    def test_skills_record_is_stored_once_per_attempt(self):
        task_id = tid(0x501)
        self.attempted(task_id)
        first = skills_record(task_id, 1)
        posted = self.ledger.skills_record(OWNER, first)
        self.assertEqual((posted.existing, posted.applied), (False, True))
        again = self.ledger.skills_record(OWNER, dict(reversed(first.items())))   # a resend, its keys in another order
        self.assertEqual((again.key, again.existing, again.applied), (posted.key, True, False))
        self.assertEqual(self.records(), [first])
        second = skills_record(task_id, 1, received_at="2027-01-05T00:00:00+00:00", gate="waived", counts=None)
        self.assertTrue(self.ledger.skills_record(OWNER, second).applied)
        self.assertEqual(self.records(), [second])   # received again a month later: the same item
        self.assertEqual(self.records("2027-01"), [])
        other = skills_record(task_id, 2)
        self.ledger.skills_record(OWNER, other)
        self.assertEqual(self.records(), [second, other])

    def test_an_older_receive_does_not_replace_a_newer_record(self):
        task_id = tid(0x502)
        self.attempted(task_id)
        newer = skills_record(task_id, 1, received_at="2026-12-02T09:00:01+00:00")
        self.ledger.skills_record(OWNER, newer)
        # The second one is later as text and earlier as a time.
        for at in ("2026-12-02T09:00:00+00:00", "2026-12-02T10:00:00+09:00"):
            with self.subTest(at=at):
                posted = self.ledger.skills_record(OWNER, skills_record(task_id, 1, received_at=at, host="late"))
                self.assertEqual((posted.existing, posted.applied), (True, False))
                self.assertEqual(self.records(), [newer])
        with self.assertRaises(Conflict):   # one time, two bodies: neither is the newer one
            self.ledger.skills_record(OWNER, {**newer, "host": "other"})
        self.assertEqual(self.records(), [newer])

    def test_an_older_receive_that_loses_the_race_does_not_replace_the_newer_record(self):
        for number, seeded in ((0x503, False), (0x504, True)):
            with self.subTest(seeded=seeded):
                task_id = tid(number)
                self.attempted(task_id)
                if seeded:
                    self.ledger.skills_record(OWNER, skills_record(task_id, received_at="2026-12-02T00:00:00+00:00"))
                older = skills_record(task_id, received_at="2026-12-02T00:00:01+00:00", host="older")
                newer = skills_record(task_id, received_at="2026-12-02T00:00:02+00:00", host="newer")
                racing = self.make_ledger(RaceStore(self.store, lambda: self.ledger.skills_record(OWNER, newer)))
                self.assertFalse(racing.skills_record(OWNER, older).applied)
                self.assertEqual([record for record in self.records() if record["task_id"] == task_id], [newer])

    def test_two_first_records_of_a_month_are_both_stored(self):
        one, two = tid(0x505), tid(0x506)
        for task_id in (one, two):
            self.attempted(task_id)
        racing = self.make_ledger(RaceStore(self.store, lambda: self.ledger.skills_record(OWNER, skills_record(two))))
        self.assertTrue(racing.skills_record(OWNER, skills_record(one)).applied)
        self.assertEqual([record["task_id"] for record in self.records()], [one, two])

    def test_a_record_from_another_owner_is_refused(self):
        task_id = tid(0x507)
        self.attempted(task_id)
        with self.assertRaises(Rejected):
            self.ledger.skills_record(OTHER, skills_record(task_id))
        with self.assertRaises(Rejected):
            self.ledger.skills_record(OWNER, skills_record(tid(0x5ff)))   # no such task
        self.ledger.claim_lease(OTHER)
        handoff = self.cmd("handoff", task_id, None, to=OTHER, evidence=["e"])
        racing = self.make_ledger(RaceStore(self.store, lambda: self.ledger.submit(handoff)))
        with self.assertRaises(Rejected):   # the task changed hands between the read and the commit
            racing.skills_record(OWNER, skills_record(task_id))
        self.assertEqual(self.ledger.head(task_id)["owner"], OTHER)
        self.assertEqual(self.records(), [])
        self.assertTrue(self.ledger.skills_record(OTHER, skills_record(task_id)).applied)

    def test_a_record_with_a_path_field_is_refused(self):
        task_id = tid(0x508)
        self.attempted(task_id)
        good = skills_record(task_id)
        entry, waiver = good["entries"][0], good["waivers"][0]
        for name, bad in (("entry", {"entries": [{**entry, "path": "/srv/someone/SKILL.md"}]}),
                          ("record", {"path": "/srv/someone"}),
                          ("waiver", {"waivers": [{**waiver, "refused": ["/srv/someone/brief-1.md"]}]})):
            with self.subTest(name), self.assertRaises(Rejected):
                self.ledger.skills_record(OWNER, {**good, **bad})
        self.assertEqual(self.records(), [])
        self.assertTrue(self.ledger.skills_record(OWNER, good).applied)

    def test_a_record_of_an_attempt_the_task_does_not_have_is_refused(self):
        task_id, untried = tid(0x50a), tid(0x50b)
        self.attempted(task_id, 2)
        self.new(untried)
        for name, attempt in ((task_id, 3), (task_id, 9999), (untried, 1)):
            with self.subTest(task=name, attempt=attempt), self.assertRaises(Rejected):
                self.ledger.skills_record(OWNER, skills_record(name, attempt))
        self.assertEqual(self.records(), [])
        for attempt in (1, 2):   # the latest attempt, and an earlier one that is recorded late
            self.assertTrue(self.ledger.skills_record(OWNER, skills_record(task_id, attempt)).applied)

    def test_the_month_is_the_utc_month_of_the_attempt(self):
        task_id = tid(0x50c)
        self.attempted(task_id, 5)
        for attempt, created, month in ((1, "2026-12-01T08:59:59+09:00", "2026-11"),
                                        (2, "2026-12-31T19:00:00-05:00", "2027-01"),
                                        (3, "2026-12-01T00:00:00Z", "2026-12"),
                                        (4, "2026-10-01T00:00:00.5Z", "2026-10"),
                                        (5, "2026-10-01T08:59:59.1234567+09:00", "2026-09")):
            with self.subTest(created=created):
                record = skills_record(task_id, attempt, attempt_created_at=created)
                self.ledger.skills_record(OWNER, record)
                self.assertEqual(self.records(month), [record])
        # One instant written with two offsets is one attempt: the second receive replaces the first.
        again = skills_record(task_id, 1, attempt_created_at="2026-11-30T23:59:59+00:00",
                              received_at="2026-12-03T00:00:00+00:00")
        self.assertTrue(self.ledger.skills_record(OWNER, again).applied)
        self.assertEqual(self.records("2026-11"), [again])
        with self.assertRaises(Rejected):   # the UTC time is before year 1
            self.ledger.skills_record(OWNER, {**again, "attempt_created_at": "0001-01-01T00:00:00+09:00"})

    def test_a_malformed_record_is_refused(self):
        task_id = tid(0x509)
        self.attempted(task_id, 5)
        good = skills_record(task_id)
        bad = [{key: value for key, value in good.items() if key != left} for left in good]
        bad += [{**good, **fields} for fields in (
            {"schema": "skills-record-v2"}, {"task_id": task_id.upper() + "x"}, {"attempt": 0}, {"attempt": True},
            {"attempt": 10000}, {"attempt_created_at": "2026-13-01T00:00:00+00:00"}, {"attempt_created_at": "2026-12"},
            {"received_at": "2026-12-02T00:00:00"}, {"received_at": None}, {"line_sha": "short"}, {"host": ""},
            {"host": "/srv/someone"}, {"gate": "open"}, {"gate": []}, {"waivers": None}, {"waivers": ["w"]},
            {"counts": {"used": 1}}, {"counts": {**good["counts"], "used": -1}}, {"counts": {**good["counts"], "used": True}},
            {"entries": {}}, {"entries": ["e"]}, {"entries": [{"skill": "tdd"}]}, {"entries": [{"status": "done"}]},
            {"entries": [{"status": "used", "reason": 1}]}, {"entries": [{"status": "used", "reason": "x" * 20000}]})]
        for record in bad:
            with self.subTest(record=str(record)[:200]), self.assertRaises(Rejected):
                self.ledger.skills_record(OWNER, record)
        with self.assertRaises(SecretDetected) as caught:
            self.ledger.skills_record(OWNER, {**good, "entries": [
                {"status": "missing", "situation": "AKIA" + "ABCDEFGHIJKLMNOP"}]})
        self.assertNotIn("AKIA", str(caught.exception))
        self.assertEqual(self.records(), [])
        for fields in ({"line_sha": None}, {"gate": None}, {"gate": "pending"}, {"counts": None}, {"entries": []}):
            with self.subTest(fields=fields):
                record = {**good, **fields, "attempt": len(self.records()) + 1}
                self.assertTrue(self.ledger.skills_record(OWNER, record).applied)

    def test_skills_records_pages_through_a_month(self):
        ids = [tid(number) for number in (0x513, 0x511, 0x512)]
        for task_id in ids:
            self.attempted(task_id)
            for attempt in (2, 1):
                self.ledger.skills_record(OWNER, skills_record(task_id, attempt))
        self.ledger.skills_record(OWNER, skills_record(ids[0], 3, attempt_created_at="2026-11-30T23:59:59+00:00"))
        want = [(task_id, attempt) for task_id in sorted(ids) for attempt in (1, 2)]
        self.assertEqual([(r["task_id"], r["attempt"]) for r in self.records()], want)
        self.assertEqual([r["attempt"] for r in self.records("2026-11")], [3])
        for limit in (1, 4, 5, 6, 100):
            with self.subTest(limit=limit):
                found, sizes, after = [], [], None
                while not sizes or after is not None:
                    page = self.ledger.skills_records("2026-12", after, limit)
                    found += [(r["task_id"], r["attempt"]) for r in page["records"]]
                    sizes.append(len(page["records"]))
                    after = page["next"]
                self.assertEqual(found, want)
                self.assertEqual(sizes, [limit] * (6 // limit) + ([6 % limit] if 6 % limit else []))
        for month, after, limit in (("2026-13", None, 1), ("2026", None, 1), (None, None, 1), ("2026-12", "", 1),
                                    ("2026-12", "\U0010ffff", 1), ("2026-12", None, 0), ("2026-12", None, 101),
                                    ("2026-12", None, True)):
            with self.subTest(month=month, after=ascii(after), limit=limit), self.assertRaises(Rejected):
                self.ledger.skills_records(month, after, limit)

    # ---------------------------------------------------------------------------------------------------
    # Faults

    def test_a_lost_answer_to_a_skills_record_is_resolved_by_the_stored_one(self):
        task_id = tid(0x521)
        self.attempted(task_id)
        lost = self.make_ledger(FaultyItemStore(self.store, [("after", Unavailable("network"))]))
        self.assertTrue(lost.skills_record(OWNER, skills_record(task_id)).existing)
        self.assertEqual(self.records(), [skills_record(task_id)])

    def test_transient_faults_are_retried_at_most_three_times(self):
        task_id = tid(60)
        self.new(task_id)
        busy = [Unavailable("busy"), Unavailable("throttled"), Cancelled(["TransactionConflict"])]
        flaky = self.make_ledger(FaultyItemStore(self.store, busy))
        flaky.submit(self.cmd("update", task_id, None, state="needs-user", note="n"))
        self.assertEqual(self.ledger.task(task_id)["state"], "needs-user")
        stuck = self.make_ledger(FaultyItemStore(self.store, [Unavailable("busy")] * 4))
        with self.assertRaises(Unavailable):
            stuck.submit(self.cmd("update", task_id, None, state="cancelled", note="n"))
        self.assertEqual(self.ledger.task(task_id)["state"], "needs-user")

    def test_crash_between_transact_and_response_is_resolved_by_the_request_item(self):
        task_id = tid(61)
        self.new(task_id)
        crashing = self.make_ledger(FaultyItemStore(self.store, [("after", Unavailable("network"))]))
        result = crashing.submit(self.cmd("update", task_id, None, request="crash", state="needs-user", note="n"))
        self.assertTrue(result.replayed)
        self.assertEqual(result.seq, 2)
        self.assertEqual(len(self.store.query("T#" + task_id, prefix="EV#")), 2)


def _endpoint_reason():
    if not ENDPOINT:
        return "COS_LEDGER_DYNAMODB_ENDPOINT is not set"
    from urllib.parse import urlsplit
    parts = urlsplit(ENDPOINT)
    try:
        socket.create_connection((parts.hostname, parts.port or 80), timeout=2).close()
    except OSError as error:
        return f"DynamoDB Local at {ENDPOINT} is unreachable: {error}"
    return None


class SqliteConformance(ConformanceCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real_connect = socket.socket.connect

        def refuse(*_args, **_kwargs):
            raise AssertionError("the SQLite backend must not use the network")

        socket.socket.connect = refuse

    @classmethod
    def tearDownClass(cls):
        socket.socket.connect = cls.real_connect

    def make_store(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        store = SqliteItemStore(Path(self.directory.name) / "ledger.sqlite3", clock=self.clock)
        self.addCleanup(store.close)
        return store


class WorkConfigSqliteConformance(SqliteConformance):
    """The suite on the store a work-boundary client config selects through ledger_store.open() (M4w)."""

    def make_store(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = Path(self.directory.name)
        root = base / "chief-of-staff"
        config = base / "config.json"
        config.write_text(json.dumps({"schema": 1, "boundary": "work", "backend": "sqlite",
                                      "path": str(base / "cos-ledger" / "ledger.sqlite3"), "ledger_root": str(root)}))
        SqliteItemStore(base / "cos-ledger" / "ledger.sqlite3").close()   # open() never creates it
        store = ledger_store.open(root, client_config=config)
        self.assertIsInstance(store, sqlite_store.SqliteStore)
        self.addCleanup(store.close)
        store.items.clock = self.clock   # the suite moves time through its own clock (ttl, feed windows)
        return store.items


REASON = _endpoint_reason()
if REASON:
    print(f"test_ledger_conformance: dynamodb-local fixture skipped: {REASON}", file=sys.stderr)


@unittest.skipIf(REASON, REASON or "")
class DynamoLocalConformance(ConformanceCases, unittest.TestCase):
    def make_store(self):
        store = DynamoItemStore("conformance-" + uuid.uuid4().hex[:12], endpoint=ENDPOINT, clock=self.clock)
        store.create_table()
        self.addCleanup(store.delete_table)
        return store


if __name__ == "__main__":
    unittest.main()

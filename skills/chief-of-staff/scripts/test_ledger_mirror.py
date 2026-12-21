"""The kernel's `mirror` command (design 13, M6 dual write) and the client request that carries it.

Files are authoritative in dual mode: the service must end up holding exactly the task.json the files hold
(model.render_task of its projection equals the file's bytes), every resend must be idempotent, and a
service that lacks the task or holds another state is brought back by the snapshot fallback. Because a
mirror takes any task field without a lease, these cases also pin what still binds it: only the control
function runs it, only for the caller session's own controllers (lambda_handler._own for the actor,
ledger_model.controller_session for the task's owner before and after), every write sits in one
transaction under the HEAD seq and REQ#-absent conditions, and the payload meets the secret scan and caps."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lambda_handler  # noqa: E402
import ledger_client as client  # noqa: E402
import ledger_core  # noqa: E402
import ledger_model as model  # noqa: E402
from item_store import Absent, All, Eq, Put, SqliteItemStore, Update  # noqa: E402
from ledger_core import Command, LocalLedger  # noqa: E402

ACCOUNT = "123456789012"
TASK = "0123456789abcdef"
OWNER = "/socket#w1:p1"                 # unqualified: the legacy controller host's (lab-dev) id
LEGACY = "lab-dev"                       # the deployment's CONTROLLER_LEGACY_SESSION
OTHER_OWNER = "hc:default#t9"           # another lab-dev controller: same session
MAC_OWNER = "mac.mini#w9:p9"            # a host-qualified id of the mac.mini session
CONTROLLER_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/lab-dev"
MAC_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/mac.mini"
READER_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-reader/lab-dev"
WORKER_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-worker/w.{TASK}.1"
SECRET = "ghp_" + "A1b2C3d4" * 4 + "Zz9Y"


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def render(task):
    return model.render_task(task)


def new_task(owner=OWNER):
    return {"id": TASK, "owner": owner, "topic": "Mirror", "cwd": "/tmp", "scope": "s", "acceptance": ["a"],
            "state": "queued", "max_attempts": 3, "attempts": [], "history": [
                {"at": "2026-12-10T00:00:00+00:00", "state": "queued", "note": "Task created", "evidence": []}],
            "fresh_worker": False, "contract": "legacy", "created_at": "2026-12-10T00:00:00+00:00",
            "last_report": None, "report_pending": False, "updated_at": "2026-12-10T00:00:00+00:00",
            "quota_policy": "legacy", "workspace_mode": "no_repository"}


def step(task, at, **changes):
    after = json.loads(json.dumps(task))
    after.update(changes)
    after["updated_at"] = at
    after["history"].append({"at": at, "state": after["state"], "note": f"to {after['state']}", "evidence": ["e"]})
    return after


def mirror(before, after, command="update"):
    return client.mirror_request(render(before) if before else None, render(after), command)


class Recording:
    """Passes every call to the store and keeps each transaction's operations."""

    def __init__(self, inner):
        self.inner, self.transactions = inner, []

    def transact(self, ops, token=""):
        self.transactions.append(list(ops))
        return self.inner.transact(ops, token)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sqlite = SqliteItemStore(str(Path(directory.name) / "service.sqlite3"))
        self.addCleanup(self.sqlite.close)
        self.store = Recording(self.sqlite)
        self.ledger = LocalLedger(self.store, clock=lambda: 1796860000.0)

    def send(self, entry, fallback=False, **overrides):
        body = {**entry["fallback" if fallback else "arguments"]["command"], **overrides}
        return self.ledger.submit(Command(body["type"], body["task_id"], body["request_id"], body["actor"],
                                          expected_seq=body.get("expected_seq"), payload=body["payload"]))

    def held(self):
        return render(self.ledger.task(TASK))

    def events(self):
        return len(self.sqlite.query("T#" + TASK, prefix="EV#"))


class MirrorKernelTests(Base):
    def test_a_new_task_then_each_write_leaves_the_service_byte_equal_to_the_files(self):
        first = new_task()
        self.assertEqual(self.send(mirror(None, first, "new")).seq, 2)   # imported + one history chunk
        self.assertEqual(self.held(), render(first))
        second = step(first, "2026-12-10T00:00:07+00:00", state="cancelled")
        committed = self.send(mirror(first, second))
        self.assertEqual((committed.seq, committed.replayed), (3, False))
        self.assertEqual(self.held(), render(second))
        head = self.ledger.head(TASK)
        self.assertEqual((head["seq"], head["state"], head["owner"]), (3, "cancelled", OWNER))
        self.assertEqual([i["task"] for i in self.ledger.done(model.task_month(second))], [TASK])
        self.assertEqual(self.ledger.live(OWNER), [])

    def test_a_resend_is_idempotent(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        entry = mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="needs-user"))
        once = self.send(entry)
        again = self.send(entry)
        self.assertTrue(again.replayed)
        self.assertEqual((again.seq, self.events()), (once.seq, once.seq))

    def test_an_event_for_a_task_the_service_lacks_asks_for_the_snapshot(self):
        first = new_task()
        second = step(first, "2026-12-10T00:00:07+00:00", state="needs-user")
        entry = mirror(first, second)
        with self.assertRaises(model.Rejected) as caught:
            self.send(entry)
        self.assertTrue(client._wants_snapshot(caught.exception))
        self.send(entry, fallback=True)
        self.assertEqual(self.held(), render(second))

    def test_a_diverged_service_is_resynced_by_the_snapshot(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        second = step(first, "2026-12-10T00:00:07+00:00", state="needs-user")   # this write was lost
        third = step(second, "2026-12-10T00:00:14+00:00", state="cancelled")
        entry = mirror(second, third)
        with self.assertRaises(model.Conflict) as caught:
            self.send(entry)
        self.assertEqual(caught.exception.reason, "mirror_diverged")
        self.assertTrue(client._wants_snapshot(caught.exception))
        self.send(entry, fallback=True)
        self.assertEqual(self.held(), render(third))
        # The event itself resent later finds the service already there: a no-op, not a refusal.
        self.assertFalse(self.send(entry).response["applied"])

    def test_a_change_that_does_not_reproduce_the_files_is_refused(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        entry = mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="needs-user"))
        entry["arguments"]["command"]["payload"]["event"]["changes"].append(
            {"op": "set", "path": ["topic"], "value": "tampered"})
        with self.assertRaises(model.Rejected) as caught:
            self.send(entry)
        self.assertIn("does not reproduce", str(caught.exception))
        self.assertEqual(self.held(), render(first))

    def test_a_snapshot_that_rewrites_history_is_refused(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        rewritten = step(first, "2026-12-10T00:00:07+00:00", state="needs-user")
        rewritten["history"][0]["note"] = "rewritten"
        entry = mirror(first, rewritten)
        self.assertIn("snapshot", entry["arguments"]["command"]["payload"])   # no event can express it
        with self.assertRaises(model.Rejected):
            self.send(entry)
        self.assertEqual(self.held(), render(first))

    def test_a_long_history_is_split_into_events_that_fit(self):
        task = new_task()
        for index in range(30):
            task["history"].append({"at": "2026-12-10T00:00:00+00:00", "state": "queued", "note": "x" * 4000,
                                    "evidence": [str(index)]})
        committed = self.send(mirror(None, task, "new"))
        self.assertGreater(committed.seq, 2)
        for item in self.sqlite.query("T#" + TASK, prefix="EV#"):
            self.assertLessEqual(len(item["doc"].encode()), model.EVENT_PAYLOAD_LIMIT)
        self.assertEqual(self.held(), render(task))

    def test_a_snapshot_whose_fields_exceed_one_event_is_split_into_events_that_fit(self):
        task = new_task()
        task["quota_selection_history"] = [{"decision": {"issued_at": index}, "note": "x" * 2000}
                                           for index in range(50)]
        self.send(mirror(None, task, "new"))
        for item in self.sqlite.query("T#" + TASK, prefix="EV#"):
            self.assertLessEqual(len(item["doc"].encode()), model.EVENT_PAYLOAD_LIMIT)
        self.assertEqual(self.held(), render(task))

    def test_moving_a_top_level_key_keeps_the_files_key_order(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        second = json.loads(json.dumps(first))
        topic = second.pop("topic")
        second["topic"] = topic + " (renamed)"   # tasks.py pop-and-set moves the key to the end
        second["updated_at"] = "2026-12-10T00:00:07+00:00"
        self.send(mirror(first, second))
        self.assertEqual(self.held(), render(second))

    def test_only_a_mirror_event_may_restate_the_key_order(self):
        with self.assertRaises(model.Rejected):
            model.make_event("update", TASK, 2, request_id="r", actor=OWNER, at="t",
                             changes=[{"op": "order", "path": [], "value": ["id"]}])

    def test_a_mirror_needs_no_lease_and_may_hand_off_inside_the_session(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        handed = step(first, "2026-12-10T00:00:07+00:00", owner=OTHER_OWNER)
        self.send(mirror(first, handed, "handoff"))
        self.assertEqual(self.ledger.head(TASK)["owner"], OTHER_OWNER)
        self.assertEqual([i["task"] for i in self.ledger.live(OTHER_OWNER)], [TASK])
        self.assertEqual(self.ledger.live(OWNER), [])

    def test_expected_seq_is_honoured(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        entry = mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="needs-user"))
        with self.assertRaises(model.Conflict):
            self.send(entry, expected_seq=1)
        self.assertEqual(self.send(entry, expected_seq=2).seq, 3)

    def test_every_write_is_one_transaction_under_head_seq_and_request_absent(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        self.send(mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="needs-user")))
        create, change = self.store.transactions
        for ops, head_condition in ((create, Absent()), (change, All((Eq("seq", 2), Eq("owner", OWNER))))):
            heads = [op for op in ops if getattr(op, "key", None) == model.head_key(TASK)
                     or (isinstance(op, Put) and op.item["sk"] == "HEAD")]
            self.assertEqual(len(heads), 1)
            self.assertEqual(heads[0].cond, head_condition)
            requests = [op for op in ops if isinstance(op, Put) and op.item["sk"].startswith("REQ#")]
            self.assertEqual([op.cond for op in requests], [Absent()])
            events = [op for op in ops if isinstance(op, Put) and op.item["sk"].startswith("EV#")]
            self.assertTrue(events and all(op.cond == Absent() for op in events))
        self.assertIsInstance(change[0], Update)

    def test_the_payload_meets_the_secret_scan_and_the_caps(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        leaked = step(first, "2026-12-10T00:00:07+00:00", topic="token " + SECRET)
        with self.assertRaises(model.SecretDetected):
            self.send(mirror(first, leaked))
        huge = step(first, "2026-12-10T00:00:07+00:00", scope="x" * (70 * 1024))
        entry = mirror(first, huge)
        with self.assertRaises(model.Rejected):          # one event is at most EVENT_PAYLOAD_LIMIT
            self.send(entry)
        huge["scope"] = "x" * (200 * 1024)
        with self.assertRaises(model.Rejected):          # a snapshot is at most MIRROR_SNAPSHOT_LIMIT
            self.send(mirror(first, huge), fallback=True)
        self.assertEqual((self.held(), self.events()), (render(first), 2))
        bad = mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="needs-user"))
        bad["arguments"]["command"]["payload"]["source"] = "x" * 100
        with self.assertRaises(model.Rejected):
            self.send(bad)

    def test_another_sessions_task_and_its_head_stay_untouched(self):
        first = new_task()
        self.send(mirror(None, first, "new"))
        head = self.ledger.head(TASK)
        entry = mirror(first, step(first, "2026-12-10T00:00:07+00:00", state="cancelled"))
        with self.assertRaises(model.Rejected):
            self.send(entry, actor=MAC_OWNER)
        stolen = step(first, "2026-12-10T00:00:07+00:00", owner=MAC_OWNER)
        with self.assertRaises(model.Rejected):           # nor may one hand it to another session
            self.send(mirror(first, stolen, "handoff"))
        with self.assertRaises(model.Rejected):
            self.send(mirror(first, stolen, "handoff"), fallback=True)
        self.assertEqual((self.ledger.head(TASK), self.held(), self.events()), (head, render(first), 2))


def call(store, role, caller, entry, fallback=False):
    body = {"op": "submit", "v": 1, **(entry["fallback"] if fallback else entry["arguments"])}
    event = {"version": "2.0", "rawPath": "/", "body": json.dumps(body), "isBase64Encoded": False,
             "requestContext": {"accountId": ACCOUNT, "http": {"method": "POST"},
                                "authorizer": {"iam": {"userArn": caller, "accountId": ACCOUNT}}}}
    answer = lambda_handler.handle(event, role=role, store=store, log=lambda _line: None, account=ACCOUNT,
                                   legacy_session=LEGACY)
    return answer["statusCode"], json.loads(answer["body"])


class MirrorThroughHandlerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SqliteItemStore(str(Path(directory.name) / "s.sqlite3"))
        self.addCleanup(self.store.close)
        self.first = new_task()
        status, body = call(self.store, "control", CONTROLLER_ARN, mirror(None, self.first, "new"))
        self.assertEqual(status, 200, body)

    def state(self):
        ledger = LocalLedger(self.store)
        return ledger.head(TASK), render(ledger.task(TASK)), len(self.store.query("T#" + TASK, prefix="EV#"))

    def test_the_control_function_runs_it_for_the_owning_session(self):
        self.assertEqual(self.state()[1], render(self.first))
        second = step(self.first, "2026-12-10T00:00:07+00:00", state="needs-user")
        status, body = call(self.store, "control", CONTROLLER_ARN, mirror(self.first, second))
        self.assertEqual((status, body["result"]["seq"]), (200, 3))
        self.assertEqual(self.state()[1], render(second))

    def test_other_roles_functions_and_sessions_get_403_and_change_nothing(self):
        before = self.state()
        entry = mirror(self.first, step(self.first, "2026-12-10T00:00:07+00:00", state="cancelled"))
        for role, caller in (("control", WORKER_ARN), ("control", READER_ARN), ("work", WORKER_ARN),
                             ("work", CONTROLLER_ARN), ("read", READER_ARN), ("read", CONTROLLER_ARN),
                             ("control", MAC_ARN)):
            with self.subTest(role=role, caller=caller):
                status, body = call(self.store, role, caller, entry)
                self.assertEqual((status, body["error"]), (403, "forbidden"))
        self.assertEqual(self.state(), before)

    def test_a_session_cannot_mirror_into_another_sessions_task(self):
        before = self.state()
        # mac.mini names itself as the actor (the handler lets it) but the task is lab-dev's: the kernel refuses.
        for fallback in (False, True):
            entry = mirror(self.first, step(self.first, "2026-12-10T00:00:07+00:00", state="cancelled"))
            entry["arguments"]["command"]["actor"] = entry["fallback"]["command"]["actor"] = MAC_OWNER
            status, body = call(self.store, "control", MAC_ARN, entry, fallback=fallback)
            self.assertEqual((status, body["error"]), (422, "rejected"), body)
        # Nor can lab-dev push its task into mac.mini's controllers.
        status, body = call(self.store, "control", CONTROLLER_ARN,
                            mirror(self.first, step(self.first, "2026-12-10T00:00:07+00:00", owner=MAC_OWNER)))
        self.assertEqual((status, body["error"]), (422, "rejected"), body)
        self.assertEqual(self.state(), before)

    def test_a_secret_is_refused_at_the_boundary(self):
        before = self.state()
        leaked = step(self.first, "2026-12-10T00:00:07+00:00", topic="token " + SECRET)
        status, body = call(self.store, "control", CONTROLLER_ARN, mirror(self.first, leaked))
        self.assertEqual((status, body["error"]), (422, "secret"))
        self.assertEqual(self.state(), before)

    def test_the_kernel_session_rule_agrees_with_the_handler(self):
        ids = [OWNER, OTHER_OWNER, MAC_OWNER, "mac.mini/run/x.sock#p1", "lab-dev#p2", "mac.air#p3", "x#p4",
               "/tmp/sock#w1", "hc:mac.mini#t1", "mac.mini"]
        for session in ("lab-dev", "mac.mini", "mac.air"):
            caller = lambda_handler.Caller("controller", session, legacy_session=LEGACY)
            for owner in ids:
                with self.subTest(session=session, owner=owner):
                    expected = model.controller_session(owner) in ({session} if session != "lab-dev"
                                                                    else {session, None})
                    self.assertEqual(caller.owns(owner), expected)


class MirrorReviewRegressionTests(unittest.TestCase):
    """Review 2fa457780a0140b9 N1, N3, N4 and N5, through the control function as the client sends them.
    The expected answers come from the handler's contract (lambda_handler.py: 422 for a malformed request,
    409 for a stale compare-and-swap input, 500 only for an unexpected error) and from design 13 M6 (a mirror
    never moves a task to another id or session, and the service ends up holding the files' task)."""

    setUp = MirrorThroughHandlerTests.setUp
    state = MirrorThroughHandlerTests.state

    def assert_unchanged(self, before, status, body, expected):
        self.assertEqual(status, expected, body)
        self.assertEqual(self.state(), before)

    def malformed(self):
        """(name, after) pairs: one files write each, whose task the indices cannot be derived from."""
        at = "2026-12-10T00:00:07+00:00"
        no_repo = step(self.first, at)
        no_repo["pr"] = [{"url": "https://github.com/o/r/pull/1", "number": 1}]
        no_owner = step(self.first, at)
        del no_owner["owner"]
        return [("owner int", step(self.first, at, owner=5)), ("owner null", step(self.first, at, owner=None)),
                ("owner removed", no_owner), ("topic int", step(self.first, at, topic=7)),
                ("attempts dict", step(self.first, at, attempts={"number": 1})), ("pr without repo", no_repo),
                ("attempt number text", step(self.first, at, attempts=[{"number": "1", "pane": "w1:p2"}])),
                ("history entry text", {**step(self.first, at), "history": self.first["history"] + ["x"]})]

    def test_n1_a_malformed_task_is_422_never_500_by_event_and_by_snapshot(self):
        before = self.state()
        for name, bad in self.malformed():
            for fallback in (False, True):
                with self.subTest(case=name, fallback=fallback):
                    status, body = call(self.store, "control", CONTROLLER_ARN, mirror(self.first, bad), fallback)
                    self.assert_unchanged(before, status, body, 422)
                    self.assertEqual(body["error"], "rejected")

    def test_n1_a_malformed_new_task_is_422(self):
        for name, bad in self.malformed():
            if name.startswith("owner"):
                continue   # the actor is the new task's owner: the handler judges it before the kernel
            bad = {**bad, "id": "fedcba9876543210"}
            with self.subTest(case=name):
                status, body = call(self.store, "control", CONTROLLER_ARN, mirror(None, bad, "new"))
                self.assertEqual((status, body.get("error")), (422, "rejected"), body)
                self.assertIsNone(LocalLedger(self.store).head("fedcba9876543210"))

    def test_n3_an_event_cannot_move_the_task_to_another_id(self):
        before = self.state()
        other = "bbbbbbbbbbbbbbb2"
        renamed = step(self.first, "2026-12-10T00:00:07+00:00", id=other)
        entry = mirror(self.first, renamed)
        # mirror_request names the task by the after id; the attacker addresses the original task instead.
        for key in ("arguments", "fallback"):
            entry[key]["command"]["task_id"] = TASK
        status, body = call(self.store, "control", CONTROLLER_ARN, entry)
        self.assert_unchanged(before, status, body, 422)
        self.assertIsNone(LocalLedger(self.store).head(other))

    def test_n4_an_older_snapshot_never_rolls_the_service_back(self):
        # Three files states whose writes add no history (ST2 of the review): h0 -> h1 -> h2.
        h1 = {**self.first, "workspace_mode": "repository", "updated_at": "2026-12-10T00:00:07+00:00"}
        h2 = {**h1, "workspace_mode": "no_repository", "topic": "Mirror 2", "updated_at": "2026-12-10T00:00:14+00:00"}
        late = mirror(self.first, h1)    # queued first, delivered last (put back from parked, or clock stepped back)
        for entry in (late, mirror(h1, h2)):
            status, body = call(self.store, "control", CONTROLLER_ARN, entry)
            self.assertEqual(status, 200, body)
        newest = self.state()
        self.assertEqual(newest[1], render(h2))
        # The event itself is a replay now (same request id); its snapshot fallback, with its own id, arrives late.
        status, body = call(self.store, "control", CONTROLLER_ARN, late, fallback=True)
        self.assert_unchanged(newest, status, body, 409)
        self.assertEqual(body["reason"], "mirror_stale")

    def test_n4_a_write_that_never_reached_the_service_is_refused_once_a_later_one_did(self):
        h1 = {**self.first, "workspace_mode": "repository", "updated_at": "2026-12-10T00:00:07+00:00"}
        h2 = {**h1, "topic": "Mirror 2", "updated_at": "2026-12-10T00:00:14+00:00"}
        lost = mirror(self.first, h1)    # parked before it was ever applied
        later = mirror(h1, h2)
        status, body = call(self.store, "control", CONTROLLER_ARN, later)
        self.assertEqual((status, body.get("reason")), (409, "mirror_diverged"), body)
        status, body = call(self.store, "control", CONTROLLER_ARN, later, fallback=True)   # resync to h2
        self.assertEqual(status, 200, body)
        newest = self.state()
        self.assertEqual(newest[1], render(h2))
        status, body = call(self.store, "control", CONTROLLER_ARN, lost, fallback=True)
        self.assert_unchanged(newest, status, body, 409)
        self.assertEqual(body["reason"], "mirror_stale")

    def test_n5_another_session_cannot_take_a_task_by_naming_itself_the_new_owner(self):
        before = self.state()
        stolen = step(self.first, "2026-12-10T00:00:07+00:00", owner=MAC_OWNER)
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                entry = mirror(self.first, stolen, "handoff")
                entry["arguments"]["command"]["actor"] = entry["fallback"]["command"]["actor"] = MAC_OWNER
                status, body = call(self.store, "control", MAC_ARN, entry, fallback=fallback)
                self.assert_unchanged(before, status, body, 422)
                self.assertEqual(body["error"], "rejected")


class MirrorRequestTests(unittest.TestCase):
    def test_no_change_is_no_request(self):
        raw = render(new_task())
        self.assertIsNone(client.mirror_request(raw, raw, "update"))

    def test_the_entry_names_the_writer_and_keeps_its_request_ids(self):
        first = new_task()
        handed = step(first, "2026-12-10T00:00:07+00:00", owner=OTHER_OWNER)
        entry = mirror(first, handed, "handoff")
        command = entry["arguments"]["command"]
        self.assertEqual((command["type"], command["actor"], entry["owner"]), ("mirror", OWNER, OWNER))
        self.assertEqual(command["payload"]["source"], "handoff")
        self.assertEqual(command["request_id"], entry["request_id"])
        self.assertNotEqual(entry["fallback"]["command"]["request_id"], entry["request_id"])
        self.assertNotEqual(mirror(first, handed)["request_id"], entry["request_id"])

    def test_every_tasks_py_command_name_is_a_valid_source(self):
        import tasks
        for name in tasks.parser()._subparsers._group_actions[0].choices:
            self.assertRegex(name, ledger_core.MIRROR_SOURCE)


if __name__ == "__main__":
    unittest.main()

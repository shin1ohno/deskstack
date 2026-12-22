"""The kernel's `repath` command: a task record moves from the ledger's old place to its new one.

The mirror refuses a write that rewrites history, so a task.json whose old paths were rewritten needs its own event.
These cases pin what a user of the service can observe: the projection equals the rewritten file byte for byte,
history included, the reverse gives the first bytes back, only the two fixed places are ever exchanged, and the
event lands only on the state it names, for the session that owns the task. The rewritten tasks are written out here;
no expected value comes from the code under test, except for the digests (model.task_digest)."""

import json
import unittest

import test_ledger_mirror as fixture   # the module, not its classes: its cases must not run twice

import ledger_model as model
import ledger_store
from item_store import SqliteItemStore
from ledger_core import Command, LocalLedger

TASK, OWNER = fixture.TASK, fixture.OWNER
HOME = "/srv/owner"
OLD = "/.local/state/chief-of-staff"
NEW = "/.local/state/deskstack/ledger"
AT = "2026-12-23T00:00:07+00:00"
CHECK_SHA = "c" * 64


def task_at(place):
    """A finished task whose fields and history name the ledger at place, absolute and with a tilde."""
    root = HOME + place
    task = fixture.new_task()
    task.update(
        topic=f"Read {root}/{TASK}/plan.md", state="accepted", report_pending=True, scope=f"See ~{place}.",
        attempts=[{"number": 1, "pane": "w1:p2", "launch_prompt": f"{root}/{TASK}/brief-1.md",
                   "checks": [{"id": "abc123def456", "file": f"{root}/{TASK}/check.txt", "sha256": CHECK_SHA,
                               "passed": True}]}])
    task["history"].append({"at": AT, "state": "accepted", "note": f"done; root={root}, brief `~{place}/x`",
                            "evidence": [f"{root}/{TASK}/envelope-1.json", root]})
    return task


def payload(before, after, direction="forward", skip=(), **extra):
    return {"home": HOME, "direction": direction, "skip": list(skip), "before_sha256": model.task_digest(before),
            "after_sha256": model.task_digest(after), **extra}


class RepathTests(fixture.Base):
    def repath(self, body, request="repath-1", actor=OWNER, **fields):
        return self.ledger.submit(Command("repath", TASK, request, actor, payload=body, **fields))

    def hold(self, task):
        self.send(fixture.mirror(None, task, "new"))
        self.assertEqual(self.held(), fixture.render(task))

    def rows(self):
        """Every item of the task and of the indices that name it, to show that a refusal wrote nothing."""
        head = self.ledger.head(TASK)
        return (head, self.sqlite.query("T#" + TASK), self.ledger.live(head["owner"]),
                self.ledger.done("2026-12"))

    def refused(self, error, body, **fields):
        before = self.rows()
        with self.assertRaises(error) as caught:
            self.repath(body, request="refused-1", **fields)
        self.assertEqual(self.rows(), before)
        return caught.exception

    def test_repath_rewrites_history_and_equals_the_files(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        seq = self.ledger.head(TASK)["seq"]
        committed = self.repath(payload(old, new))
        self.assertEqual((committed.seq, committed.response["applied"], committed.replayed), (seq + 1, True, False))
        self.assertEqual(self.held(), fixture.render(new))
        head = self.ledger.head(TASK)
        self.assertEqual((head["seq"], head["topic"]), (seq + 1, new["topic"]))
        self.assertEqual(self.sqlite.get(*model.check_key(TASK, 1, "abc123def456"))["file"],
                         f"{HOME}{NEW}/{TASK}/check.txt")
        self.assertEqual([item["topic"] for item in self.ledger.live(OWNER)], [new["topic"]])
        # The ordinary writes go on from the rewritten file.
        reported = fixture.step(new, "2026-12-23T00:00:14+00:00", report_pending=False)
        self.assertEqual(self.send(fixture.mirror(new, reported, "reported")).seq, seq + 2)
        self.assertEqual(self.held(), fixture.render(reported))

    def test_the_inverse_with_skip_restores_the_bytes(self):
        # Two of the four places are new already. After the forward rewrite they are occurrences 0 and 2.
        mixed = fixture.new_task()
        mixed.update(topic=f"{HOME}{NEW}/a then {HOME}{OLD}/b", scope=f"~{NEW}/c {HOME}{OLD}")
        moved = {**mixed, "topic": f"{HOME}{NEW}/a then {HOME}{NEW}/b", "scope": f"~{NEW}/c {HOME}{NEW}"}
        self.hold(mixed)
        self.repath(payload(mixed, moved))
        self.assertEqual(self.held(), fixture.render(moved))
        self.assertEqual(model.repath_task(mixed, HOME, "forward"), (moved, [0, 2]))
        for wrong in ([], [0], [0, 1], [0, 2, 4]):       # the last one names a fifth occurrence
            with self.subTest(skip=wrong):
                self.refused(model.Rejected, payload(moved, mixed, "reverse", wrong))
        self.repath(payload(moved, mixed, "reverse", [0, 2]), request="repath-back")
        self.assertEqual(self.held(), fixture.render(mixed))
        # The task can move again after a rollback.
        self.repath(payload(mixed, moved), request="repath-again")
        self.assertEqual(self.held(), fixture.render(moved))

    def test_longer_names_and_other_homes_are_left(self):
        kept = (f"{HOME}{OLD}-v2/a", f"{HOME}{OLD}_old", f"{HOME}{OLD}.bak", f"{HOME}{OLD}2", f"/srv/other{OLD}/a",
                f"/backup{HOME}{OLD}/a", f"/srv/owner2{OLD}/a", f"{OLD}/a", f"~other{OLD}/a", f"copy~{OLD}")
        moved = ((f"{HOME}{OLD}", f"{HOME}{NEW}"), (f"{HOME}{OLD}/a", f"{HOME}{NEW}/a"),
                 (f"in {HOME}{OLD}.", f"in {HOME}{NEW}."), (f"'~{OLD}'", f"'~{NEW}'"),
                 (f"file://{HOME}{OLD}/a", f"file://{HOME}{NEW}/a"), (f"台帳{HOME}{OLD}の", f"台帳{HOME}{NEW}の"))
        before, after = fixture.new_task(), fixture.new_task()
        before["acceptance"] = [*kept, *(old for old, _ in moved)]
        after["acceptance"] = [*kept, *(new for _, new in moved)]
        self.hold(before)
        self.repath(payload(before, after))
        self.assertEqual(self.ledger.task(TASK)["acceptance"], after["acceptance"])

    def test_the_home_is_a_literal_path(self):
        before = {**fixture.new_task(), "scope": f"/srv/a.b{OLD} /srv/aXb{OLD}"}
        after = {**before, "scope": f"/srv/a.b{NEW} /srv/aXb{OLD}"}
        self.hold(before)
        self.repath({**payload(before, after), "home": "/srv/a.b"})
        self.assertEqual(self.held(), fixture.render(after))

    def test_a_pair_other_than_the_two_places_is_rejected(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        good = payload(old, new)
        elsewhere = json.loads(json.dumps(old).replace(OLD, "/elsewhere"))
        cases = {
            "from and to": {**good, "from": OLD, "to": "/elsewhere"},
            "a change of its own": {**good, "changes": [{"op": "set", "path": ["topic"], "value": "x"}]},
            "another result": payload(old, elsewhere),
            "another direction": {**good, "direction": "sideways"},
            "a direction that is no text": {**good, "direction": ["forward"]},
            "a skip that is no list": {**good, "skip": "0"},
            "a skip out of order": {**good, "skip": [1, 0]},
            "a skip twice": {**good, "skip": [0, 0]},
            "a skip below zero": {**good, "skip": [-1]},
            "a skip that is a boolean": {**good, "skip": [False]},
            "no before": {**good, "before_sha256": None},
            "a short after": {**good, "after_sha256": "abc"},
        }
        for name in good:
            cases[f"without {name}"] = {key: value for key, value in good.items() if key != name}
        for home in ("", "/", "~", "srv/owner", "/srv/owner/", "/srv//owner", "/srv/../owner", "/srv/.*", "/srv/a b",
                     "/srv/owner\n", 7, None):
            cases[f"home {home!r:.20}"] = {**good, "home": home}
        for name, body in cases.items():
            with self.subTest(case=name):
                self.refused(model.Rejected, body)
        self.repath(good)            # the same payload without a defect is accepted
        self.assertEqual(self.held(), fixture.render(new))

    def test_the_places_are_the_ledger_roots(self):
        self.assertEqual(("~" + OLD, "~" + NEW), (ledger_store.LEGACY_ROOT, ledger_store.LEDGER_ROOT))

    def test_repath_of_another_state_is_a_conflict_and_writes_nothing(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        saved = fixture.step(old, "2026-12-23T00:00:14+00:00", report_pending=False)
        self.send(fixture.mirror(old, saved, "reported"))      # another write came first
        self.assertEqual(self.refused(model.Conflict, payload(old, new)).reason, "repath_diverged")
        self.refused(model.Conflict, payload(saved, new), expected_seq=1)
        self.assertEqual(self.held(), fixture.render(saved))

    def test_repath_of_an_unknown_task_is_rejected(self):
        with self.assertRaises(model.Rejected):
            self.repath(payload(task_at(OLD), task_at(NEW)))
        self.assertIsNone(self.ledger.head(TASK))

    def test_a_resend_changes_nothing(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        once = self.repath(payload(old, new))
        rows = self.rows()
        again = self.repath(payload(old, new))
        self.assertEqual((again.seq, again.replayed, again.response), (once.seq, True, once.response))
        other = self.repath(payload(old, new), request="repath-2")     # the tool lost its first request id
        self.assertEqual((other.seq, other.response["applied"]), (once.seq, False))
        self.assertEqual(self.rows(), rows)

    def test_a_repath_that_changes_nothing_shows_support_without_a_write(self):
        old = task_at(OLD)
        self.hold(old)
        rows = self.rows()
        self.assertFalse(self.repath(payload(old, old)).response["applied"])
        self.assertEqual(self.rows(), rows)

    def test_a_snapshot_from_before_the_repath_is_stale(self):
        first = fixture.new_task()
        old, new = task_at(OLD), task_at(NEW)
        self.hold(first)
        late = fixture.mirror(first, old)
        self.send(late)
        self.repath(payload(old, new))
        rows = self.rows()
        with self.assertRaises(model.Conflict) as caught:
            self.send(late, fallback=True)
        self.assertEqual(caught.exception.reason, "mirror_stale")
        self.assertEqual(self.rows(), rows)

    def test_a_repath_may_not_change_the_owner_or_the_origin(self):
        # Other items are keyed by them: the lease and the panes by the owner, the lineage by the origin.
        owner = f"{HOME}{OLD}/sock#w1:p1"
        origin = {"request_key": f"{HOME}{OLD}/request.md", "action_id": "a1"}
        before = {**fixture.new_task(owner), "origin": origin, "scope": f"{HOME}{OLD}/a"}
        self.hold(before)
        owner_kept = {**before, "origin": {**origin, "request_key": f"{HOME}{NEW}/request.md"},
                      "scope": f"{HOME}{NEW}/a"}
        origin_kept = {**before, "owner": f"{HOME}{NEW}/sock#w1:p1", "scope": f"{HOME}{NEW}/a"}
        for after, skip in ((owner_kept, [0]), (origin_kept, [2])):
            with self.subTest(skip=skip):
                self.refused(model.Rejected, payload(before, after, skip=skip), actor=owner)
        kept = {**before, "scope": f"{HOME}{NEW}/a"}
        self.repath(payload(before, kept, skip=[0, 2]), actor=owner)    # the owner is 0, the scope 1, the origin 2
        self.assertEqual(self.held(), fixture.render(kept))

    def test_a_stored_repath_that_no_longer_fits_fails_loudly(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        self.repath(payload(old, new))
        events = [json.loads(item["doc"]) for item in self.sqlite.query("T#" + TASK, prefix="EV#")]
        self.assertEqual(fixture.render(model.project(events)), fixture.render(new))
        events[0]["changes"] = [{**op, "value": "altered"} if op["path"] == ["topic"] else op
                                for op in events[0]["changes"]]
        with self.assertRaises(model.Rejected):
            model.project(events)

    def test_only_the_owning_controller_session_may_submit(self):
        old, new = task_at(OLD), task_at(NEW)
        self.hold(old)
        # Another session gets the same answer whatever digests it names, so it cannot test what the task holds.
        for body in (payload(old, new), payload(old, old), payload(new, old)):
            self.refused(model.Rejected, body, actor=fixture.MAC_OWNER)
        self.repath(payload(old, new), actor=fixture.OTHER_OWNER)     # another controller of the same session
        self.assertEqual(self.held(), fixture.render(new))
        self.assertEqual(self.ledger.head(TASK)["owner"], OWNER)


class RepathThroughHandlerTests(unittest.TestCase):
    setUp = fixture.MirrorThroughHandlerTests.setUp
    state = fixture.MirrorThroughHandlerTests.state

    def test_only_the_control_function_runs_it_and_only_for_the_owning_session(self):
        old, new = task_at(OLD), task_at(NEW)
        self.assertIsInstance(self.store, SqliteItemStore)
        fixture.call(self.store, "control", fixture.CONTROLLER_ARN, fixture.mirror(self.first, old))
        before = self.state()
        self.assertEqual(before[1], fixture.render(old))

        def send(role, caller, actor=OWNER):
            return fixture.call(self.store, role, caller, {"arguments": {"command": {
                "type": "repath", "task_id": TASK, "request_id": "repath-1", "actor": actor,
                "payload": payload(old, new)}}})
        for role, caller in (("control", fixture.WORKER_ARN), ("control", fixture.READER_ARN),
                             ("work", fixture.WORKER_ARN), ("work", fixture.CONTROLLER_ARN),
                             ("read", fixture.READER_ARN), ("read", fixture.CONTROLLER_ARN),
                             ("control", fixture.MAC_ARN)):
            with self.subTest(role=role, caller=caller):
                status, body = send(role, caller)
                self.assertEqual((status, body["error"]), (403, "forbidden"))
        status, body = send("control", fixture.MAC_ARN, fixture.MAC_OWNER)   # its own actor, another's task
        self.assertEqual((status, body["error"]), (422, "rejected"))
        self.assertEqual(self.state(), before)
        status, body = send("control", fixture.CONTROLLER_ARN)
        self.assertEqual((status, body["result"]["seq"]), (200, before[2] + 1))
        self.assertEqual(self.state()[1], fixture.render(new))


if __name__ == "__main__":
    unittest.main()

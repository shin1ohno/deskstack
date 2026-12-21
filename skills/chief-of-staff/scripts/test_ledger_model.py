"""Behaviour of the pure ledger model: registry, reducer, invariant predicates, lineage chain format."""

import copy
import json
from pathlib import Path
import random
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_model as model  # noqa: E402
from ledger_model import Rejected  # noqa: E402

TASK = "0123456789abcdef"


def event(kind, seq, changes=(), history=()):
    return model.make_event(kind, TASK, seq, request_id=f"r{seq}", actor="a", at="2026-12-09T00:00:00+00:00",
                            changes=changes, history=history)


def created(**fields):
    task = {"id": TASK, "owner": "o#p", "state": "queued", "attempts": [], "history": [], **fields}
    changes = [{"op": "set", "path": [k], "value": [] if k == "history" else v} for k, v in task.items()]
    return event("created", 1, changes, [{"at": "x", "state": "queued", "note": "Task created", "evidence": []}])


class RegistryTests(unittest.TestCase):
    def test_transitions_equal_tasks_py(self):
        import tasks
        self.assertEqual(model.TRANSITIONS, tasks.TRANSITIONS)
        self.assertEqual(set(model.TERMINAL), tasks.TERMINAL)

    def test_every_tasks_py_mutating_command_has_an_event_type(self):
        import tasks
        names = set(tasks.parser()._subparsers._group_actions[0].choices)
        readers = {"show", "list", "closable", "inbox", "prs", "linear-audit", "project-get", "journal",
                   "inbox-ack", "new", "project-set", "linear-state", "group-reconcile", "group-restore",
                   "group-settle", "workspace", "interruption-inspect", "reconcile-start", "recover-start",
                   "continuation-plan", "helper", "helper-open", "helper-delegate", "helper-start",
                   "launch-command",
                   # Reads hc and task files only; main() dispatches it before any lock (no ledger write).
                   "retirable"}
        missing = sorted(name for name in names - readers if name not in model.EVENT_TYPES)
        self.assertEqual(missing, [])

    def test_an_event_may_change_only_its_registered_fields(self):
        projection = model.apply({}, created())
        with self.assertRaises(Rejected):
            model.apply(projection, event("observe", 2, [{"op": "set", "path": ["state"], "value": "running"}]))
        with self.assertRaises(Rejected):
            model.apply(projection, event("update", 2, [{"op": "set", "path": ["history"], "value": []}]))
        updated = model.apply(projection, event("update", 2, [{"op": "set", "path": ["state"], "value": "needs-user"}]))
        self.assertEqual(updated["state"], "needs-user")

    def test_event_payload_cap(self):
        with self.assertRaises(Rejected):
            event("observe", 2, [{"op": "set", "path": ["attempts"], "value": ["x" * (64 * 1024)]}])

    def test_an_imported_entry_only_appends_to_a_top_level_list(self):
        task = {"id": TASK, "owner": "o#p", "topic": "t", "attempts": [], "history": []}
        projection = model.apply({}, event("imported", 1, [{"op": "set", "path": [k], "value": v}
                                                           for k, v in task.items()]))
        appended = model.apply(projection, event("imported-entry", 2, [
            {"op": "append", "path": ["attempts"], "value": {"number": 1, "checks": []}}]))
        self.assertEqual(appended["attempts"], [{"number": 1, "checks": []}])
        for change in ({"op": "set", "path": ["topic"], "value": "changed"}, {"op": "remove", "path": ["topic"]},
                       {"op": "append", "path": ["attempts", 0, "checks"], "value": {}},
                       {"op": "append", "path": ["history"], "value": {"note": "n"}}):
            with self.subTest(change=change), self.assertRaises(Rejected):
                event("imported-entry", 2, [change])

    def test_unknown_event_type_is_rejected(self):
        with self.assertRaises(Rejected):
            model.make_event("rename", TASK, 1, request_id="r", actor="a", at="t")


class ReducerTests(unittest.TestCase):
    def test_project_replays_history_and_rejects_gaps(self):
        first = created()
        second = event("update", 2, [{"op": "set", "path": ["state"], "value": "needs-user"}],
                       [{"at": "y", "state": "needs-user", "note": "n", "evidence": []}])
        projection = model.project([second, first])
        self.assertEqual(projection["state"], "needs-user")
        self.assertEqual([h["note"] for h in projection["history"]], ["Task created", "n"])
        with self.assertRaises(Rejected):
            model.project([first, event("update", 3)])

    def test_task_changes_round_trip_keeps_tasks_py_key_order(self):
        rng = random.Random(7)
        base = {"id": TASK, "owner": "o", "state": "queued", "attempts": [{"number": 1, "pane": None}],
                "history": [{"note": "a"}], "envelope": {"x": 1}, "pr": []}
        for _ in range(200):
            after = copy.deepcopy(base)
            if rng.random() < 0.5:
                after.pop("envelope", None)
            if rng.random() < 0.5:
                after["attempts"][-1]["pane"] = "w1:p" + str(rng.randrange(9))
            if rng.random() < 0.5:
                after["attempts"].append({"number": len(after["attempts"]) + 1})
            if rng.random() < 0.5:
                after["pr"].append({"url": "u", "merge": {"sha": "s"}})
            if rng.random() < 0.3:
                after["slug"] = "new"
            after["history"].append({"note": "b"})
            changes, history = model.task_changes(base, after)
            replayed = model.apply_changes(base, changes)
            replayed["history"] = base["history"] + history
            self.assertEqual(model.render_task(replayed), model.render_task(after))

    def test_history_only_grows(self):
        with self.assertRaises(Rejected):
            model.task_changes({"history": [{"n": 1}]}, {"history": []})

    def test_render_task_is_tasks_py_save_format(self):
        import tasks
        task = {"id": TASK, "owner": "ö", "history": [], "attempts": []}
        with tempfile.TemporaryDirectory() as root:
            tasks.save_task(Path(root), task)
            self.assertEqual((Path(root) / TASK / "task.json").read_bytes(), model.render_task(task))


class InvariantTests(unittest.TestCase):
    def test_transition_predicate(self):
        for old, targets in model.TRANSITIONS.items():
            for new in model.TRANSITIONS:
                kind = "accepted" if new == "accepted" else "update"
                message = model.transition_violation(kind, {"state": old}, {"state": new})
                if old == new:
                    self.assertIsNone(message)
                elif new in targets:
                    self.assertIsNone(message, (old, new))
                else:
                    self.assertEqual(message, f"invalid transition: {old} -> {new}")
        self.assertIsNone(model.transition_violation("attempt", {"state": "retry"}, {"state": "starting"}))
        self.assertIsNotNone(model.transition_violation("attempt", {"state": "running"}, {"state": "starting"}))
        self.assertIsNotNone(model.transition_violation("observe", {"state": "running"}, {"state": "retry"}))

    def test_save_transition_predicate(self):
        one = {"attempts": [{"number": 1}], "max_attempts": 3}
        two = {"attempts": [{"number": 1}, {"number": 2}], "max_attempts": 3}
        for old, targets in model.TRANSITIONS.items():
            for new in model.TRANSITIONS:
                message = model.save_violation({"state": old, **one}, {"state": new, **one})
                expected = None if old == new or new in targets else f"invalid transition: {old} -> {new}"
                self.assertEqual(message, expected)
        self.assertIsNone(model.save_violation({"state": "retry", **one}, {"state": "starting", **two}))
        self.assertIsNotNone(model.save_violation({"state": "running", **one}, {"state": "starting", **two}))
        self.assertIsNotNone(model.save_violation({"state": "lost", **one}, {"state": "running", **one}))
        self.assertIsNone(model.save_violation({}, {"state": "queued"}))
        self.assertIsNotNone(model.save_violation({}, {"state": "running"}))

    def test_save_attempts_and_acceptance_predicates(self):
        def task(state, numbers, **fields):
            return {"state": state, "max_attempts": 3, "attempts": [{"number": n} for n in numbers], "history": [], **fields}

        for old, new in ((task("retry", [1, 2]), task("retry", [1])), (task("retry", [1, 2]), task("retry", [1, 3])),
                         (task("needs-user", [1]), task("starting", [1, 2, 3])),
                         (task("starting", [1]), task("starting", [1, 2])),
                         (task("retry", [1, 2, 3]), task("starting", [1, 2, 3, 4])),
                         ({}, task("queued", [1]))):
            with self.subTest(old=old, new=new):
                self.assertIsNotNone(model.save_violation(old, new))
        self.assertIsNone(model.save_violation(task("needs-user", [1]), task("starting", [1, 2])))
        self.assertIsNone(model.save_violation(task("needs-user", [1]), task("starting", [1])))
        strict = {"contract": "envelope-v1"}
        self.assertIsNotNone(model.save_violation(task("reviewing", [1], **strict), task("accepted", [1], **strict)))
        self.assertIsNone(model.save_violation(task("reviewing", [1], contract="legacy"),
                                               task("accepted", [1], contract="legacy")))

    def test_read_only_review_is_judged_as_tasks_py_does(self):
        import tasks_impl
        topics = ("Code review of X", "re-review", "ABC-12 codex review", "AB1-12 codex review",
                  "Build the review tool", "", "merge gate 3")
        reasons = ("review again", 'Row: routing row "independent review"', "fix", None)
        judged = set()
        for mode in ("repository_read", "repository_write", None):
            for kind in (None, "review", "build"):
                for topic in topics:
                    for reason in reasons:
                        task = {"workspace_mode": mode, "task_kind": kind, "topic": topic, "attempts": [{"reason": reason}]}
                        with self.subTest(task):
                            expected = tasks_impl.is_read_only_review_task(task)
                            self.assertEqual(model.is_read_only_review_task(task), expected)
                            judged.add(expected)
        self.assertEqual(judged, {True, False})
        for topic in ("ABC-12 codex review", "AB1-12 codex review"):
            task = {"workspace_mode": "repository_read", "task_kind": None, "topic": topic,
                    "attempts": [{"reason": "fix"}]}
            with self.subTest(topic=topic):
                self.assertTrue(model.is_read_only_review_task(task))

    def test_attempts_predicate(self):
        one = {"attempts": [{"number": 1}]}
        self.assertIsNone(model.attempts_violation("attempt", one, {"attempts": [{"number": 1}, {"number": 2}]}))
        self.assertIsNotNone(model.attempts_violation("observe", one, {"attempts": [{"number": 1}, {"number": 2}]}))
        self.assertIsNotNone(model.attempts_violation("attempt", one, {"attempts": [{"number": 1}, {"number": 3}]}))
        self.assertIsNotNone(model.attempts_violation("attempt", one, {"attempts": []}))

    def test_owner_and_linear_predicates(self):
        self.assertIsNotNone(model.owner_violation("observe", {"owner": "a"}, {"owner": "b"}))
        self.assertIsNone(model.owner_violation("handoff", {"owner": "a"}, {"owner": "b"}))
        linked = {"linear": {"child": "A-1", "parent": "A-2"}}
        self.assertIsNotNone(model.linear_violation("linear-sync", linked, {"linear": {"child": "A-3", "parent": "A-2"}}))
        self.assertIsNone(model.linear_violation("linear-sync", linked, {"linear": {**linked["linear"], "state": "Done"}}))

    def test_require_passing_check(self):
        attempt = {"checks": [{"id": "c1", "envelope_receipt": "r", "exit_status": 0}]}
        self.assertIsNone(model.require_passing_check(attempt, "c1", "r"))
        self.assertIsNotNone(model.require_passing_check(attempt, "c1", "other"))
        self.assertIsNotNone(model.require_passing_check({"checks": []}, None, "r"))


class LineageFormatTests(unittest.TestCase):
    def test_rows_are_readable_by_tasks_read_lineage_index(self):
        import tasks
        origin = {"request_key": "k", "action_id": "a"}
        lines, previous = [], None
        for number, kind in enumerate(("member", "reserve"), 1):
            entry = {"kind": kind, "task_id": TASK, "attempt": 1, "request_key": "k", "action_id": "a"}
            line, previous = model.lineage_row(number, previous, entry)
            lines.append(line)
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / ".quota-lineage"
            folder.mkdir(mode=0o700)
            path = folder / (model.lineage_origin_key(origin) + ".jsonl")
            path.write_text("".join(lines))
            path.chmod(0o600)
            Path(root).chmod(0o700)
            index = tasks.read_lineage_index(Path(root), origin)
        self.assertEqual(index["heads"][-1], previous)
        self.assertEqual(model.verify_lineage_chain(lines, origin)[1][-1], previous)
        tampered = lines[:1] + [lines[1].replace("reserve", "member")]
        with self.assertRaises(Rejected):
            model.verify_lineage_chain(tampered, origin)

    def test_spent_keys_union_members_and_reservations(self):
        spent = model.lineage_spent_keys({"a": [1, 2]}, [{"kind": "reserve", "task_id": "b", "attempt": 1},
                                                          {"kind": "reserve", "task_id": "a", "attempt": 2},
                                                          {"kind": "member", "task_id": "c"}])
        self.assertEqual(spent, ["a:1", "a:2", "b:1"])


if __name__ == "__main__":
    unittest.main()

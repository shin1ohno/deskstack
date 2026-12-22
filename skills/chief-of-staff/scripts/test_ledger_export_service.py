"""The export from the ledger service and its comparison with a frozen ledger (M9 plan d6f96c738c684dad T5, gate G3b).

`ledger_export.py --from service --tasks-only` and `ledger_conservation.py --frozen <dir> --service --tasks-only` run
through their main() with a client config whose transport is inproc: signed requests that lambda_handler answers in
this process over a SQLite store. No case reaches a real service.

The service holds the two tasks of test_ledger_import.build_ledger: one as the importer put it there, the other
changed afterwards through the dual write's mirror command, as the tasks of the live service are.
"""

import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import lambda_handler
import ledger_client
import ledger_conservation as conservation
import ledger_export
import ledger_model as model
from item_store import SqliteItemStore
from ledger_import import import_ledger
from test_ledger_import import T1, T2, build_ledger, write
from test_remote_store import Host

# The records of the live ledger on 2026-12-20, from the item sizes of its import (plan d6f96c738c684dad, work/c10c).
LIVE_TASKS, LIVE_RCU, RCU_PER_SECOND = 1145, 5978, 12


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def throttled():
    return lambda_handler.response(503, {"error": "unavailable", "kind": "throttled"})


def unreachable():
    return lambda_handler.response(503, {"error": "unavailable", "kind": "network"})


class ServiceCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.host = Host(self.base)
        config = json.loads(self.host.config.read_text())
        self.host.config.write_text(json.dumps({**config, "backend": "dual", "reads": "remote"}))   # as lab-dev has it
        self.frozen = self.base / "frozen"
        self.frozen.mkdir(mode=0o700)
        build_ledger(self.frozen)
        self.table = SqliteItemStore(self.host.service)
        self.addCleanup(self.table.close)
        import_ledger(self.frozen, self.table)
        self.mirror(T2, self.changed(T2, "after the import"))

        self.asked, self.answers = [], {}   # the ops the service was asked; {(op, nth request of it): an answer}
        handle = lambda_handler.handle

        def observed(event, **options):
            op = json.loads(event["body"])["op"]
            self.asked.append(op)
            answer = self.answers.get((op, self.asked.count(op)))
            return answer() if answer else handle(event, **options)
        self.slept = []
        for patch in (mock.patch.object(lambda_handler, "handle", observed),
                      mock.patch("time.sleep", self.slept.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def raw(self, task_id):
        return (self.frozen / task_id / "task.json").read_bytes()

    def changed(self, task_id, note):
        task = json.loads(self.raw(task_id))
        task["history"].append({"at": "2026-12-19T00:00:00+00:00", "state": task["state"], "note": note, "evidence": []})
        return model.render_task(task)

    def mirror(self, task_id, after, frozen=True):
        """The dual write of after: to the service, and to the file unless frozen is False."""
        entry = ledger_client.mirror_request(self.raw(task_id), after, "note")
        with self.host.env():
            remote = ledger_client.open_remote(ledger_client.read_config())
            self.addCleanup(remote.store.close)
            remote.call(entry["function"], entry["op"], **entry["arguments"])
        if frozen:
            write(self.frozen / task_id / "task.json", after)

    def drop(self, task_id, *like):
        for pk, sk in like or (("T#" + task_id, "%"), ("IDX#TASK", task_id)):
            self.table.connection.execute("DELETE FROM items WHERE pk = ? AND sk LIKE ?", (pk, sk))

    def rows(self):
        return self.table.connection.execute("SELECT * FROM items ORDER BY pk, sk").fetchall()

    def run_main(self, module, *argv):
        """(exit code, the printed object or None, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with self.host.env(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main([str(argument) for argument in argv])
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()


class ExportTest(ServiceCase):
    def export(self, *options, name="exported"):
        target = self.base / name
        return *self.run_main(ledger_export, "--from", "service", "--tasks-only", "--to", f"files:{target}",
                              *options), target

    def test_the_export_is_byte_equal_to_every_task_json(self):
        code, printed, _err, target = self.export()
        self.assertEqual((code, printed), (0, {"tasks": 2, "files": 2}))
        self.assertEqual(conservation.tree(target), {f"{T1}/task.json": self.raw(T1), f"{T2}/task.json": self.raw(T2)})
        self.assertEqual({path.stat().st_mode & 0o077 for path in [target, *target.rglob("*")]}, {0})

    def test_the_export_only_reads(self):
        before = self.rows()
        self.export()
        self.assertEqual(set(self.asked), {"task_list", "record"})
        self.assertEqual(self.rows(), before)

    def test_every_page_of_the_ids_is_exported(self):
        with mock.patch.object(lambda_handler, "TASK_LIST_DEFAULT", 1):
            _code, printed, _err, _target = self.export()
        self.assertEqual(printed, {"tasks": 2, "files": 2})
        self.assertEqual(self.asked.count("task_list"), 2)

    def test_a_throttle_during_the_run_is_a_failure(self):
        self.answers["record", 1] = throttled
        code, printed, err, _target = self.export()
        self.assertEqual((code, printed), (2, None))
        self.assertIn("throttled", json.loads(err)["detail"])
        self.assertEqual(self.asked, ["task_list", "record"])   # neither asked again nor followed by another task

    def test_a_request_that_found_no_service_is_asked_again(self):
        self.answers["record", 1] = unreachable
        code, printed, _err, _target = self.export()
        self.assertEqual((code, printed), (0, {"tasks": 2, "files": 2}))

    def test_a_service_that_stays_away_is_a_failure(self):
        self.host.down.write_text("503")
        code, printed, err, _target = self.export()
        self.assertEqual((code, printed), (2, None))
        self.assertIn("network", json.loads(err)["detail"])

    def test_the_pace_is_kept_between_all_requests(self):
        self.answers["record", 1] = unreachable
        self.export("--pace", "3")
        self.assertGreaterEqual(sum(self.slept), 3 * (len(self.asked) - 1))

    def test_the_default_pace_keeps_the_live_ledger_under_its_share_of_the_table(self):
        self.export()
        between = sum(self.slept) / (len(self.asked) - 1)
        self.assertLessEqual(LIVE_RCU / LIVE_TASKS / between, RCU_PER_SECOND)

    def test_a_record_that_does_not_match_its_digest_is_not_exported(self):
        def altered():
            return lambda_handler.response(200, {"result": {"task_id": T1, "seq": 1, "sha256": "0" * 64,
                                                            "task": json.loads(self.raw(T1))}})
        self.answers = {("record", number): altered for number in range(1, 10)}
        code, printed, _err, target = self.export()
        self.assertEqual((code, printed), (2, None))
        self.assertEqual(conservation.tree(target), {})

    def test_an_id_that_is_no_task_id_is_never_a_path(self):
        self.answers["task_list", 1] = lambda: lambda_handler.response(
            200, {"result": {"tasks": [T1, "../outside"], "next": None}})
        code, printed, _err, _target = self.export()
        self.assertEqual((code, printed, self.asked), (2, None, ["task_list"]))

    def test_a_directory_with_files_is_refused_before_the_service_is_asked(self):
        write(self.base / "exported" / "mine.txt", "kept")
        with self.assertRaisesRegex(SystemExit, "not empty"):
            self.export()
        self.assertEqual(self.asked, [])

    def test_the_service_exports_tasks_only(self):
        with self.assertRaises(SystemExit) as refused:
            self.run_main(ledger_export, "--from", "service", "--to", f"files:{self.base / 'exported'}")
        self.assertNotIn(refused.exception.code, (None, 0))
        self.assertEqual(self.asked, [])


class ComparisonTest(ServiceCase):
    def compare(self, *options):
        return self.run_main(conservation, "--frozen", self.frozen, "--service", "--tasks-only", *options)

    def outcome(self, **changed):
        return {"tasks": 2, "equal": 2, "diverged": [], "missing": [], "service_only": [], **changed}

    def test_the_tasks_of_the_service_equal_the_frozen_ones(self):
        before = self.rows()
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (0, self.outcome()))
        self.assertEqual(set(self.asked), {"task_list", "record"})
        self.assertEqual(self.rows(), before)

    def test_an_altered_task_is_diverged(self):
        self.mirror(T2, self.changed(T2, "not in the frozen copy"), frozen=False)
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (1, self.outcome(equal=1, diverged=[T2])))

    def test_a_task_with_its_keys_in_another_order_is_diverged(self):
        task = json.loads(self.raw(T1))
        write(self.frozen / T1 / "task.json", model.render_task(dict(reversed(task.items()))))
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (1, self.outcome(equal=1, diverged=[T1])))

    def test_a_deleted_task_is_missing(self):
        self.drop(T1)
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (1, self.outcome(equal=1, missing=[T1])))

    def test_a_task_that_is_listed_without_a_record_is_missing(self):
        self.drop(T1, ("T#" + T1, "%"))
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (1, self.outcome(equal=1, missing=[T1])))

    def test_a_task_that_only_the_service_has_is_named_and_is_no_failure(self):
        shutil.rmtree(self.frozen / T1)
        code, printed, _err = self.compare()
        self.assertEqual((code, printed), (0, self.outcome(tasks=1, equal=1, service_only=[T1])))

    def test_a_throttle_gives_no_verdict(self):
        self.answers["record", 2] = throttled
        code, printed, err = self.compare()
        self.assertEqual((code, printed), (2, None))
        self.assertIn("throttled", json.loads(err)["detail"])
        self.assertEqual(self.asked.count("record"), 2)

    def test_the_pace_is_kept_between_all_requests(self):
        self.compare("--pace", "3")
        self.assertGreaterEqual(sum(self.slept), 3 * (len(self.asked) - 1))

    def test_a_copy_without_a_task_gives_no_verdict(self):
        empty = self.base / "empty"
        empty.mkdir(mode=0o700)
        with self.assertRaisesRegex(SystemExit, "no task"):
            self.run_main(conservation, "--frozen", empty, "--service", "--tasks-only")

    def test_the_service_is_compared_on_tasks_only(self):
        with self.assertRaises(SystemExit) as refused:
            self.run_main(conservation, "--frozen", self.frozen, "--service")
        self.assertNotIn(refused.exception.code, (None, 0))
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()

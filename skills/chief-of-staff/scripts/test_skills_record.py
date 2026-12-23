"""Skills records on their way from a controller to the ledger service (ledger_client.py, ledger_store.py).

The client config's "skills_records": "on" lets a personal host send one record per received attempt. These tests
build the record from a task.json and a skills report as tasks.py has them, queue it, and drain the queue to the
in-process Lambda (transport inproc: lambda_handler over a SQLite store). The direct write of a ledger whose service is
authoritative is in test_remote_store.py. Every value is made up.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import ledger_client
import ledger_model as model
import ledger_store
import test_site

test_site.use_fixture_site()

TASK = "a1b2c3d4e5f60718"
OWNER = "hc:default#t1"
MONTH = "2026-12"
CREATED = "2026-12-01T00:00:00+00:00"
RECEIVED = datetime(2026, 12, 2, 9, 30, 15, 123456, tzinfo=timezone.utc)
COUNTS = {"used": 1, "skipped": 1, "missing": 1, "unnamed-fired": 0, "stale": 0}
PRIVATE = "/srv/sample-home/someone"   # stands for a home directory; no request may hold it


def attempt(number=1):
    return {"number": number, "nonce": f"{number:016x}", "created_at": CREATED, "pane": f"w2:p{number}",
            "skills_gate": {"state": "passed", "brief_sha256": "b" * 64, "waivers": [
                {"at": "2026-12-02T09:00:00+00:00", "owner": PRIVATE + "/herdr.sock#w1:p1", "command": "receive",
                 "reason": "names differ", "refused": [f"no brief at {PRIVATE}/brief-1.md"]}]}}


def new_task(attempts=1):
    return {"id": TASK, "owner": OWNER, "topic": "Sample topic", "state": "needs-user",
            "attempts": [attempt(number) for number in range(1, attempts + 1)],
            "history": [{"at": CREATED, "state": "queued", "note": "Task created", "evidence": []}],
            "report_pending": True, "created_at": CREATED, "updated_at": CREATED}


def report():
    return {"schema": "skills-report-v1", "task_id": TASK, "attempt": 1, "line_sha": "e" * 64, "entries": [
        {"skill": "tdd", "path": PRIVATE + "/skills/tdd/SKILL.md", "named": "now", "event": "bug-fix",
         "fired": "start", "status": "used", "reason": None},
        {"skill": "how", "path": PRIVATE + "/skills/how/SKILL.md", "named": "owner", "event": "how-question",
         "fired": "end", "status": "skipped", "reason": "other: the plan answers it",
         "question": PRIVATE + "/inbox/7-question.json"},
        {"status": "missing", "situation": "no event covers a schema freeze"}]}


def built(received_at=RECEIVED, number=1, **fields):
    record = ledger_client.skills_record(new_task(number), attempt(number), report(), COUNTS, received_at,
                                         host="sample-host")
    return {**record, **fields}


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.path = self.base / "client.json"
        patcher = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.path),
                                               "COS_LEDGER_STATE": str(self.base / "client-state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def config(self, **fields):
        """A personal dual config whose service is the in-process Lambda; fields change it, None removes a key."""
        config = {**test_site.PERSONAL_CONFIG, "session_name": "lab-dev", "transport": "inproc",
                  "inproc_store": str(self.base / "service.sqlite3"), "ledger_root": str(self.base / "root"), **fields}
        config = {name: value for name, value in config.items() if value is not None}
        self.path.write_text(json.dumps(config), encoding="utf-8")
        return config

    def mirror(self, config):
        """The client's mirror and the (op, arguments) of every request it sends."""
        remote, sent = ledger_client.open_remote(config), []
        original = remote.call

        def call(function, op, *, deadline=None, **arguments):
            sent.append((op, arguments))
            return original(function, op, deadline=deadline, **arguments)
        remote.call = call
        mirror = ledger_client.Mirror(config, remote_factory=lambda: remote, spent={"seconds": 0.0})
        mirror.budget = 60.0   # a slow test host is not the subject here
        return mirror, sent

    def registered(self, config, attempts=1):
        """mirror(), with the task known to the service and nothing recorded as sent."""
        mirror, sent = self.mirror(config)
        self.assertEqual(mirror.task_saved(None, model.render_task(new_task(attempts)), "attempt")["sent"], 1)
        sent.clear()
        return mirror, sent

    def drain(self, mirror):
        return ledger_client.drain(mirror.outbox, mirror.remote_factory(), mirror.breaker)

    def stored(self, mirror):
        return mirror.remote_factory().skills_records(MONTH)["records"]


class SwitchTests(Case):
    def test_without_the_switch_nothing_enters_the_outbox(self):
        mirror, sent = self.mirror(self.config())
        self.assertEqual(mirror.skills_received(OWNER, built())["stopped"], "refused")
        self.assertEqual((mirror.outbox.names(), sent), ([], []))
        mirror, _sent = self.mirror(self.config(skills_records="on"))   # positive control
        self.assertEqual(mirror.skills_received(OWNER, built())["stopped"], "queued")
        self.assertEqual(len(mirror.outbox.names()), 1)

    def test_a_work_host_never_sends_a_skills_record(self):
        config = self.config(skills_records="on")
        empty = self.base / "no-overlay"
        empty.mkdir()
        cases = {"a host the overlay lists": (config, test_site.FIXTURE_WORK_HOSTS[0], None),
                 "a host without the overlay": (config, None, str(empty)),
                 "a work config": ({"schema": 1, "boundary": "work", "backend": "sqlite", "skills_records": "on"},
                                   None, None)}
        for name, (used, host, site) in cases.items():
            environ = {"DESKSTACK_SITE_DIR": site} if site else {}
            with self.subTest(name), mock.patch.dict(os.environ, environ):
                mirror = ledger_client.Mirror(used, remote_factory=lambda: self.fail("no request"))
                self.assertEqual(mirror.skills_received(OWNER, built(), host=host)["stopped"], "refused")
                self.assertEqual(mirror.outbox.names(), [])
        mirror, _sent = self.mirror(config)   # positive control: the same config on a personal host
        mirror.skills_received(OWNER, built())
        self.assertEqual(len(mirror.outbox.names()), 1)

    def test_the_switch_needs_dual_or_remote_and_personal(self):
        def read():
            ledger_store.read_client_config(self.path)
            return ledger_client.read_config(self.path)
        for backend in ("dual", "remote"):
            config = self.config(skills_records="on", backend=backend)
            with self.subTest(backend=backend):
                self.assertEqual(read(), config)
        work = {"schema": 1, "boundary": "work", "backend": "files"}
        refused = {"backend files": {"backend": "files"}, "no boundary": {"boundary": None},
                   "another value": {"skills_records": "off"}, "a boolean": {"skills_records": True}}
        for name, fields in refused.items():
            self.config(**{"skills_records": "on", **fields})
            with self.subTest(name):
                self.assertRaises(ledger_store.ConfigError, ledger_store.read_client_config, self.path)
                self.assertRaises(ledger_client.ConfigError, ledger_client.read_config, self.path)
        self.path.write_text(json.dumps(work))
        self.assertEqual(read(), work)   # it is the switch that a work config may not carry
        self.path.write_text(json.dumps({**work, "skills_records": "on"}))
        self.assertRaises(ledger_store.ConfigError, ledger_store.read_client_config, self.path)
        self.assertRaises(ledger_client.ConfigError, ledger_client.read_config, self.path)

    def test_without_the_switch_a_drain_sends_only_the_task(self):
        for fields, ops in (({}, ["submit"]), ({"skills_records": "on"}, ["submit", "skills_record"])):
            config = self.config(inproc_store=str(self.base / f"service-{len(fields)}.sqlite3"), **fields)
            mirror, sent = self.mirror(config)
            with self.subTest(fields):
                mirror.outbox.put(ledger_client.mirror_request(None, model.render_task(new_task()), "attempt"))
                mirror.skills_received(OWNER, built())
                self.assertEqual(self.drain(mirror)["sent"], len(ops))
                self.assertEqual([op for op, _arguments in sent], ops)


class RequestTests(Case):
    def test_the_request_holds_no_path(self):
        self.assertIn(PRIVATE, json.dumps([new_task(), report()]))
        self.assertNotIn(PRIVATE, json.dumps(ledger_client.skills_record_request(OWNER, built())))

    def test_the_record_says_what_the_attempt_and_its_report_say(self):
        self.assertEqual(built(), {
            "schema": "skills-record-v1", "task_id": TASK, "attempt": 1, "attempt_created_at": CREATED,
            "received_at": "2026-12-02T09:30:15.123+00:00", "line_sha": "e" * 64, "host": "sample-host",
            "gate": "passed",
            "waivers": [{"at": "2026-12-02T09:00:00+00:00", "command": "receive", "reason": "names differ"}],
            "counts": COUNTS, "entries": [
                {"skill": "tdd", "named": "now", "event": "bug-fix", "fired": "start", "status": "used", "reason": None},
                {"skill": "how", "named": "owner", "event": "how-question", "fired": "end", "status": "skipped",
                 "reason": "other: the plan answers it", "question": "7-question.json"},
                {"status": "missing", "situation": "no event covers a schema freeze"}]})

    def test_an_attempt_without_a_report_or_gate_still_has_a_record(self):
        bare = {"number": 1, "created_at": CREATED}
        for found in (None, [], {"entries": "none", "line_sha": 5}):
            with self.subTest(report=found):
                record = ledger_client.skills_record(new_task(), bare, found, None)
                self.assertIsNone(model.skills_record_problem(record))
                self.assertEqual([record[name] for name in ("gate", "waivers", "counts", "entries", "line_sha")],
                                 [None, [], None, [], None])

    def test_a_record_received_now_has_a_time_below_the_second(self):
        record = ledger_client.skills_record(new_task(), attempt(), report(), COUNTS)
        self.assertRegex(record["received_at"], r"T[0-9:]{8}\.[0-9]{3}\+00:00$")
        self.assertLess(abs((datetime.now(timezone.utc) - datetime.fromisoformat(record["received_at"])).total_seconds()),
                        60)

    def test_a_record_that_the_service_would_refuse_is_not_queued(self):
        """A refused request is parked, and a parked one turns every remote read of the host to the files."""
        mirror, _sent = self.mirror(self.config(skills_records="on"))
        secret = "ghp_" + "A1b2C3d4" * 4 + "Zz9Y"
        for name, record in {"a path": built(path=PRIVATE), "a secret": built(line_sha=None, entries=[
                {"status": "missing", "situation": "token " + secret}])}.items():
            with self.subTest(name):
                summary = mirror.skills_received(OWNER, record)
                self.assertTrue(summary["stopped"].startswith("error:"), summary)
                self.assertNotIn(secret, json.dumps(summary))
                self.assertEqual(mirror.outbox.names(), [])


class DeliveryTests(Case):
    def test_a_receive_sends_nothing_itself(self):
        mirror = ledger_client.Mirror(self.config(skills_records="on"), remote_factory=lambda: self.fail("no request"))
        mirror.skills_received(OWNER, built())
        self.assertEqual(len(mirror.outbox.names()), 1)

    def test_a_record_arrives_once_and_a_second_drain_adds_nothing(self):
        mirror, sent = self.registered(self.config(skills_records="on"))
        mirror.skills_received(OWNER, built())
        entry = mirror.outbox.read(mirror.outbox.names()[0])
        self.assertEqual((self.drain(mirror)["sent"], self.stored(mirror)), (1, [built()]))
        sent.clear()
        self.assertEqual((self.drain(mirror)["sent"], sent), (0, []))
        mirror.outbox.put(entry)   # as after a stop between the answer and the removal of the entry
        self.assertEqual((self.drain(mirror)["parked"], self.stored(mirror)), (0, [built()]))

    def test_a_second_receive_within_the_second_replaces_the_first(self):
        mirror, _sent = self.registered(self.config(skills_records="on"))
        second = built(RECEIVED.replace(microsecond=124000), gate="waived")
        for record in (built(), second):
            mirror.skills_received(OWNER, record)
        self.assertEqual((self.drain(mirror)["parked"], self.stored(mirror)), (0, [second]))

    def test_one_receive_time_with_two_bodies_is_parked_and_never_sent_again(self):
        mirror, sent = self.registered(self.config(skills_records="on"))
        for record in (built(), built(gate="waived")):
            mirror.skills_received(OWNER, record)
        summary = self.drain(mirror)
        self.assertEqual((summary["sent"], summary["parked"], summary["left"]), (1, 1, 0))
        self.assertTrue(mirror.breaker.allows())   # the answer is final, the service is not down
        sent.clear()
        self.drain(mirror)
        self.assertEqual(sent, [])
        self.assertEqual(self.stored(mirror), [built()])

    def test_a_month_is_read_in_pages(self):
        mirror, _sent = self.registered(self.config(skills_records="on"), attempts=3)
        records = [built(number=number) for number in (1, 2, 3)]
        for record in records:
            mirror.skills_received(OWNER, record)
        self.drain(mirror)
        remote = mirror.remote_factory()
        first = remote.skills_records(MONTH, limit=2)
        self.assertEqual(first["records"], records[:2])
        self.assertEqual(remote.skills_records(MONTH, after=first["next"], limit=2),
                         {"records": records[2:], "next": None})
        self.assertEqual(remote.skills_records("2026-11"), {"records": [], "next": None})

    def test_a_queue_that_cannot_be_written_does_not_raise(self):
        mirror, _sent = self.mirror(self.config(skills_records="on"))
        with mock.patch.object(mirror.outbox, "put", side_effect=OSError("disk full")):
            self.assertEqual(mirror.skills_received(OWNER, built())["stopped"], "error:OSError")


if __name__ == "__main__":
    unittest.main()

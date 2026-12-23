"""Skills records on their way from a controller to the ledger service (ledger_client.py, ledger_store.py).

The client config's "skills_records": "on" lets a personal host send one record per received attempt. These tests
build the record from a task.json and a skills report as tasks.py has them, queue it, and drain the queue to the
in-process Lambda (transport inproc: lambda_handler over a SQLite store). ReceiveTests runs real `tasks.py receive`
commands, and StatsTests real `skill_triggers.py stats` commands that read the records back. RemoteStore's own tests of
the direct write are in test_remote_store.py. Every value is made up.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import ledger_client
import ledger_model as model
import ledger_store
import skill_triggers
import test_site
import test_skill_triggers
import test_skills_gate

test_site.use_fixture_site()

TASK = "a1b2c3d4e5f60718"
OTHER_TASK = "b1b2c3d4e5f60718"   # a task whose files are on another host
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


class ReceiveTests(Case):
    """`tasks.py receive` as a controller runs it, on the fixture task of test_skills_gate.py."""

    def setUp(self):
        super().setUp()
        self.gate = gate = test_skills_gate.SkillsGateTest()
        self.addCleanup(gate.doCleanups)
        gate.setUp()
        gate.brief()
        gate.run_attempt()
        self.used = gate.record()
        self.root = gate.dir.parent
        gate.env.update({name: os.environ[name] for name in ("COS_LEDGER_CONFIG", "COS_LEDGER_STATE")})

    def dual(self, **fields):
        return self.config(ledger_root=str(self.root), **{"skills_records": "on", **fields})

    def queued(self, config):
        """The records that wait in the host's outbox."""
        outbox = ledger_client.Mirror(config).outbox
        entries = [outbox.read(name) for name in outbox.names()]
        return [entry["arguments"]["record"] for entry in entries if entry["op"] == "skills_record"]

    def delivered(self, config):
        """The task's records in the service after a drain. No request may be parked, now or before."""
        mirror, _sent = self.mirror(config)
        self.drain(mirror)
        self.assertEqual((mirror.outbox.names(), mirror.outbox.parked()), ([], []))
        month = datetime.fromisoformat(self.gate.ledger()["attempts"][0]["created_at"]).astimezone(timezone.utc)
        return mirror.remote_factory().skills_records(month.strftime("%Y-%m"))["records"]

    def add_entry(self, entry):
        path = self.gate.dir / "skills-report-1.json"
        found = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**found, "entries": [*found["entries"], entry]}), encoding="utf-8")

    def registered_task(self):
        """Let the service learn the task, so that a receive can run with backend remote."""
        self.gate.receive()
        self.dual(skills_records=None)
        self.gate.receive()
        self.assertEqual(self.delivered(self.dual()), [])

    def assert_received_without_a_record(self):
        received = self.gate.receive()
        self.assertEqual((received["state"], received["skills"]["used"]), ("reviewing", self.used))
        task = self.gate.ledger()
        self.assertEqual((task["state"], task["envelope"]), ("reviewing", received["envelope"]))
        self.assertRegex(received["skills_record_error"], r"\A[^\n]+\Z")
        return received

    def test_a_passed_receive_hands_over_one_record(self):
        config = self.dual()
        received = self.gate.receive()
        self.assertNotIn("skills_record_error", received)
        waiting = self.queued(config)   # the receive itself sent nothing
        self.assertEqual([(record["task_id"], record["attempt"], record["gate"], record["waivers"])
                          for record in waiting], [(self.gate.task, 1, "passed", [])])
        self.assertEqual(waiting[0]["counts"], received["skills"])
        self.assertEqual([entry["status"] for entry in waiting[0]["entries"]], ["used"] * self.used)
        self.assertEqual(self.delivered(config), waiting)

    def test_a_second_receive_replaces_the_record(self):
        config = self.dual()
        self.gate.receive()
        self.add_entry({"status": "missing", "situation": "no event covers a schema freeze"})
        self.gate.receive()
        self.assertEqual([record["counts"]["missing"] for record in self.delivered(config)], [1])

    def test_a_waived_receive_records_the_waiver(self):
        config = self.dual()
        self.add_entry({"status": "missing"})   # refused: a missing entry needs its situation
        received = self.gate.receive("--skills-waiver", "the worker cannot write files")
        self.assertNotIn("skills_record_error", received)
        [record] = self.delivered(config)
        self.assertEqual([(waiver["command"], waiver["reason"]) for waiver in record["waivers"]],
                         [("receive", "the worker cannot write files")])
        self.assertIsNone(record["counts"])   # the validation did not pass
        self.assertEqual(len(record["entries"]), self.used + 1)

    def test_a_waived_receive_without_a_report_records_the_waiver(self):
        config = self.dual()
        (self.gate.dir / "skills-report-1.json").rename(self.gate.dir / "elsewhere.json")
        self.assertNotIn("skills_record_error", self.gate.receive("--skills-waiver", "no report"))
        [record] = self.delivered(config)
        self.assertEqual(([waiver["reason"] for waiver in record["waivers"]], record["line_sha"], record["entries"]),
                         (["no report"], None, []))

    def test_a_refused_receive_hands_over_nothing(self):
        config = self.dual()
        self.add_entry({"status": "missing"})
        self.assertIn("skills record refused", self.gate.receive(ok=False)["error"])
        self.assertEqual((self.queued(config), self.delivered(config)), ([], []))

    def test_a_failing_store_does_not_change_the_receive(self):
        self.dual()
        state = self.base / "client-state"
        state.mkdir(mode=0o700)
        (state / "outbox").write_text("not a directory", encoding="utf-8")
        self.assert_received_without_a_record()

    def test_a_record_that_the_service_would_refuse_does_not_change_the_receive(self):
        self.registered_task()
        secret = "ghp_" + "A1b2C3d4" * 4 + "Zz9Y"
        self.add_entry({"status": "missing", "situation": "token " + secret})
        for backend in ("dual", "remote"):
            with self.subTest(backend=backend):
                config = self.dual(backend=backend)
                self.assertNotIn(secret, json.dumps(self.assert_received_without_a_record()))
                self.assertEqual(self.delivered(config), [])

    def test_a_host_that_sends_no_records_says_nothing(self):
        for name, prepare in {"no client config": lambda: None,
                              "the switch is off": lambda: self.dual(skills_records=None)}.items():
            with self.subTest(name):
                prepare()
                self.assertNotIn("skills_record_error", self.gate.receive())
        self.assertEqual(self.queued(self.dual()), [])

    def test_a_receive_writes_to_an_authoritative_service_directly(self):
        self.registered_task()
        remote = self.dual(backend="remote")
        received = self.gate.receive()
        self.assertNotIn("skills_record_error", received)
        self.assertEqual(self.queued(remote), [])
        self.assertEqual([record["counts"] for record in self.delivered(remote)], [received["skills"]])


class StatsTests(Case):
    """`skill_triggers.py stats` on a host that has files of its own and shares the service with another host."""

    def setUp(self):
        super().setUp()
        pstack, home = test_skill_triggers.build_fixture(self.base / "fixture")
        self.overlay = {"pstack_root": str(pstack), "home": str(home), "site_reference": str(self.base / "no-site")}
        self.root = self.base / "root"
        self.host = ledger_client.hostname()

    def stats(self, *args):
        options = [text for name, value in self.overlay.items() for text in ("--" + name.replace("_", "-"), value)]
        done = subprocess.run([sys.executable, skill_triggers.__file__, "stats", "--state-dir", str(self.root),
                               *options, *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def files(self, name=TASK, line="Skills: events=bug-fix", found=None):
        """A task directory of this host: one brief and, when given, its report."""
        directory = self.root / name
        directory.mkdir(parents=True)
        (directory / "brief-1.md").write_text(line + "\n", encoding="utf-8")
        if found is not None:
            (directory / "skills-report-1.json").write_text(json.dumps(found), encoding="utf-8")
            (directory / "task.json").write_text(json.dumps({**new_task(), "id": name}), encoding="utf-8")

    def service(self, *records, **fields):
        """A config whose service holds records, which their hosts have sent."""
        config = self.config(**{"skills_records": "on", **fields})
        mirror, _sent = self.mirror(config)
        for name in sorted({record["task_id"] for record in records}):
            attempts = max(record["attempt"] for record in records if record["task_id"] == name)
            mirror.task_saved(None, model.render_task({**new_task(attempts), "id": name}), "attempt")
        for record in records:
            mirror.skills_received(OWNER, record)
        self.drain(mirror)
        self.assertEqual((mirror.outbox.names(), mirror.outbox.parked()), ([], []))
        return config

    def two_hosts(self, **fields):
        """One received attempt here, with its files, and one on another host."""
        self.files(found=report())
        return self.service(built(host=self.host), built(host="other-host", task_id=OTHER_TASK), **fields)

    def assert_counts(self, out, reports):
        """The numbers of `reports` attempts that each have the report of report()."""
        self.assertEqual(out["reports"], reports)
        self.assertEqual(out["skills"], {
            "tdd": {"named": reports, "used": reports, "skipped": {}, "unnamed-fired": 0},
            "how": {"named": reports, "used": 0, "skipped": {"other": reports}, "unnamed-fired": 0}})
        self.assertEqual(out["events"], {"bug-fix": {"used": reports, "skipped": 0, "unnamed-fired": 0},
                                         "how-question": {"used": 0, "skipped": reports, "unnamed-fired": 0}})
        tasks = [TASK, OTHER_TASK][:reports]
        self.assertEqual(out["missing"], [{"task": task, "situation": "no event covers a schema freeze"}
                                          for task in tasks])
        self.assertEqual(out["waivers"], [{"task": task, "attempt": 1, "command": "receive", "reason": "names differ"}
                                          for task in tasks])

    def test_stats_counts_records_of_two_hosts(self):
        self.two_hosts()
        out = self.stats()
        self.assertEqual(out["source"], "ledger")
        self.assert_counts(out, reports=2)   # the attempt of this host has a record and files, and counts once
        self.assertEqual({host: row["reports"] for host, row in out["hosts"].items()}, {self.host: 1, "other-host": 1})

    def test_counts_of_another_host_are_not_measured(self):
        self.files("no-line", line="Read x/SKILL.md before you start.")
        self.files("no-report-1")
        self.files("no-report-2")
        self.service(built(host="other-host"))
        out = self.stats()
        self.assertEqual(out["hosts"], {
            self.host: {"reports": 0, "briefs_without_line": 1, "briefs_without_report": 2},
            "other-host": {"reports": 1, "briefs_without_line": "not measured",
                           "briefs_without_report": "not measured"}})
        self.assertEqual((out["briefs_without_line"], out["briefs_without_report"]), (1, 2))

    def test_stats_falls_back_to_the_files(self):
        down = self.base / "down"
        config = self.two_hosts(inproc_fail=str(down))
        self.assertEqual(self.stats()["source"], "ledger")   # positive control: the service answers
        down.write_text("503", encoding="utf-8")
        out = self.stats()
        self.assertEqual(out["source"], "files")
        self.assertRegex(out["fallback"], r"\A[^\n]+\Z")
        self.assert_counts(out, reports=1)
        self.assertNotIn("hosts", out)
        down.rename(self.base / "up")
        for name, fields in {"the switch is off": {"skills_records": None},
                             "the config names another ledger": {"ledger_root": str(self.base / "elsewhere")},
                             "a files ledger": {"backend": "files", "skills_records": None}}.items():
            with self.subTest(name):
                self.config(**{**config, **fields})
                out = self.stats()
                self.assertEqual((out["source"], out.get("fallback")), ("files", None))
                self.assert_counts(out, reports=1)

    def test_a_read_that_stops_half_way_counts_only_the_files(self):
        self.two_hosts()
        pages = [{"records": [built(host="other-host", task_id=OTHER_TASK)], "next": f"{OTHER_TASK}#0001"},
                 model.Unavailable("throttled", "HTTP 429")]
        overlay = skill_triggers.Overlay(**self.overlay)
        with mock.patch.object(ledger_client.RemoteLedger, "skills_records", side_effect=pages) as asked:
            out = skill_triggers.stats(self.root, overlay)
        self.assertEqual((asked.call_count, out["source"]), (2, "files"))
        self.assertIn("HTTP 429", out["fallback"])
        self.assert_counts(out, reports=1)

    def test_every_page_of_a_month_is_counted(self):
        self.root.mkdir()
        records = [built(number=number, host="other-host", task_id=f"{task:016x}")
                   for task in range(1, 12) for number in range(1, 6)]
        self.assertGreater(len(records), model.SKILLS_PAGE_DEFAULT)
        self.service(*records)
        self.assertEqual(self.stats()["reports"], len(records))

    def test_since_counts_the_attempts_created_from_that_day_on(self):
        self.root.mkdir()
        later = datetime(2026, 12, 10, 13, tzinfo=timezone.utc)
        self.service(built(host="early"),
                     built(later, number=2, host="late", attempt_created_at="2026-12-10T12:00:00+00:00"))
        self.assertEqual(sorted(self.stats()["hosts"]), sorted([self.host, "early", "late"]))
        out = self.stats("--since", "2026-12-05")
        self.assertEqual((sorted(out["hosts"]), out["reports"]), (sorted([self.host, "late"]), 1))
        self.assertEqual([waiver["attempt"] for waiver in out["waivers"]], [2])

    def test_the_months_run_from_the_first_record_or_since_to_now(self):
        def stamp(*day):
            return datetime(*day, tzinfo=timezone.utc).timestamp()
        now = stamp(2027, 2, 3)
        for since, months in ((None, ["2026-12", "2027-01", "2027-02"]),
                              (stamp(2020, 5, 1), ["2026-12", "2027-01", "2027-02"]),
                              (stamp(2027, 1, 31), ["2027-01", "2027-02"]), (stamp(2027, 3, 1), [])):
            with self.subTest(since=since):
                self.assertEqual(skill_triggers.record_months(since, now), months)

    def test_a_waived_attempt_without_a_report_is_no_report(self):
        self.root.mkdir()
        self.service(built(host="other-host", line_sha=None, counts=None, entries=[]))
        out = self.stats()
        self.assertEqual((out["reports"], out["hosts"]["other-host"]["reports"]), (0, 0))
        self.assertEqual([waiver["reason"] for waiver in out["waivers"]], ["names differ"])


if __name__ == "__main__":
    unittest.main()

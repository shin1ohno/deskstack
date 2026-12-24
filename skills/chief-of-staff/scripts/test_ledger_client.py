"""ledger_client.py: config and boundary checks, the bounded SigV4 transport and its error mapping, the circuit
breaker, the outbox (order, flock, idempotent replay, parking), the status file and doctor."""

import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client as client  # noqa: E402
import ledger_model as model  # noqa: E402
import sigv4  # noqa: E402

REGION = "ap-northeast-1"
URL = {"control": "https://" + "c" * 32 + ".lambda-url.ap-northeast-1.on.aws/",
       "read": "https://" + "r" * 32 + ".lambda-url.ap-northeast-1.on.aws/",
       "work": "https://" + "w" * 32 + ".lambda-url.ap-northeast-1.on.aws/"}
ROLES = {"controller": "arn:aws:iam::123456789012:role/cos-ledger-controller",
         "reader": "arn:aws:iam::123456789012:role/cos-ledger-reader",
         "worker": "arn:aws:iam::123456789012:role/cos-ledger-worker"}
CONFIG = {"schema": 1, "boundary": "personal", "backend": "dual", "region": REGION, "urls": URL, "roles": ROLES,
          "source_profile": "pve-bootstrap-ssm", "session_name": "lab-dev"}
CREDS = sigv4.Credentials("AKIDEXAMPLEKEY01", "secret-for-tests", "token-for-tests")


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def http_error(url, status, payload):
    return urllib.error.HTTPError(url, status, "x", {}, io.BytesIO(json.dumps(payload).encode()))


class FixedCredentials:
    def __init__(self):
        self.timeouts = []

    def credentials(self, timeout=None):
        self.timeouts.append(timeout)
        return CREDS


class Service:
    """A function URL fake: records requests; answers from `script` (status, payload) or with result."""

    def __init__(self, script=(), result=None, delay=0.0):
        self.script, self.result, self.delay, self.requests = list(script), result, delay, []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.delay:
            time.sleep(self.delay)
        if self.script:
            status, payload = self.script.pop(0)
            if status == "oserror":
                raise OSError("connection refused")
            if status != 200:
                raise http_error(request.full_url, status, payload)
            return Reply(json.dumps(payload).encode())
        return Reply(json.dumps({"result": self.result if self.result is not None else {"ok": True}}).encode())


def remote(service, **kwargs):
    return client.RemoteLedger(CONFIG, FixedCredentials(), opener=service, **kwargs)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.json"

    def test_an_absent_config_is_files(self):
        self.assertEqual(client.read_config(self.path), {"backend": "files"})

    def test_files_and_dual_are_read_and_other_backends_fail_closed(self):
        for backend in ("files", "dual"):
            self.path.write_text(json.dumps({**CONFIG, "backend": backend}))
            self.assertEqual(client.read_config(self.path)["backend"], backend)
        for text in ('{"backend": "dynamodb"}', '{"backend": "sqlite"}', "[]", "{not json"):
            self.path.write_text(text)
            with self.assertRaises(client.ConfigError):
                client.read_config(self.path)

    def test_sqlite_is_read_for_a_work_boundary_and_refused_otherwise(self):
        work = {"schema": 1, "boundary": "work", "backend": "sqlite", "path": "~/ledger.sqlite3"}
        self.assertEqual(self.read_on("lab-dev", work), work)
        self.assertEqual(self.read_on("work-cloud", work), work)
        for change in ({"boundary": "personal"}, {"boundary": None}, {"boundary": "Work"}, {"boundary": ["work"]},
                       {"backend": "SQLite"}, {"backend": ["sqlite"]}, {"backend": None}, {"backend": "dynamodb"},
                       {"path": None}, {"path": "ledger.sqlite3"}, {"reads": "remote"}, {"urls": URL}):
            with self.subTest(change=change), self.assertRaises(client.ConfigError):
                self.read_on("lab-dev", {**work, **change})

    def test_a_live_config_with_backend_remote_is_refused(self):
        """No host runs with the service as the authority yet; only the test transport may select it."""
        inproc = {**CONFIG, "backend": "remote", "transport": "inproc", "inproc_store": "/tmp/x"}
        with mock.patch.dict(os.environ, {client.CONFIG_ENV: str(self.path)}):
            self.path.write_text(json.dumps(inproc))
            self.assertEqual(client.read_config()["backend"], "remote")
            for config in ({**CONFIG, "backend": "remote"}, {**inproc, "transport": "https"},
                           {**inproc, "reads": "remote"}):
                self.path.write_text(json.dumps(config))
                with self.subTest(config=config), self.assertRaises(client.ConfigError):
                    client.read_config()
        self.path.write_text(json.dumps(inproc))
        with mock.patch.dict(os.environ, {client.CONFIG_ENV: ""}), self.assertRaises(client.ConfigError):
            client.read_config(self.path)   # not the config that the environment names for a test

    def read_on(self, host, config):
        """read_config of config as the host names itself (ledger_client.hostname)."""
        self.path.write_text(json.dumps(config))
        with mock.patch.object(client, "hostname", return_value=host):
            return client.read_config(self.path)

    def test_a_boundary_the_config_may_not_use_is_refused(self):
        """Review note N4 (review M4w N3): read_config runs ledger_store's work boundary guard, so a work config
        never reads as one the dual mirror or the service path could take."""
        work = {"schema": 1, "boundary": "work", "backend": "files"}
        refused = {"work with backend dual": {**CONFIG, "boundary": "work"},
                   "work with urls": {**work, "urls": URL},
                   "work with a role ARN under any key": {**work, "notes": ROLES},
                   "work with region": {**work, "region": REGION},
                   "unknown boundary": {**work, "boundary": "Work"},
                   "personal with backend sqlite": {**CONFIG, "backend": "sqlite", "path": "/tmp/x.sqlite3"}}
        for name, config in refused.items():
            with self.subTest(name), self.assertRaises(client.ConfigError):
                self.read_on("lab-dev", config)
        self.assertEqual(self.read_on("lab-dev", work), work)
        self.assertEqual(self.read_on("lab-dev", CONFIG), CONFIG)

    def test_a_boundary_the_host_may_not_use_is_refused(self):
        """Review note N4: on a work host (DENIED_HOSTS) a config is read only when it says boundary work."""
        for host in ("ab12cd34ef", "smp-dev-instance-1", "work-cloud"):
            for config in (CONFIG, {**CONFIG, "backend": "files"}, {"backend": "files"}):
                with self.subTest(host=host, config=config), self.assertRaisesRegex(client.ConfigError, "work host"):
                    self.read_on(host, config)
            work = {"schema": 1, "boundary": "work", "backend": "files"}
            self.assertEqual(self.read_on(host, work), work)
        self.path.unlink()
        with mock.patch.object(client, "hostname", return_value="work-cloud"):
            self.assertEqual(client.read_config(self.path), {"backend": "files"})   # absent: nothing to refuse

    def test_work_claude_is_a_work_host_like_the_cookbook_says(self):
        """Review note N3 (review M4w N2): every work host of cos-ledger-client's binding is refused at run time
        (work-cloud's host name is its label), in this client and in the importer alike. The cookbook writes
        the overlay from binding.rb's WORK_LABELS and WORK_HOSTNAMES; the scripts read only that overlay."""
        import cos_site
        import ledger_import
        binding = (HERE.parents[4] / "cos-ledger-client" / "binding.rb").read_text(encoding="utf-8")
        names = set()
        for constant in ("WORK_LABELS", "WORK_HOSTNAMES"):
            names |= set(re.search(constant + r" = %w\[([^\]]*)\]", binding).group(1).split())
        self.assertTrue(names)
        site_dir = Path(tempfile.mkdtemp(prefix="cos-site-"))
        self.addCleanup(__import__("shutil").rmtree, site_dir)
        (site_dir / cos_site.OVERLAY_FILE).write_text(json.dumps({"schema": 1, "work_hosts": sorted(names)}))
        self.path.write_text(json.dumps(CONFIG))
        with mock.patch.dict(os.environ, {cos_site.SITE_DIR_ENV: str(site_dir)}):
            for host in sorted(names):
                with self.subTest(host=host):
                    with self.assertRaises(model.Unavailable):
                        client.remote_config(CONFIG, host)
                    with self.assertRaisesRegex(client.ConfigError, "work host"):
                        client.read_config(self.path, host=host)
                    with self.assertRaises(model.Unavailable):
                        ledger_import.load_remote_config(self.path, hostname=host)

    def test_the_environment_names_the_config_file(self):
        self.path.write_text(json.dumps({**CONFIG, "backend": "dual"}))
        with mock.patch.dict(os.environ, {client.CONFIG_ENV: str(self.path)}):
            self.assertEqual(client.read_config()["backend"], "dual")

    def test_a_personal_config_passes_and_each_broken_field_is_refused(self):
        self.assertIs(client.remote_config(CONFIG, "lab-dev"), CONFIG)
        broken = [
            {"boundary": "work"},
            {"region": "tokyo"},
            {"source_profile": ""},
            {"session_name": None},
            {"urls": {**URL, "control": "http://" + "c" * 32 + ".lambda-url.ap-northeast-1.on.aws/"}},
            {"urls": {**URL, "read": "https://" + "r" * 32 + ".lambda-url.us-east-1.on.aws/"}},
            {"urls": {**URL, "control": "https://evil.example/"}},
            {"urls": {**URL, "control": URL["control"] + "x?y=1"}},
            {"roles": {**ROLES, "controller": ROLES["reader"]}},
        ]
        for change in broken:
            with self.subTest(change=change), self.assertRaises(model.Unavailable) as caught:
                client.remote_config({**CONFIG, **change}, "lab-dev")
            self.assertEqual(caught.exception.kind, "unconfigured")

    def test_work_hosts_never_reach_the_service(self):
        for host in ("ab12cd34ef", "smp-dev-instance-1"):
            with self.assertRaises(model.Unavailable):
                client.remote_config(CONFIG, host)


class TransportTests(unittest.TestCase):
    def test_a_call_is_a_signed_post_of_the_handler_wire_format(self):
        service = Service(result={"epoch": 3, "replayed": False})
        self.assertEqual(remote(service).claim_lease("hc:default#t1", "lab-dev", 2, request_id="claim-0001"), 3)
        request, timeout = service.requests[0]
        self.assertEqual((request.full_url, request.get_method()), (URL["control"], "POST"))
        self.assertEqual(json.loads(request.data), {"op": "lease", "v": 1, "controller": "hc:default#t1",
                                                    "holder": "lab-dev", "expected_epoch": 2,
                                                    "request_id": "claim-0001"})
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertIn("Credential=AKIDEXAMPLEKEY01/", headers["authorization"])
        self.assertIn(f"/{REGION}/lambda/aws4_request", headers["authorization"])
        self.assertEqual(headers["x-amz-security-token"], "token-for-tests")
        self.assertLessEqual(timeout, client.TIMEOUT)

    def test_every_claim_names_its_request_and_the_epoch_it_replaces(self):
        """Review N3 of the M9 service contract: a claim without expected_epoch could take back, when it is resent
        late, a lease that has moved on. A caller that names no epoch takes the lease at the one the service names."""
        taken = (409, {"error": "conflict", "reason": "lease_superseded", "current_seq": 4})
        service = Service([taken, (200, {"result": {"epoch": 5, "replayed": False}})])
        self.assertEqual(remote(service).claim_lease("hc:default#t1", "lab-dev"), 5)
        sent = [json.loads(request.data) for request, _timeout in service.requests]
        self.assertEqual([body["expected_epoch"] for body in sent], [0, 4])
        for body in sent:
            self.assertRegex(body["request_id"], r"^[A-Za-z0-9_-]{8,64}$")
        with self.assertRaises(model.Conflict):   # a caller that names the epoch gets the refusal
            remote(Service([taken])).claim_lease("hc:default#t1", "lab-dev", 3, request_id="claim-0001")
        with self.assertRaises(ValueError):   # an id to resend is worth nothing without the epoch
            remote(Service()).claim_lease("hc:default#t1", "lab-dev", request_id="claim-0001")

    def test_the_operations_of_an_authoritative_service(self):
        """Plan section 4.1: the requests of record, task_list, live and save, and their functions; and those of the
        skills records."""
        task = "0123456789abcdef"
        command = {"task_id": task, "request_id": "save-0001", "actor": "hc:default#t1", "lease_epoch": 2,
                   "expected_seq": 7, "payload": {"source": "update"}}
        cases = [
            ("read", {"op": "record", "task_id": task}, lambda ledger: ledger.record(task)),
            ("read", {"op": "task_list"}, lambda ledger: ledger.task_list()),
            ("read", {"op": "task_list", "after": task, "limit": 2}, lambda ledger: ledger.task_list(task, 2)),
            ("read", {"op": "live", "owner": "hc:default#t1"}, lambda ledger: ledger.live("hc:default#t1")),
            ("control", {"op": "submit", "command": {"type": "save", **command}},
             lambda ledger: ledger.save(**command)),
            ("control", {"op": "skills_record", "controller": "hc:default#t1", "record": {"attempt": 1}},
             lambda ledger: ledger.skills_record("hc:default#t1", {"attempt": 1})),
            ("read", {"op": "skills_records", "month": "2026-12"}, lambda ledger: ledger.skills_records("2026-12")),
            ("read", {"op": "skills_records", "month": "2026-12", "after": task + "#0001", "limit": 2},
             lambda ledger: ledger.skills_records("2026-12", task + "#0001", 2)),
        ]
        for function, body, call in cases:
            with self.subTest(body["op"]):
                service = Service(result={"answer": 1})
                self.assertEqual(call(remote(service)), {"answer": 1})
                request, _timeout = service.requests[0]
                self.assertEqual((request.full_url, json.loads(request.data)), (URL[function], {"v": 1, **body}))

    def test_reads_go_to_the_read_function(self):
        service = Service(result={"seq": 4})
        self.assertEqual(remote(service).head("0123456789abcdef"), {"seq": 4})
        self.assertEqual(service.requests[0][0].full_url, URL["read"])

    def test_answers_map_to_the_closed_error_set(self):
        cases = [
            ((409, {"error": "conflict", "reason": "conflict", "current_seq": 7}), model.Conflict),
            ((422, {"error": "rejected", "detail": "invalid transition"}), model.Rejected),
            ((422, {"error": "secret", "field": "command.payload.note"}), model.SecretDetected),
            ((426, {"error": "upgrade", "supported": [1]}), model.Rejected),
            ((403, {"error": "forbidden", "detail": "no"}), client.Forbidden),
            ((503, {"error": "unavailable", "kind": "throttled"}), model.Unavailable),
            ((429, {"Message": "Too Many Requests"}), model.Unavailable),
            ((500, {"error": "internal"}), model.Unavailable),
            (("oserror", {}), model.Unavailable),
        ]
        for script, error in cases:
            with self.subTest(script=script), self.assertRaises(error) as caught:
                remote(Service([script])).submit({"type": "update"})
            if error is model.Conflict:
                self.assertEqual(caught.exception.current_seq, 7)
            if error is model.SecretDetected:
                self.assertEqual(caught.exception.field, "command.payload.note")
        with self.assertRaises(model.Unavailable) as caught:
            remote(Service([(503, {"error": "unavailable", "kind": "throttled"})])).submit({})
        self.assertEqual(caught.exception.kind, "throttled")

    def test_a_secret_never_leaves_the_host(self):
        service = Service()
        with self.assertRaises(model.SecretDetected):
            remote(service).submit({"type": "update", "payload": {"note": "AKIA" + "A" * 16}})
        self.assertEqual(service.requests, [])

    def test_a_hanging_service_is_cut_at_the_deadline(self):
        stop = threading.Event()

        def hang(request, timeout=None):
            stop.wait(10)
            return Reply(b'{"result": {}}')
        self.addCleanup(stop.set)
        started = time.monotonic()
        with self.assertRaises(model.Unavailable) as caught:
            remote(hang, timeout=0.3).head("0123456789abcdef")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(caught.exception.kind, "network")

    def test_the_credential_refresh_shares_the_deadline(self):
        credentials = FixedCredentials()
        client.RemoteLedger(CONFIG, credentials, opener=Service(), timeout=1.5).head("0123456789abcdef")
        self.assertTrue(0 < credentials.timeouts[0] <= 1.5)

    def test_an_expired_login_is_unavailable_credentials_expired(self):
        import aws_creds

        class Expired:
            def credentials(self, timeout=None):
                raise aws_creds.CredentialError("credentials_expired", "run aws login")
        with self.assertRaises(model.Unavailable) as caught:
            client.RemoteLedger(CONFIG, Expired(), opener=Service()).head("0123456789abcdef")
        self.assertEqual(caught.exception.kind, "credentials_expired")

    def test_n11_a_credential_error_names_its_kind_once(self):
        # M10 review N11: the error read "unconfigured: unconfigured: export-credentials failed ..." because
        # the CredentialError's own text already starts with its kind. "denied" maps to unconfigured and keeps
        # its own word.
        import aws_creds
        for kind, expected_kind, text in (
                ("unconfigured", "unconfigured", "unconfigured: export-credentials failed for profile absent"),
                ("credentials_expired", "credentials_expired", "credentials_expired: run aws login"),
                ("denied", "unconfigured", "unconfigured: denied: STS refused the session name")):
            detail = text.rpartition(": ")[2]

            class Failing:
                def credentials(self, timeout=None, kind=kind, detail=detail):
                    raise aws_creds.CredentialError(kind, detail)
            with self.subTest(kind=kind):
                with self.assertRaises(model.Unavailable) as caught:
                    client.RemoteLedger(CONFIG, Failing(), opener=Service()).head("0123456789abcdef")
                self.assertEqual((caught.exception.kind, str(caught.exception)), (expected_kind, text))


class LocalStateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.now = 1_000_000.0
        self.outbox = client.Outbox(self.state / "outbox")
        self.breaker = client.Breaker(self.state / "breaker.json", now=lambda: self.now)

    def entry(self, n):
        return {"v": 1, "function": "control", "op": "journal", "request_id": f"r{n}",
                "arguments": {"day": "2026-12-10", "text": f"line {n}"}}

    def sent_texts(self, service):
        return [json.loads(request.data)["text"] for request, _ in service.requests]

    def test_the_breaker_stays_open_for_sixty_seconds_across_processes(self):
        self.assertTrue(self.breaker.allows())
        self.breaker.trip("network")
        other = client.Breaker(self.state / "breaker.json", now=lambda: self.now)
        self.now += 59.9
        self.assertFalse(other.allows())
        self.now += 0.2
        self.assertTrue(other.allows())
        self.assertEqual(stat.S_IMODE((self.state / "breaker.json").stat().st_mode), 0o600)

    def test_entries_are_private_and_drained_in_queue_order(self):
        for n in range(5):
            self.outbox.put(self.entry(n))
        self.assertEqual(stat.S_IMODE(self.outbox.dir.stat().st_mode), 0o700)
        for name in self.outbox.names():
            self.assertEqual(stat.S_IMODE((self.outbox.dir / name).stat().st_mode), 0o600)
        service = Service()
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual(self.sent_texts(service), [f"line {n}" for n in range(5)])
        self.assertEqual((summary["sent"], summary["left"]), (5, 0))

    def test_a_failure_keeps_the_rest_in_order_and_trips_the_breaker(self):
        for n in range(4):
            self.outbox.put(self.entry(n))
        service = Service([(200, {"result": {}}), (503, {"error": "unavailable", "kind": "busy"})])
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual((summary["sent"], summary["left"], summary["stopped"]), (1, 3, "unavailable:busy"))
        self.assertFalse(self.breaker.allows())
        blocked = Service()
        self.assertEqual(client.drain(self.outbox, remote(blocked), self.breaker)["stopped"], "breaker")
        self.assertEqual(blocked.requests, [])
        self.now += client.BREAKER_SECONDS
        resumed = Service()
        client.drain(self.outbox, remote(resumed), self.breaker)
        self.assertEqual(self.sent_texts(resumed), ["line 1", "line 2", "line 3"])
        self.assertTrue(self.breaker.allows())

    def test_a_refused_request_is_parked_with_its_reason_and_does_not_block_the_rest(self):
        for n in range(3):
            self.outbox.put(self.entry(n))
        service = Service([(200, {"result": {}}), (422, {"error": "rejected", "detail": "bad day"})])
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual((summary["sent"], summary["parked"], summary["left"]), (2, 1, 0))
        parked = self.outbox.parked()
        self.assertEqual(len(parked), 1)
        record = json.loads((self.outbox.parked_dir / parked[0]).read_text())
        self.assertEqual(record["request_id"], "r1")
        self.assertIn("bad day", record["parked"])
        self.assertTrue(self.breaker.allows())

    def test_an_entry_answered_busy_again_and_again_is_parked_in_the_end(self):
        for n in range(2):
            self.outbox.put(self.entry(n))
        first = self.outbox.names()[0]
        busy = (503, {"error": "unavailable", "kind": "busy"})
        for attempt in range(1, client.BUSY_PARK):
            summary = client.drain(self.outbox, remote(Service([busy])), self.breaker)
            self.assertEqual((summary["parked"], summary["left"]), (0, 2))
            self.assertEqual((self.outbox.names()[0], self.outbox.read(first)["busy"]), (first, attempt))
            self.now += client.BREAKER_SECONDS
        summary = client.drain(self.outbox, remote(Service([busy])), self.breaker)
        self.assertEqual((summary["parked"], summary["left"]), (1, 1))
        self.assertIn("busy", json.loads((self.outbox.parked_dir / first).read_text())["parked"])
        self.now += client.BREAKER_SECONDS
        service = Service()
        client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual(self.sent_texts(service), ["line 1"])

    def test_n1_an_entry_the_function_keeps_failing_on_is_parked_and_the_rest_still_drain(self):
        # Review 2fa457780a0140b9 N1 (C5): the handler answers 500 {"error": "internal"} for this entry every
        # time. It may hold the queue for a while (it could be an outage), but not for ever.
        for n in range(3):
            self.outbox.put(self.entry(n))
        poison = self.outbox.names()[0]

        def service(request, timeout=None):
            sent.append(json.loads(request.data)["text"])
            if sent[-1] == "line 0":
                raise http_error(request.full_url, 500, {"error": "internal"})
            return Reply(b'{"result": {}}')
        for attempt in range(1, client.BUSY_PARK):
            sent = []
            summary = client.drain(self.outbox, remote(service), self.breaker)
            self.assertEqual((sent, summary["parked"], summary["left"]), (["line 0"], 0, 3))
            self.assertFalse(self.breaker.allows())
            self.now += client.BREAKER_SECONDS
        sent = []
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual((summary["parked"], self.outbox.parked()), (1, [poison]))
        self.assertIn("internal", json.loads((self.outbox.parked_dir / poison).read_text())["parked"])
        self.now += client.BREAKER_SECONDS
        sent = []
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual((sent, summary["sent"], summary["left"]), (["line 1", "line 2"], 2, 0))

    def test_n2_an_iam_layer_403_keeps_the_queue_and_a_handler_403_parks(self):
        # Review N2 (C6): the function URL's IAM layer answers 403 {"Message": "Forbidden"} for clock skew or an
        # expired session; design 12 queues those. Only the handler's own 403 is a refusal for good.
        for n in range(3):
            self.outbox.put(self.entry(n))
        summary = client.drain(self.outbox, remote(Service([(403, {"Message": "Forbidden"})])), self.breaker)
        self.assertEqual((summary["parked"], summary["left"], summary["stopped"]),
                         (0, 3, "unavailable:credentials_expired"))
        self.assertEqual(self.outbox.parked(), [])
        self.assertFalse(self.breaker.allows())
        self.now += client.BREAKER_SECONDS
        service = Service([(403, {"error": "forbidden", "detail": "no"})])
        summary = client.drain(self.outbox, remote(service), self.breaker)
        self.assertEqual((summary["parked"], summary["sent"], summary["left"]), (1, 2, 0))
        self.assertEqual(self.sent_texts(service), ["line 0", "line 1", "line 2"])

    def test_a_snapshot_fallback_is_sent_when_the_service_lacks_the_task_or_diverged(self):
        entry = {**self.entry(0), "op": "submit", "arguments": {"command": {"request_id": "e"}},
                 "fallback": {"command": {"request_id": "e-s"}}}
        for answer in ((422, {"error": "rejected", "detail": "unknown task"}),
                       (409, {"error": "conflict", "reason": "mirror_diverged", "current_seq": 4})):
            self.outbox.put(entry)
            service = Service([answer, (200, {"result": {"seq": 5}})])
            summary = client.drain(self.outbox, remote(service), self.breaker)
            sent = [json.loads(request.data)["command"]["request_id"] for request, _ in service.requests]
            self.assertEqual((sent, summary["resynced"], summary["left"]), (["e", "e-s"], 1, 0))
        self.outbox.put(entry)   # any other refusal is parked without the fallback
        service = Service([(409, {"error": "conflict", "reason": "cancelled", "current_seq": None})])
        self.assertEqual(client.drain(self.outbox, remote(service), self.breaker)["parked"], 1)
        self.assertEqual(len(service.requests), 1)

    def test_the_deadline_stops_a_drain_between_requests(self):
        for n in range(3):
            self.outbox.put(self.entry(n))
        ticks = iter(0.6 * n for n in range(100))   # each check of the clock is 0.6 s later
        service = Service()
        summary = client.drain(self.outbox, remote(service, clock=lambda: 0.0), self.breaker, deadline=1.0,
                               clock=lambda: next(ticks))
        self.assertEqual((summary["stopped"], summary["sent"], summary["left"]), ("budget", 2, 1))
        self.assertEqual(self.sent_texts(service), ["line 0", "line 1"])

    def test_a_second_drain_does_not_wait_for_the_first(self):
        self.outbox.put(self.entry(0))
        with self.outbox.lock() as held:
            self.assertTrue(held)
            summary = client.drain(self.outbox, remote(Service()), self.breaker)
        self.assertEqual((summary["stopped"], summary["left"]), ("busy", 1))

    def test_a_drain_in_another_process_is_excluded_by_flock(self):
        self.outbox.put(self.entry(0))
        script = ("import sys, time; sys.path.insert(0, sys.argv[1]); import ledger_client as c\n"
                  "with c.Outbox(sys.argv[2]).lock() as held:\n"
                  "    print(held, flush=True); time.sleep(1.5)\n")
        holder = subprocess.Popen([sys.executable, "-c", script, str(HERE), str(self.outbox.dir)],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.assertEqual(holder.stdout.readline().strip(), "True")
        self.assertEqual(client.drain(self.outbox, remote(Service()), self.breaker)["stopped"], "busy")
        holder.wait()
        self.assertEqual(client.drain(self.outbox, remote(Service()), self.breaker)["left"], 0)

    def test_the_status_file_reports_depth_breaker_and_outcomes(self):
        self.outbox.put(self.entry(0))
        self.breaker.trip("network")
        status = client.write_status(self.state, "hc:default#t4x", "dual", self.outbox, self.breaker,
                                     {"stopped": "unavailable:network", "sent": 0}, now=lambda: self.now)
        path = self.state / "status-hc_default_t4x.json"
        self.assertEqual(json.loads(path.read_text()), status)
        self.assertEqual((status["outbox"], status["backend"], status["last_error"]["kind"]),
                         (1, "dual", "unavailable:network"))
        self.assertEqual(status["breaker_open_until"], self.now + client.BREAKER_SECONDS)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.config = self.base / "config.json"
        patcher = mock.patch.dict(os.environ, {client.STATE_ENV: str(self.base / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_files_mode_reports_without_a_request(self):
        self.config.write_text(json.dumps({**CONFIG, "backend": "files"}))
        report = client.doctor(self.config, host="lab-dev",
                               remote_factory=lambda: self.fail("files mode must not reach the service"))
        self.assertEqual((report["ok"], report["backend"], report["outbox"]), (True, "files", 0))

    def test_dual_mode_probes_the_read_function(self):
        self.config.write_text(json.dumps(CONFIG))
        service = Service([(422, {"error": "rejected", "detail": "unknown task"})])
        report = client.doctor(self.config, host="lab-dev", remote_factory=lambda: remote(service))
        self.assertFalse(report["ok"])
        self.assertTrue(report["reachable"])
        self.assertEqual(service.requests[0][0].full_url, URL["read"])
        ok = client.doctor(self.config, host="lab-dev", remote_factory=lambda: remote(Service(result={"seq": 1})))
        self.assertEqual((ok["ok"], ok["reachable"]), (True, True))

    def test_a_work_boundary_or_host_is_refused_before_any_request(self):
        self.config.write_text(json.dumps({**CONFIG, "boundary": "work"}))
        report = client.doctor(self.config, host="lab-dev", remote_factory=lambda: self.fail("no request"))
        # Refused at read_config by the shared boundary guard, so no probe ran at all.
        self.assertEqual((report["ok"], report.get("reachable", False)), (False, False))
        self.config.write_text(json.dumps(CONFIG))
        report = client.doctor(self.config, host="ab12cd34ef", remote_factory=lambda: self.fail("no request"))
        self.assertIn("unconfigured", report["error"])

    def test_n6_dual_mode_times_a_credential_refresh_against_the_mirror_budget(self):
        self.config.write_text(json.dumps(CONFIG))
        for refresh, read, verdict in ((1.7, 0.5, "OVER"), (0.3, 0.2, "within")):
            ticks = [100.0]

            class Refreshing(FixedCredentials):
                def refresh(self, timeout=None):
                    ticks[0] += refresh
                    return CREDS

            def service(request, timeout=None, read=read):
                ticks[0] += read
                return Reply(b'{"result": {"seq": 1}}')
            with self.subTest(verdict=verdict):
                report = client.doctor(self.config, host="lab-dev", clock=lambda: ticks[0],
                                       remote_factory=lambda: client.RemoteLedger(CONFIG, Refreshing(), opener=service))
                total = int(round((refresh + read) * 1000))
                self.assertEqual((report["credential_refresh_ms"], report["latency_ms"]),
                                 (int(round(refresh * 1000)), int(round(read * 1000))))
                self.assertIn(f"= {total} ms: {verdict} the 2000 ms mirror budget", report["timing"])
                self.assertTrue(report["ok"])

    def test_n6_a_failed_refresh_is_reported_like_any_credential_error(self):
        import aws_creds
        self.config.write_text(json.dumps(CONFIG))

        class Expired(FixedCredentials):
            def refresh(self, timeout=None):
                raise aws_creds.CredentialError("credentials_expired", "run aws login")
        report = client.doctor(self.config, host="lab-dev",
                               remote_factory=lambda: client.RemoteLedger(CONFIG, Expired(), opener=Service()))
        self.assertEqual((report["ok"], report["reachable"]), (False, False))
        # M10 review N11: the kind is named once (it read "credentials_expired: credentials_expired: ...").
        self.assertEqual(report["error"], "unavailable:credentials_expired: run aws login")
        self.assertIn("credential_refresh_ms", report)

    def test_an_unreachable_service_is_reported(self):
        self.config.write_text(json.dumps(CONFIG))
        report = client.doctor(self.config, host="lab-dev", remote_factory=lambda: remote(Service([("oserror", {})])))
        self.assertEqual((report["ok"], report["reachable"]), (False, False))


if __name__ == "__main__":
    unittest.main()

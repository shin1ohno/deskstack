"""Importer remote mode (ledger design 13, M5) against the remote-inproc fixture of design 4.6.

FunctionUrl stands in for the control function's URL in process: it verifies the request's SigV4 signature
with the secret of the access key it issued (as Lambda's AWS_IAM auth does), builds the function URL event
(payload v2.0) with the caller's role ARN, and runs ledger_import.function_url_event on an ItemStore. The
store is SQLite in a temp dir, and also DynamoDB Local when COS_LEDGER_DYNAMODB_ENDPOINT names one.
"""

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import sigv4  # noqa: E402
from item_store import DynamoItemStore, SqliteItemStore  # noqa: E402
from ledger_import import (Forbidden, Importer, Manifest, RemoteSink, load_remote_config,  # noqa: E402
                           remote_import)
from test_ledger_import import T1, T2, build_ledger, write  # noqa: E402

REGION = "ap-northeast-1"
URL = "https://" + "c" * 32 + ".lambda-url.ap-northeast-1.on.aws/"
ACCOUNT = "123456789012"
CONTROLLER = sigv4.Credentials("test-controller-key", "controller-secret", "token-c")
READER = sigv4.Credentials("test-reader-key", "reader-secret", "token-r")
WORKER = sigv4.Credentials("test-worker-key", "worker-secret", "token-w")
CALLERS = {
    CONTROLLER.access_key: (CONTROLLER, f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/lab-dev"),
    READER.access_key: (READER, f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-reader/lab-dev"),
    WORKER.access_key: (WORKER, f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-worker/w.1111111111111111.1"),
}
ENDPOINT = os.environ.get("COS_LEDGER_DYNAMODB_ENDPOINT", "")


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class Static:
    def __init__(self, credentials):
        self._credentials = credentials

    def credentials(self):
        return self._credentials


class Response(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def http_error(status, payload):
    return urllib.error.HTTPError(URL, status, "error", {}, io.BytesIO(json.dumps(payload).encode()))


class FunctionUrl:
    """The control function URL, in process. `script` can answer the next requests with a status instead."""

    def __init__(self, store, script=()):
        self.store, self.script, self.bodies = store, list(script), []

    def _verify(self, request):
        headers = {name.title(): value for name, value in request.header_items()}
        authorization = headers.get("Authorization", "")
        try:
            access_key = authorization.split("Credential=", 1)[1].split("/", 1)[0]
            credentials, caller = CALLERS[access_key]
        except (IndexError, KeyError):
            return None
        moment = datetime.strptime(headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        resigned = sigv4.sign(request.get_method(), request.full_url, {"Content-Type": headers["Content-Type"]},
                              request.data, region=REGION, service="lambda", credentials=credentials, now=moment)
        return caller if resigned["Authorization"] == authorization else None

    def __call__(self, request, timeout=None):
        self.bodies.append(request.data)
        if self.script:
            status, payload = self.script.pop(0)
            raise http_error(status, payload)
        caller = self._verify(request)
        if caller is None:
            raise http_error(403, {"Message": "Forbidden"})
        event = {"version": "2.0", "rawPath": "/", "body": request.data.decode("utf-8"), "isBase64Encoded": False,
                 "requestContext": {"http": {"method": request.get_method()},
                                    "authorizer": {"iam": {"userArn": caller, "accountId": ACCOUNT}}}}
        response = ledger_import.function_url_event(self.store, event)
        if response["statusCode"] != 200:
            raise http_error(response["statusCode"], json.loads(response["body"]))
        return Response(200, response["body"].encode("utf-8"))


def all_items(path):
    with sqlite3.connect(path) as connection:
        return sorted(connection.execute("SELECT pk, sk, body FROM items").fetchall())


class RemoteImportCases:
    """Shared cases; make_store() gives the store behind the function URL."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.base.chmod(0o700)
        self.ledger = self.base / "ledger"
        self.ledger.mkdir(mode=0o700)
        build_ledger(self.ledger)
        self.store = self.make_store()
        self.url = FunctionUrl(self.store)
        self.sleeps = []

    def sink(self, credentials=CONTROLLER, manifest=None, **kwargs):
        return RemoteSink(URL, Static(credentials), region=REGION, manifest=manifest or Manifest(None, URL),
                          opener=kwargs.pop("opener", self.url), sleep=self.sleeps.append, **kwargs)

    def local_reference(self):
        """The same ledger imported in local mode (once): what the remote store must end up holding."""
        path = self.base / "reference.sqlite3"
        if not hasattr(self, "_reference"):
            self._reference = SqliteItemStore(path)
            self.addCleanup(self._reference.close)
            Importer(self._reference, None).run(self.ledger)
        return self._reference

    def items_of(self, store):
        """Every item of store under the partitions the local import writes (DynamoDB has no table scan here)."""
        self.local_reference()
        found = []
        for pk in sorted({pk for pk, _sk, _body in all_items(self.base / "reference.sqlite3")}):
            found.extend(store.query(pk))
        return sorted(found, key=lambda item: (item["pk"], item["sk"]))

    def test_a_second_run_adds_no_item(self):
        first = remote_import(self.ledger, self.sink())
        self.assertEqual(first["errors"], [])
        self.assertEqual(first["conflicts"], [])
        self.assertTrue(first["complete"])
        self.assertGreater(first["added"], 0)
        self.assertEqual(first["server_added"], first["added"])
        reference = self.local_reference()
        before = self.items_of(self.store)
        second = remote_import(self.ledger, self.sink())
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["server_added"], 0)
        self.assertEqual(second["existing"], first["added"] + first["existing"])
        self.assertEqual(self.items_of(self.store), before)
        self.assertEqual(before, self.items_of(reference))

    def test_the_manifest_lets_an_unchanged_ledger_send_nothing(self):
        manifest_path = self.base / "state" / "manifest.json"
        first = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertGreater(first["requests"], 0)
        requests_before = len(self.url.bodies)
        second = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertEqual(len(self.url.bodies), requests_before)
        self.assertEqual((second["requests"], second["added"], second["cached"]),
                         (0, 0, first["added"] + first["existing"] - first["cached"]))
        write(self.ledger / T1 / "inbox" / "1-200-cc.json", '{"text":"new"}')
        third = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertEqual((third["requests"], third["sent"], third["added_by_kind"]), (1, 1, {"message": 1}))
        self.assertEqual(self.store.get(model.worker_pk(T1, 1), "MSG#1-200-cc.json")["body"], '{"text":"new"}')

    def test_a_manifest_for_another_url_is_ignored(self):
        manifest_path = self.base / "manifest.json"
        remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, "https://other.example/")))
        again = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertEqual(again["cached"], 0)
        self.assertGreater(again["requests"], 0)

    def test_reader_and_worker_sessions_cannot_import(self):
        for credentials in (READER, WORKER):
            with self.subTest(credentials.access_key), self.assertRaises(Forbidden):
                remote_import(self.ledger, self.sink(credentials))
        self.assertEqual(self.store.query(model.head_key(T1)[0]), [])

    def test_a_wrong_signature_is_refused_before_the_handler(self):
        forged = sigv4.Credentials(CONTROLLER.access_key, "not-the-secret", CONTROLLER.session_token)
        with self.assertRaises(Forbidden):
            remote_import(self.ledger, self.sink(forged))
        self.assertEqual(self.store.query(model.head_key(T1)[0]), [])

    def test_a_secret_shaped_value_never_leaves_the_host(self):
        secret = "ghp_" + "A1b2C3d4" * 4 + "Zz9Y"
        write(self.ledger / T1 / "inbox" / "1-300-dd.json", json.dumps({"text": "token " + secret}))
        receipt = remote_import(self.ledger, self.sink())
        self.assertFalse(any(secret.encode() in body for body in self.url.bodies))
        self.assertEqual([(error["kind"], error["key"][1]) for error in receipt["errors"]],
                         [("message", "MSG#1-300-dd.json")])
        self.assertEqual(receipt["withheld"], 1)
        self.assertIsNone(self.store.get(model.worker_pk(T1, 1), "MSG#1-300-dd.json"))

    def test_the_server_rejects_a_secret_shaped_item_sent_by_another_client(self):
        item = {"pk": "T#" + T1, "sk": "MSG#x", "body": "AK" + "IA" + "ABCDEFGHIJKLMNOP"}
        status, body = ledger_import.handle_import(self.store, {"type": "import", "items": [item]},
                                                   CALLERS[CONTROLLER.access_key][1])
        self.assertEqual((status, body["results"][0]["status"]), (200, "rejected"))
        self.assertNotIn("ABCDEFGHIJKLMNOP", json.dumps(body))
        self.assertIsNone(self.store.get("T#" + T1, "MSG#x"))

    def test_a_request_budget_stops_the_run_and_the_next_run_finishes_it(self):
        manifest_path = self.base / "manifest.json"
        partial = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL), max_requests=1))
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["requests"], 1)
        self.assertIsNone(self.store.get(*model.head_key(T1)))   # a task's HEAD goes in its last request
        rest = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertTrue(rest["complete"])
        self.assertEqual(rest["errors"], [])
        self.assertEqual(self.items_of(self.store), self.items_of(self.local_reference()))

    def test_throttling_is_retried_and_then_reported_unavailable(self):
        url = FunctionUrl(self.store, [(503, {"error": "unavailable", "kind": "throttled"})] * 2)
        receipt = remote_import(self.ledger, self.sink(opener=url))
        self.assertTrue(receipt["complete"])
        self.assertEqual(len(self.sleeps), 2)
        failing = FunctionUrl(self.store, [(429, {})] * 4)
        with self.assertRaises(model.Unavailable) as caught:
            remote_import(self.ledger, self.sink(opener=failing))
        self.assertEqual(caught.exception.kind, "throttled")
        self.assertEqual(len(failing.bodies), 4)

    def test_an_undeployed_function_is_unconfigured_without_retries(self):
        stub = FunctionUrl(self.store, [(503, {"error": "not_deployed", "role": "control"})] * 4)
        with self.assertRaises(model.Unavailable) as caught:
            remote_import(self.ledger, self.sink(opener=stub))
        self.assertEqual((caught.exception.kind, len(stub.bodies)), ("unconfigured", 1))

    def test_a_smoke_ttl_is_stamped_on_every_item(self):
        receipt = remote_import(self.ledger, self.sink(), ttl=4_000_000_000)
        self.assertEqual(receipt["errors"], [])
        items = self.items_of(self.store)
        self.assertTrue(items)
        self.assertEqual({item.get("ttl") for item in items}, {4_000_000_000})


    # Review B1: a run killed by TimeoutStartSec, shutdown or OOM runs no `finally`.
    def test_a_run_killed_midway_resumes_where_it_stopped(self):
        path = self.base / "state" / "manifest.json"

        class Killed(BaseException):
            pass

        def opener(request, timeout=None):
            if len(self.url.bodies) == 3:
                raise Killed()
            return self.url(request, timeout)
        manifest = Manifest(path, URL)
        manifest.save = lambda: None   # SIGTERM: the end-of-run save never happens
        with self.assertRaises(Killed):
            remote_import(self.ledger, self.sink(manifest=manifest, opener=opener))
        held_after_kill = len(Manifest(path, URL).held)
        resumed = remote_import(self.ledger, self.sink(manifest=Manifest(path, URL)))
        self.assertGreater(held_after_kill, 0)
        self.assertEqual(resumed["cached"], held_after_kill)
        self.assertTrue(resumed["complete"])
        self.assertEqual(self.items_of(self.store), self.items_of(self.local_reference()))

    def test_a_deadline_ends_the_run_before_the_unit_timeout(self):
        now = [0.0]

        def opener(request, timeout=None):
            now[0] += 100.0   # each request takes 100 s of wall clock
            return self.url(request, timeout)
        receipt = remote_import(self.ledger, self.sink(opener=opener, deadline=250, clock=lambda: now[0]))
        self.assertFalse(receipt["complete"])
        self.assertEqual(receipt["requests"], 3)

    # Review B2: a live ledger must never leave events past HEAD, or a HEAD over an older snapshot.
    def change_task(self, task_id, note):
        path = self.ledger / task_id / "task.json"
        task = json.loads(path.read_bytes())
        task["history"].append({"at": "2026-12-10T00:00:00+00:00", "state": task["state"], "note": note,
                                "evidence": []})
        task["updated_at"] = "2026-12-10T00:00:00+00:00"
        path.write_bytes(model.render_task(task))

    def assert_events_end_at_head(self, task_id):
        head = self.store.get(*model.head_key(task_id))
        seqs = [json.loads(item["doc"])["seq"] for item in self.store.query("T#" + task_id, prefix="EV#")]
        self.assertEqual(max(seqs, default=0), head["seq"] if head else max(seqs, default=0))
        return head, seqs

    def test_a_task_changed_after_its_import_is_refused_whole(self):
        remote_import(self.ledger, self.sink())
        head_before, seqs_before = self.assert_events_end_at_head(T2)
        self.change_task(T2, "reported again")
        again = remote_import(self.ledger, self.sink())
        head_after, seqs_after = self.assert_events_end_at_head(T2)
        self.assertEqual((head_after, seqs_after), (head_before, seqs_before))
        self.assertIn(T2, again["changed_after_import"])
        self.assertEqual(again["added_by_kind"].get("event", 0), 0)

    def test_a_task_changed_between_a_stopped_run_and_its_resume_gets_no_head(self):
        manifest_path = self.base / "manifest.json"
        # T1 takes two requests (its items, its HEAD); T2's items are the third; the run stops before T2's HEAD.
        remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL), max_requests=3))
        self.assertIsNone(self.store.get(*model.head_key(T2)))
        self.change_task(T2, "changed while the import was paused")
        resumed = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertIsNone(self.store.get(*model.head_key(T2)))
        self.assertIn(T2, resumed["changed_after_import"])
        again = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)))
        self.assertEqual(again["requests"], 0)   # the refused task is remembered by its sha: no request
        self.assertIn(T2, again["changed_after_import"])

    def test_the_loop_imports_only_quiescent_terminal_tasks(self):
        later = time.time() + 3600
        receipt = remote_import(self.ledger, self.sink(), loop=True, now=later, quiet_seconds=600)
        self.assertEqual((receipt["tasks"], receipt["skipped_live"]), (1, 1))
        self.assertIsNotNone(self.store.get(*model.head_key(T2)))
        self.assertEqual(self.store.query("T#" + T1), [])
        self.assertEqual(self.store.query(model.journal_pk("2026-12-08")), [])   # shared items wait for the flip
        fresh = FunctionUrl(self.make_second_store())
        busy = remote_import(self.ledger, self.sink(opener=fresh), loop=True, now=time.time(), quiet_seconds=600)
        self.assertEqual((busy["tasks"], busy["skipped_live"], fresh.bodies), (0, 2, []))

    def test_a_manifest_of_the_wrong_shape_starts_empty(self):
        path = self.base / "manifest.json"
        path.write_text(json.dumps({"target": URL, "held": [], "conflicts": {}}), encoding="utf-8")
        receipt = remote_import(self.ledger, self.sink(manifest=Manifest(path, URL)))
        self.assertTrue(receipt["complete"])
        self.assertEqual(receipt["cached"], 0)

    def test_a_non_json_answer_is_unavailable(self):
        def opener(request, timeout=None):
            return Response(200, b"<html>gateway</html>")
        with self.assertRaises(model.Unavailable) as caught:
            remote_import(self.ledger, self.sink(opener=opener))
        self.assertEqual(caught.exception.kind, "network")

    # Review NB1 / NB2: the loop's selection on a ledger shaped like the real one.
    def settled_copy(self, task_id):
        """A settled task like T2 under another id, with no lineage (so its items are its own)."""
        task = json.loads((self.ledger / T2 / "task.json").read_bytes())
        for field in ("origin", "lineage"):
            task.pop(field, None)
        task["id"] = task_id
        folder = self.ledger / task_id
        folder.mkdir(mode=0o700)
        (folder / "task.json").write_bytes(model.render_task(task))
        return folder

    def heads(self, ids):
        return [task_id for task_id in ids if self.store.get(*model.head_key(task_id))]

    def test_a_dangling_symlink_in_one_task_does_not_stop_the_others(self):
        good = [self.settled_copy("a" * 16), self.settled_copy("c" * 16)]
        broken = self.settled_copy("b" * 16)
        (broken / "work" / "repo").mkdir(parents=True)
        (broken / "work" / "repo" / "link").symlink_to(broken / "gone")
        (broken / "dangling").symlink_to(broken / "gone-too")
        receipt = remote_import(self.ledger, self.sink(), loop=True, now=time.time() + 3600)
        self.assertTrue(receipt["complete"])
        self.assertEqual(self.heads([path.name for path in good] + [broken.name]),
                         [good[0].name, good[1].name, broken.name])

    def test_an_unreadable_task_is_skipped_with_its_error_class_and_the_run_goes_on(self):
        good = [self.settled_copy("a" * 16), self.settled_copy("c" * 16)]
        locked = self.settled_copy("b" * 16)
        (locked / "inbox").mkdir()
        (locked / "inbox").chmod(0)
        self.addCleanup((locked / "inbox").chmod, 0o700)
        receipt = remote_import(self.ledger, self.sink(), loop=True, now=time.time() + 3600)
        self.assertEqual(receipt["skipped_error"], [{"task": locked.name, "error": "PermissionError"}])
        self.assertEqual(self.heads([path.name for path in good]), [path.name for path in good])
        self.assertEqual(receipt["errors"], [])

    def test_the_deadline_bounds_the_scan_and_repeated_runs_converge(self):
        ids = [f"{n:016x}" for n in range(0xa0, 0xa8)]
        for task_id in ids:
            self.settled_copy(task_id)
        manifest_path = self.base / "manifest.json"
        ticks = [0]

        def clock():   # every look at the clock costs one second: the scan itself spends the budget
            ticks[0] += 1
            return ticks[0]
        runs = []
        for _ in range(20):
            ticks[0] = 0
            receipt = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL), deadline=12,
                                                           clock=clock), loop=True, now=time.time() + 3600)
            runs.append(receipt)
            self.assertLessEqual(ticks[0], 12 + ledger_import.RETRIES + 2)   # bounded work per run
            if receipt["complete"]:
                break
        self.assertGreater(len(runs), 2)
        self.assertTrue(runs[-1]["complete"])
        self.assertEqual(self.heads(ids + [T2]), ids + [T2])
        steady = remote_import(self.ledger, self.sink(manifest=Manifest(manifest_path, URL)), loop=True,
                               now=time.time() + 3600)
        self.assertEqual((steady["requests"], steady["already_imported"]), (0, len(ids) + 1))

    def test_a_scan_with_nothing_to_send_still_stops_at_the_deadline(self):
        ids = [f"{n:016x}" for n in range(0xb0, 0xb6)]
        for task_id in ids:
            self.settled_copy(task_id)
        now = [0.0]

        def slow_clock():
            now[0] += 50.0   # each task's look costs 50 s (a large tree on the old code)
            return now[0]
        receipt = remote_import(self.ledger, self.sink(deadline=200, clock=slow_clock), loop=True,
                                now=time.time() - 3600)   # nothing is quiet yet: no request is ever made
        self.assertEqual(receipt["requests"], 0)
        self.assertFalse(receipt["complete"])
        self.assertLess(receipt["skipped_live"], len(ids) + 2)


    def test_a_task_whose_snapshot_is_withheld_sends_nothing(self):
        """Review N-a: the guard rests on EV#1, so a task without it on the server sends no item at all."""
        folder = self.settled_copy("d" * 16)
        task = json.loads((folder / "task.json").read_bytes())
        task["topic"] = "key " + "AK" + "IA" + "ABCDEFGHIJKLMNOP"
        (folder / "task.json").write_bytes(model.render_task(task))
        receipt = remote_import(self.ledger, self.sink(), loop=True, now=time.time() + 3600)
        self.assertEqual(self.store.query("T#" + "d" * 16), [])
        self.assertIn({"task": "d" * 16, "error": "the imported snapshot (EV#1) is withheld; task not sent"},
                      receipt["errors"])
        self.assertFalse(any(b"ABCDEFGHIJKLMNOP" in body for body in self.url.bodies))

    def test_an_append_after_a_torn_log_line_stays_readable(self):
        """Review N-c."""
        path = self.base / "manifest.json"
        manifest = Manifest(path, URL)
        manifest.log_path.write_text('{"t":"' + URL + '","s":"held","k":"a\\tb","d":"x', encoding="utf-8")
        manifest.record({"pk": "P", "sk": "S"}, {"status": "added"})
        manifest.commit()
        self.assertIn("P\tS", Manifest(path, URL).held)


class SqliteRemoteImport(RemoteImportCases, unittest.TestCase):
    def make_store(self, name="server.sqlite3"):
        store = SqliteItemStore(self.base / name)
        self.addCleanup(store.close)
        return store

    def make_second_store(self):
        return self.make_store("second.sqlite3")


def _endpoint_reason():
    if not ENDPOINT:
        return "COS_LEDGER_DYNAMODB_ENDPOINT is not set"
    import socket
    from urllib.parse import urlsplit
    parts = urlsplit(ENDPOINT)
    try:
        socket.create_connection((parts.hostname, parts.port or 80), timeout=2).close()
    except OSError as error:
        return f"DynamoDB Local at {ENDPOINT} is unreachable: {error}"
    return None


REASON = _endpoint_reason()
if REASON:
    print(f"test_ledger_import_remote: dynamodb-local fixture skipped: {REASON}", file=sys.stderr)


@unittest.skipIf(REASON, REASON or "")
class DynamoRemoteImport(RemoteImportCases, unittest.TestCase):
    def make_store(self):
        store = DynamoItemStore("remote-import-" + uuid.uuid4().hex[:12], endpoint=ENDPOINT)
        store.create_table()
        self.addCleanup(store.delete_table)
        return store

    def make_second_store(self):
        return self.make_store()


class RemoteConfigTests(unittest.TestCase):
    def config(self, **changes):
        data = {"schema": 1, "boundary": "personal", "backend": "files", "region": REGION,
                "urls": {"control": URL}, "roles": {"controller": "arn:aws:iam::123456789012:role/cos-ledger-controller"},
                "source_profile": "pve-bootstrap-ssm", "session_name": "lab-dev"} | changes
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_a_personal_config_on_a_personal_host_loads(self):
        self.assertEqual(load_remote_config(self.config(), hostname="lab-dev")["session_name"], "lab-dev")

    def test_a_url_or_region_that_could_carry_a_token_elsewhere_fails_closed(self):
        """Review B3: checked before any credential is fetched or any signed request is sent."""
        good = "https://" + "a" * 32 + ".lambda-url.ap-northeast-1.on.aws/"
        variants = {
            "plain http": {"urls": {"control": good.replace("https", "http")}},
            "foreign host": {"urls": {"control": "https://attacker.example/"}},
            "lookalike host": {"urls": {"control": "https://" + "a" * 32 + ".lambda-url.ap-northeast-1.on.aws.attacker.example/"}},
            "other region": {"urls": {"control": good.replace("ap-northeast-1", "us-east-1")}},
            "userinfo": {"urls": {"control": good.replace("//", "//u:p@", 1)}},
            "port": {"urls": {"control": good.replace(".aws/", ".aws:8443/")}},
            "port that is not a number": {"urls": {"control": good.replace(".aws/", ".aws:x/")}},
            "region carries a host": {"region": "x.attacker.example/#"},
            "other role": {"roles": {"controller": "arn:aws:iam::123456789012:role/admin"}},
            "urls is a string": {"urls": good},
        }
        self.assertEqual(load_remote_config(self.config(urls={"control": good}), hostname="lab-dev")["urls"]["control"],
                         good)
        for name, change in variants.items():
            with self.subTest(name), self.assertRaises(model.Unavailable) as caught:
                load_remote_config(self.config(**change), hostname="lab-dev")
            self.assertEqual(caught.exception.kind, "unconfigured")

    def test_the_work_boundary_and_work_hosts_fail_closed(self):
        for path, host in ((self.config(boundary="work"), "lab-dev"), (self.config(), "AB12CD34EF"),
                           (self.config(), "smp-dev-instance-1"), (self.config(session_name=""), "lab-dev"),
                           (Path("/nonexistent/cos-ledger.json"), "lab-dev")):
            with self.subTest(str(path), host=host), self.assertRaises(model.Unavailable) as caught:
                load_remote_config(path, hostname=host)
            self.assertEqual(caught.exception.kind, "unconfigured")

    def test_work_claude_is_a_work_host(self):
        """Review note N3 (review M4w N2): a personal config on work-cloud never reaches the remote path."""
        for host in ("work-cloud", "WORK-CLOUD"):
            with self.subTest(host=host), self.assertRaisesRegex(model.Unavailable, "never reaches"):
                load_remote_config(self.config(), hostname=host)

    def test_the_shared_boundary_guard_refuses_what_ledger_store_refuses(self):
        """Review note N4 (review M4w N3): the importer runs ledger_store.check_boundary too, so a personal config
        that names the work-only sqlite backend is refused before any credential is read."""
        for change in ({"backend": "sqlite", "path": "/tmp/ledger.sqlite3"}, {"backend": "sqlite"}):
            with self.subTest(change=change), self.assertRaisesRegex(model.Unavailable, "is for boundary"):
                load_remote_config(self.config(**change), hostname="lab-dev")
        self.assertEqual(load_remote_config(self.config(), hostname="lab-dev")["boundary"], "personal")


if __name__ == "__main__":
    unittest.main()

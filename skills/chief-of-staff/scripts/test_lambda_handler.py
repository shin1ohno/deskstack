"""The cos-ledger Lambda handler (lambda_handler.py) driven through its entry point with function URL events.

Every case calls lambda_handler.lambda_handler(event, None, environ={"ROLE": ...}, store=...) the way Lambda
does after AWS_IAM auth: the caller ARN sits in requestContext.authorizer.iam.userArn. The store is SQLite in
a temp dir (the in-process fake), and also DynamoDB Local when COS_LEDGER_DYNAMODB_ENDPOINT names one (CI job
cos-ledger-conformance). ImporterThroughHandler runs PR 1439's importer client (ledger_import.RemoteSink and
remote_import) straight into the handler: client request -> SigV4 check -> handler -> store -> client response.
"""

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lambda_handler  # noqa: E402
import ledger_client  # noqa: E402
import ledger_model as model  # noqa: E402
from item_store import DynamoItemStore, FaultyItemStore, SqliteItemStore  # noqa: E402
from ledger_import import Forbidden, Importer, Manifest, RemoteSink, remote_import  # noqa: E402
from test_ledger_import import T1, build_ledger, skills_record  # noqa: E402
from test_ledger_import_remote import (CALLERS, CONTROLLER, READER, REGION, URL, WORKER, FunctionUrl,  # noqa: E402
                                       Response, Static, http_error)

ACCOUNT = "123456789012"
ENDPOINT = os.environ.get("COS_LEDGER_DYNAMODB_ENDPOINT", "")
OWNER = "/run/herdr.sock#w1:p1"
TASK = "a1b2c3d4e5f60718"
OTHER_TASK = "0f0e0d0c0b0a0908"
CONTROLLER_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/lab-dev"
READER_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-reader/lab-dev"
MAC_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/mac.mini"
# The deployment names the legacy controller host's session (home-monitor cos-ledger.tf); the code has no default.
DEPLOYED = {"CONTROLLER_LEGACY_SESSION": "lab-dev"}
MAC_OWNER = "mac.mini#w9:p9"          # a host-qualified controller id of the mac.mini session
OTHER_ACCOUNT = "210987654321"
SENTINEL = "body-sentinel-7f3a"
SECRET = "ghp_" + "A1b2C3d4" * 4 + "Zz9Y"


def worker_arn(task=TASK, attempt=1):
    return f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-worker/w.{task}.{attempt}"


def event(body, caller, *, method="POST", b64=False):
    raw = body if isinstance(body, str) else json.dumps(body)
    if b64:
        raw = base64.b64encode(raw.encode()).decode()
    return {"version": "2.0", "rawPath": "/", "body": raw, "isBase64Encoded": b64,
            "headers": {"x-probe-header": "header-sentinel-91c2", "content-type": "application/json"},
            "requestContext": {"accountId": ACCOUNT, "http": {"method": method},
                               "authorizer": {"iam": {"userArn": caller, "accountId": ACCOUNT}}}}


class Exploding:
    """A store whose reads fail with an unexpected error that carries text the log must not repeat."""

    def get(self, *_args, **_kwargs):
        raise RuntimeError("leaky-detail-55aa")

    query = get


class Counting:
    """Passes every call to the store and counts the Query calls (the per-request read cost)."""

    def __init__(self, inner):
        self.inner, self.queries = inner, 0

    def query(self, *args, **kwargs):
        self.queries += 1
        return self.inner.query(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class HandlerCases:
    """Shared cases; make_store() gives the table behind the three functions."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.base.chmod(0o700)
        self.store = self.make_store()
        self.logs = []

    def call(self, role, caller, body, *, store=None, environ=None, **kwargs):
        """-> (status, payload, headers). Appends the request's stdout lines to self.logs."""
        return self.raw(role, event(body, caller, **kwargs), store=store, environ=environ)

    def raw(self, role, sent, *, store=None, environ=None):
        """One prepared event through the entry point -> (status, payload, headers)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answer = lambda_handler.lambda_handler(sent, None,
                                                   environ={"ROLE": role, **DEPLOYED} if environ is None else environ,
                                                   store=self.store if store is None else store)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, "one log line per request")
        self.logs.append(json.loads(lines[0]))
        return answer["statusCode"], json.loads(answer["body"]), answer["headers"]

    def ok(self, role, caller, body, **kwargs):
        status, payload, _headers = self.call(role, caller, body, **kwargs)
        self.assertEqual(status, 200, payload)
        return payload["result"]

    def command(self, kind, task_id=TASK, expected=None, epoch=1, request=None, **payload):
        return {"op": "submit", "command": {"type": kind, "task_id": task_id,
                                            "request_id": request or "req-" + uuid.uuid4().hex[:12],
                                            "actor": OWNER, "lease_epoch": epoch, "expected_seq": expected,
                                            "payload": payload}}

    def lease(self):
        return self.ok("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER})["epoch"]

    def new(self, task_id=TASK, **payload):
        payload = {"topic": "t", "cwd": "/tmp", "scope": "s", "acceptance": ["a"], **payload}
        return self.ok("control", CONTROLLER_ARN, self.command("new", task_id, **payload))

    def started(self, task_id=TASK):
        """A task with attempt 1 reserved and bound; returns the attempt nonce the brief would carry."""
        self.epoch = self.lease()
        self.new(task_id, fresh_worker=True)
        nonce = self.ok("control", CONTROLLER_ARN, self.command("attempt", task_id, reason="go"))["response"]["nonce"]
        self.ok("control", CONTROLLER_ARN, self.command("bind", task_id, pane="w2:p2"))
        return nonce

    def head(self, task_id=TASK):
        return self.store.get(*model.head_key(task_id))

    # ---------------------------------------------------------------------------------------------------
    # control and read

    def test_control_commits_commands_and_the_read_function_sees_them(self):
        self.assertEqual(self.lease(), 1)
        created = self.new(topic="first topic")
        self.assertEqual((created["task_id"], created["seq"], created["replayed"]), (TASK, 1, False))
        updated = self.ok("control", CONTROLLER_ARN, self.command("update", expected=1, state="needs-user", note="n"))
        self.assertEqual(updated["seq"], 2)
        task = self.ok("read", READER_ARN, {"op": "task", "task_id": TASK})
        self.assertEqual((task["topic"], task["state"], task["owner"]), ("first topic", "needs-user", OWNER))
        self.assertEqual(self.ok("read", CONTROLLER_ARN, {"op": "head", "task_id": TASK})["seq"], 2)
        self.assertEqual([item["sk"] for item in self.ok("read", READER_ARN, {"op": "live", "owner": OWNER})],
                         ["L#" + TASK])
        self.assertEqual(self.logs[-1]["op"], "live")

    def test_a_replayed_request_id_returns_the_stored_response(self):
        self.lease()
        body = self.command("new", request="same", topic="t", cwd="/tmp", scope="s", acceptance=["a"])
        first = self.ok("control", CONTROLLER_ARN, body)
        again = self.ok("control", CONTROLLER_ARN, body)
        self.assertEqual((again["seq"], again["replayed"], again["response"]), (1, True, first["response"]))
        self.assertEqual(len(self.store.query("T#" + TASK, prefix="EV#")), 1)

    def test_a_stale_expected_seq_is_409_with_the_current_seq(self):
        self.lease()
        self.new()
        self.ok("control", CONTROLLER_ARN, self.command("update", expected=1, state="needs-user", note="n"))
        status, payload, _ = self.call("control", CONTROLLER_ARN,
                                       self.command("update", expected=1, state="cancelled", note="late"))
        self.assertEqual((status, payload["error"], payload["current_seq"]), (409, "conflict", 2))
        self.assertEqual(self.head()["seq"], 2)

    def test_a_superseded_lease_is_409(self):
        self.lease()
        status, payload, _ = self.call("control", CONTROLLER_ARN,
                                       {"op": "lease", "controller": OWNER, "expected_epoch": 0})
        self.assertEqual((status, payload["reason"]), (409, "lease_superseded"))

    def test_a_broken_rule_is_422_with_the_kernel_text(self):
        self.lease()
        status, payload, _ = self.call("control", CONTROLLER_ARN, self.command("update", expected=1, note="n"))
        self.assertEqual((status, payload), (422, {"error": "rejected", "detail": "unknown task"}))
        self.new()
        status, payload, _ = self.call("control", CONTROLLER_ARN, self.command(
            "new", topic="t", cwd="/tmp", scope="s", acceptance=["a"]))
        self.assertEqual((status, payload["detail"]), (422, "task already exists"))

    def test_a_secret_shaped_value_is_422_naming_the_field_never_the_value(self):
        self.lease()
        status, payload, _ = self.call("control", CONTROLLER_ARN, self.command(
            "new", topic="token " + SECRET, cwd="/tmp", scope="s", acceptance=["a"]))
        self.assertEqual((status, payload), (422, {"error": "secret", "field": "payload.topic"}))
        self.assertIsNone(self.head())
        self.assertNotIn(SECRET, json.dumps(self.logs))

    def test_journal_and_blob_commit_on_the_control_function(self):
        self.ok("control", CONTROLLER_ARN, {"op": "journal", "day": "2026-12-10", "text": "note one"})
        lines = self.ok("read", READER_ARN, {"op": "journal_lines", "day": "2026-12-10"})
        self.assertEqual([line["text"] for line in lines], ["note one\n"])
        sha = "b" * 64
        first = self.ok("control", CONTROLLER_ARN, {"op": "blob_commit", "sha256": sha, "size": 3})
        again = self.ok("control", CONTROLLER_ARN, {"op": "blob_commit", "sha256": sha, "size": 3})
        self.assertEqual((first["existing"], again["existing"]), (False, True))
        self.assertEqual(self.store.get(*model.blob_key(sha))["size"], 3)

    def test_done_and_open_prs_reads(self):
        self.assertEqual(self.ok("read", READER_ARN, {"op": "done", "month": "2026-12"}), [])
        self.assertEqual(self.ok("read", READER_ARN, {"op": "open_prs", "repo": "sample-co/setup"}), [])

    # ---------------------------------------------------------------------------------------------------
    # The contract of M9 plan section 4.1: lease claims, save, record and task_list

    def task_json(self, state="queued", **fields):
        return {"id": TASK, "owner": OWNER, "topic": "t", "cwd": "/tmp", "scope": "s", "acceptance": ["a"],
                "state": state, "max_attempts": 3, "attempts": [],
                "history": [{"at": "2026-12-20T00:00:00+00:00", "state": "queued", "note": "Task created",
                             "evidence": []}],
                "fresh_worker": False, "contract": "legacy", "created_at": "2026-12-20T00:00:00+00:00",
                "last_report": None, "report_pending": False, "updated_at": "2026-12-20T00:00:00+00:00", **fields}

    def save(self, before, after, *, expected, epoch=1, request="save-0001", actor=OWNER):
        """The submit body of one save; None leaves a field out of the request."""
        entry = ledger_client.mirror_request(model.render_task(before) if before else None,
                                             model.render_task(after), "update")
        command = {"type": "save", "task_id": after["id"], "request_id": request, "actor": actor,
                   "lease_epoch": epoch, "expected_seq": expected,
                   "payload": entry["arguments"]["command"]["payload"]}
        return {"op": "submit", "command": {key: value for key, value in command.items() if value is not None}}

    def test_a_lost_lease_answer_is_replayed(self):
        self.lease()
        body = {"op": "lease", "controller": OWNER, "expected_epoch": 1, "request_id": "claim-0001"}
        lost = FaultyItemStore(self.store, [("after", model.Unavailable("network"))])
        status, payload, _ = self.call("control", CONTROLLER_ARN, body, store=lost)
        self.assertEqual((status, payload), (200, {"result": {"epoch": 2, "replayed": True}}))
        self.assertEqual(self.ok("control", CONTROLLER_ARN, body), {"epoch": 2, "replayed": True})
        self.assertEqual(self.store.get(*model.lease_key(OWNER))["epoch"], 2)
        self.assertEqual(self.ok("control", CONTROLLER_ARN, {**body, "expected_epoch": 2, "request_id": "claim-0002"}),
                         {"epoch": 3, "replayed": False})
        status, payload, _ = self.call("control", CONTROLLER_ARN, body)   # claim-0001 was replaced
        self.assertEqual((status, payload), (409, {"error": "conflict", "reason": "lease_superseded",
                                                   "current_seq": 3}))

    def test_a_lease_without_a_request_id_answers_as_before(self):
        self.assertEqual(self.ok("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER}), {"epoch": 1})
        self.assertEqual(set(self.store.get(*model.lease_key(OWNER))), {"pk", "sk", "epoch", "holder", "since"})

    def test_a_malformed_lease_request_id_is_422_and_takes_nothing(self):
        for bad in ("short", "x" * 65, "has space", "claim/0001", "claim-0001\n", "", 12345678):
            with self.subTest(request_id=bad):
                status, _payload, _ = self.call("control", CONTROLLER_ARN, {
                    "op": "lease", "controller": OWNER, "request_id": bad})
                self.assertEqual(status, 422)
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        for good in ("x" * 8, "A_b-" * 16):
            self.ok("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER, "request_id": good})

    def test_save_answers_and_refusals(self):
        self.lease()
        first = self.task_json()
        created = self.ok("control", CONTROLLER_ARN, self.save(None, first, expected=0))
        self.assertEqual(set(created), {"task_id", "seq", "response", "replayed"})
        self.assertEqual((created["task_id"], created["replayed"]), (TASK, False))
        seq = created["seq"]
        second = self.task_json("cancelled", report_pending=True)
        good = self.save(first, second, expected=seq, request="save-0002")
        for name, body, want in (
                ("stale seq", self.save(first, second, expected=0, request="save-0003"),
                 (409, {"error": "conflict", "reason": "conflict", "current_seq": seq})),
                ("superseded lease", self.save(first, second, expected=seq, epoch=7, request="save-0004"),
                 (409, {"error": "conflict", "reason": "lease_superseded", "current_seq": 1}))):
            with self.subTest(name):
                self.assertEqual(self.call("control", CONTROLLER_ARN, body)[:2], want)
        for name, body in (("no seq", self.save(first, second, expected=None, request="save-0005")),
                           ("no epoch", self.save(first, second, expected=seq, epoch=None, request="save-0006"))):
            with self.subTest(name):
                status, payload, _ = self.call("control", CONTROLLER_ARN, body)
                self.assertEqual((status, payload["error"]), (422, "rejected"))
        self.assertEqual(self.head()["seq"], seq)
        saved = self.ok("control", CONTROLLER_ARN, good)
        self.assertEqual((saved["seq"], saved["replayed"]), (seq + 1, False))
        again = self.ok("control", CONTROLLER_ARN, good)
        self.assertEqual((again["seq"], again["replayed"], again["response"]), (seq + 1, True, saved["response"]))
        self.assertEqual(self.ok("read", READER_ARN, {"op": "task", "task_id": TASK}), second)

    def test_a_save_that_breaks_a_rule_of_the_commands_is_422_and_changes_nothing(self):
        self.lease()
        first = self.task_json()
        seq = self.ok("control", CONTROLLER_ARN, self.save(None, first, expected=0))["seq"]
        attempts = [{"number": n, "nonce": "1" * 16, "pane": None} for n in (1, 2)]
        for number, (name, after) in enumerate({
                "two attempts at once": {**first, "state": "starting", "attempts": attempts},
                "a new owner without a lease": {**first, "owner": OWNER + "9"}}.items()):
            with self.subTest(name):
                status, payload, _ = self.call("control", CONTROLLER_ARN, self.save(
                    first, after, expected=seq, request=f"save-100{number}"))
                self.assertEqual((status, payload["error"]), (422, "rejected"))
        self.assertEqual(self.ok("read", READER_ARN, {"op": "record", "task_id": TASK})["seq"], seq)
        self.assertEqual(self.ok("read", READER_ARN, {"op": "task", "task_id": TASK}), first)

    def test_save_runs_only_for_the_owning_controller_session(self):
        self.lease()
        body = self.save(None, self.task_json(), expected=0)
        for role, caller in (("control", MAC_ARN), ("control", READER_ARN), ("control", worker_arn()),
                             ("work", worker_arn()), ("read", CONTROLLER_ARN)):
            with self.subTest(role=role, caller=caller):
                self.assertEqual(self.call(role, caller, body)[0], 403)
        self.assertIsNone(self.head())

    def test_a_save_of_a_malformed_task_is_422_never_an_internal_error(self):
        self.lease()
        for fields in ({"attempts": [{"number": "one"}]}, {"pr": [{}]}, {"linear": {"child": 1}}, {"history": None},
                       {"origin": {"x": 1}}, {"state": ["queued"]}):
            with self.subTest(fields=fields):
                after = self.task_json(**fields)
                body = {"op": "submit", "command": {
                    "type": "save", "task_id": TASK, "request_id": "save-0001", "actor": OWNER, "lease_epoch": 1,
                    "expected_seq": 0, "payload": {"source": "new", "before_sha256": None,
                                                   "after_sha256": model.task_digest(after), "snapshot": after}}}
                self.assertEqual(self.call("control", CONTROLLER_ARN, body)[0], 422)
        self.assertIsNone(self.head())

    def test_record_carries_seq_and_digest(self):
        self.lease()
        task = self.task_json()
        seq = self.ok("control", CONTROLLER_ARN, self.save(None, task, expected=0))["seq"]
        for caller in (CONTROLLER_ARN, READER_ARN):
            self.assertEqual(self.ok("read", caller, {"op": "record", "task_id": TASK}),
                             {"task_id": TASK, "seq": seq, "sha256": model.task_digest(task), "task": task})
        self.assertEqual((self.logs[-1]["task_id"], self.logs[-1]["seq"]), (TASK, seq))
        self.assertEqual(self.call("read", READER_ARN, {"op": "record", "task_id": OTHER_TASK})[:2],
                         (422, {"error": "rejected", "detail": "unknown task"}))
        self.assertEqual(self.call("read", READER_ARN, {"op": "record", "task_id": "../etc"})[0], 422)
        self.assertEqual(self.call("control", CONTROLLER_ARN, {"op": "record", "task_id": TASK})[0], 403)

    def test_live_rows_carry_the_contract_fields_of_the_last_save(self):
        self.lease()
        first = self.task_json()
        seq = self.ok("control", CONTROLLER_ARN, self.save(None, first, expected=0))["seq"]
        second = self.task_json("needs-user", report_pending=True)
        seq = self.ok("control", CONTROLLER_ARN, self.save(first, second, expected=seq, request="save-0002"))["seq"]
        row, = self.ok("read", READER_ARN, {"op": "live", "owner": OWNER})
        self.assertEqual({key: row[key] for key in ("task", "state", "topic", "attempt", "report_pending", "seq")},
                         {"task": TASK, "state": "needs-user", "topic": "t", "attempt": 0, "report_pending": True,
                          "seq": seq})

    def test_task_list_pages(self):
        self.assertEqual(self.ok("read", READER_ARN, {"op": "task_list"}), {"tasks": [], "next": None})
        self.lease()
        ids = sorted([TASK, OTHER_TASK, "0" * 15 + "1"])
        for task_id in ids:
            self.new(task_id)
        self.assertEqual(self.ok("read", CONTROLLER_ARN, {"op": "task_list"}), {"tasks": ids, "next": None})
        first = self.ok("read", READER_ARN, {"op": "task_list", "limit": 2})
        self.assertEqual(first, {"tasks": ids[:2], "next": ids[1]})
        self.assertEqual(self.ok("read", READER_ARN, {"op": "task_list", "limit": 2, "after": first["next"]}),
                         {"tasks": ids[2:], "next": None})
        for after in ("x" * 128, "\U0010ffff\U0010ffff", "\U0010ffff" * 32):
            with self.subTest(after=ascii(after)):
                self.assertEqual(self.ok("read", READER_ARN, {"op": "task_list", "after": after, "limit": 1000}),
                                 {"tasks": [], "next": None})

    def test_task_list_refuses_arguments_outside_the_contract(self):
        for bad in ({"limit": 0}, {"limit": 1001}, {"limit": -1}, {"limit": "5"}, {"limit": True}, {"limit": 1.0},
                    {"after": ""}, {"after": "x" * 129}, {"after": "\u3042" * 43}, {"after": 7}):
            with self.subTest(bad):
                self.assertEqual(self.call("read", READER_ARN, {"op": "task_list", **bad})[0], 422)
        for role, caller in (("control", CONTROLLER_ARN), ("work", worker_arn()), ("read", worker_arn())):
            with self.subTest(role=role, caller=caller):
                self.assertEqual(self.call(role, caller, {"op": "task_list"})[0], 403)

    # ---------------------------------------------------------------------------------------------------
    # Skills records

    def skills(self, controller=OWNER, **fields):
        return {"op": "skills_record", "controller": controller, "record": skills_record(TASK, **fields)}

    def attempted(self, attempts=2):
        """TASK as an imported task that has made these attempts."""
        attempts = [{"number": n, "nonce": f"{n:016x}", "pane": f"w2:p{n}"} for n in range(1, attempts + 1)]
        root = self.base / "attempted"
        (root / TASK).mkdir(parents=True)
        (root / TASK / "task.json").write_bytes(model.render_task(self.task_json("needs-user", attempts=attempts)))
        self.assertEqual(Importer(self.store).run(root)["errors"], [])

    def test_control_stores_a_skills_record_and_read_lists_the_month(self):
        self.attempted()
        first = self.ok("control", CONTROLLER_ARN, self.skills())
        self.assertEqual((first["existing"], first["applied"]), (False, True))
        self.assertEqual((self.logs[-1]["op"], self.logs[-1]["task_id"]), ("skills_record", TASK))
        again = self.ok("control", CONTROLLER_ARN, self.skills())
        self.assertEqual((again["existing"], again["applied"]), (True, False))
        self.ok("control", CONTROLLER_ARN, self.skills(attempt=2))
        for caller in (READER_ARN, CONTROLLER_ARN):
            self.assertEqual(self.ok("read", caller, {"op": "skills_records", "month": "2026-12"}),
                             {"records": [skills_record(TASK, 1), skills_record(TASK, 2)], "next": None})
        page = self.ok("read", READER_ARN, {"op": "skills_records", "month": "2026-12", "limit": 1})
        self.assertEqual(page["records"], [skills_record(TASK, 1)])
        self.assertEqual(self.ok("read", READER_ARN, {"op": "skills_records", "month": "2026-12", "limit": 1,
                                                      "after": page["next"]}),
                         {"records": [skills_record(TASK, 2)], "next": None})

    def test_a_worker_may_not_write_a_skills_record(self):
        self.started()
        for role, caller in (("control", worker_arn()), ("work", worker_arn()), ("work", CONTROLLER_ARN),
                             ("control", READER_ARN), ("read", CONTROLLER_ARN)):
            with self.subTest(role=role, caller=caller):
                status, payload, _ = self.call(role, caller, self.skills())
                self.assertEqual((status, payload["error"]), (403, "forbidden"))
        as_controller = self.skills(controller=f"w.{TASK}.1#w1:p1")   # an id that the worker's own session owns
        self.assertEqual(self.call("work", worker_arn(), as_controller)[0], 403)
        self.assertEqual(self.call("read", worker_arn(), {"op": "skills_records", "month": "2026-12"})[0], 403)
        self.assertEqual(self.ok("read", READER_ARN, {"op": "skills_records", "month": "2026-12"})["records"], [])

    def test_a_session_writes_a_skills_record_only_for_its_own_controllers(self):
        self.attempted()
        self.assertEqual(self.call("control", MAC_ARN, self.skills())[0], 403)
        self.assertEqual(self.call("control", MAC_ARN, self.skills(controller=MAC_OWNER))[0], 422)   # not the owner
        self.assertEqual(self.ok("read", READER_ARN, {"op": "skills_records", "month": "2026-12"})["records"], [])

    def test_a_skills_request_outside_the_contract_is_422(self):
        self.attempted()
        secret = [{"status": "missing", "situation": "token " + SECRET}]
        for body in ({"op": "skills_record", "controller": OWNER}, {**self.skills(), "record": "text"},
                     {"op": "skills_record", "record": skills_record(TASK)}, self.skills(path="/srv/someone"),
                     self.skills(entries=secret), self.skills(entries=[{"status": ["used"]}]),
                     self.skills(waivers=[{"at": {}, "command": 1, "reason": None}])):
            with self.subTest(body=sorted(body)):
                self.assertEqual(self.call("control", CONTROLLER_ARN, body)[0], 422)
        for bad in ({}, {"month": "2026-1"}, {"month": 202612}, {"month": "2026-12", "limit": 0},
                    {"month": "2026-12", "limit": 101}, {"month": "2026-12", "limit": "5"},
                    {"month": "2026-12", "after": "x"}):
            with self.subTest(bad):
                self.assertEqual(self.call("read", READER_ARN, {"op": "skills_records", **bad})[0], 422)
        self.assertNotIn(SECRET, json.dumps(self.logs))
        self.assertEqual(self.ok("read", READER_ARN, {"op": "skills_records", "month": "2026-12"})["records"], [])

    def test_the_largest_page_fits_in_a_lambda_response(self):
        """Lambda refuses a response over 6 MB, counted after it encodes the body as a JSON string once more."""
        self.attempted(model.SKILLS_PAGE_MAX)
        records = []
        for attempt in range(1, model.SKILLS_PAGE_MAX + 1):
            record = skills_record(TASK, attempt, entries=[{"status": "missing", "situation": ""}])
            room = model.SKILLS_RECORD_LIMIT - len(model.canonical(record).encode())
            record["entries"][0]["situation"] = '"' * (room // 2)   # a quote grows most: two bytes stored, four sent
            records.append(record)
            self.ok("control", CONTROLLER_ARN, self.skills(attempt=attempt, entries=record["entries"]))
        with contextlib.redirect_stdout(io.StringIO()):
            answer = lambda_handler.lambda_handler(
                event({"op": "skills_records", "month": "2026-12", "limit": model.SKILLS_PAGE_MAX}, READER_ARN), None,
                environ={"ROLE": "read", **DEPLOYED}, store=self.store)
        self.assertEqual(json.loads(answer["body"])["result"], {"records": records, "next": None})
        self.assertLess(len(json.dumps(answer).encode()), 6 * 1024 * 1024)

    # ---------------------------------------------------------------------------------------------------
    # work

    def test_a_worker_posts_its_own_facts_and_the_controller_reads_and_acks_them(self):
        nonce = self.started()
        posted = self.ok("work", worker_arn(), {"op": "post", "kind": "MSG", "key": "1-100-aa", "nonce": nonce,
                                                "body": '{"text":"hello"}'})
        self.assertEqual((posted["key"], posted["existing"]), ([model.worker_pk(TASK, 1), "MSG#1-100-aa"], False))
        replay = self.ok("work", worker_arn(), {"op": "post", "kind": "MSG", "key": "1-100-aa", "nonce": nonce,
                                                "body": '{"text":"hello"}'})
        self.assertTrue(replay["existing"])
        status, payload, _ = self.call("work", worker_arn(), {"op": "post", "kind": "MSG", "key": "1-100-aa",
                                                               "nonce": nonce, "body": "other"})
        self.assertEqual((status, payload["error"]), (409, "conflict"))
        inbox = self.ok("read", CONTROLLER_ARN, {"op": "inbox", "task_id": TASK, "attempt": 1})
        self.assertEqual([item["body"] for item in inbox], ['{"text":"hello"}'])
        self.ok("control", CONTROLLER_ARN, {"op": "inbox_ack", "controller": OWNER, "lease_epoch": self.epoch,
                                            "task_id": TASK, "attempt": 1, "message": "1-100-aa"})
        self.assertEqual(self.ok("read", CONTROLLER_ARN, {"op": "inbox", "task_id": TASK, "attempt": 1}), [])
        changes = self.ok("read", READER_ARN, {"op": "changes"})
        self.assertIn(("MSG", TASK), {(item["kind"], item["task"]) for item in changes["changes"]})

    def test_a_worker_state_envelope_and_hook_event(self):
        nonce = self.started()
        self.ok("work", worker_arn(), {"op": "put_state", "kind": "CHK", "nonce": nonce, "body": "[]", "seq": 1})
        stale = self.ok("work", worker_arn(), {"op": "put_state", "kind": "CHK", "nonce": nonce, "body": "old",
                                               "seq": 1})
        self.assertEqual(stale["applied"], False)
        self.ok("work", worker_arn(), {"op": "publish_envelope", "nonce": nonce, "body": '{"status":"done"}'})
        self.ok("work", worker_arn(), {"op": "hook_event", "key": "e1", "line": "{}"})
        facts = self.ok("read", READER_ARN, {"op": "facts", "task_id": TASK, "attempt": 1})
        self.assertEqual(sorted(item["sk"] for item in facts), ["CHK", "ENV", "HE#e1"])
        self.assertEqual(self.store.get(model.worker_pk(TASK, 1), "CHK")["body"], "[]")

    def test_a_worker_with_a_wrong_nonce_is_422_and_writes_nothing(self):
        self.started()
        status, payload, _ = self.call("work", worker_arn(), {"op": "post", "kind": "MSG", "key": "k",
                                                               "nonce": "0" * 16, "body": "x"})
        self.assertEqual((status, payload["detail"]), (422, "the attempt is not live or its nonce does not match"))
        self.assertEqual(self.store.query(model.worker_pk(TASK, 1)), [])

    # ---------------------------------------------------------------------------------------------------
    # Denied writes: readers and workers never write controller items

    def test_a_reader_cannot_write_through_any_function(self):
        self.lease()
        for role in ("control", "read"):
            with self.subTest(role=role):
                status, payload, _ = self.call(role, READER_ARN, self.command(
                    "new", topic="t", cwd="/tmp", scope="s", acceptance=["a"]))
                self.assertEqual((status, payload["error"]), (403, "forbidden"))
        status, _payload, _ = self.call("read", READER_ARN, {"op": "journal", "day": "2026-12-10", "text": "x"})
        self.assertEqual(status, 403)
        self.assertIsNone(self.head())
        self.assertEqual(self.store.query(model.journal_pk("2026-12-10")), [])

    def test_a_worker_cannot_write_controller_items(self):
        self.started()
        seq = self.head()["seq"]
        attempts = [
            ("work", self.command("update", expected=seq, state="needs-user", note="worker")),
            ("control", self.command("update", expected=seq, state="needs-user", note="worker")),
            ("work", {"op": "lease", "controller": OWNER}),
            ("work", {"op": "inbox_ack", "controller": OWNER, "lease_epoch": 1, "task_id": TASK, "attempt": 1,
                      "message": "m"}),
            ("work", {"op": "journal", "day": "2026-12-10", "text": "x"}),
            ("read", {"op": "task", "task_id": TASK}),
        ]
        for role, body in attempts:
            with self.subTest(role=role, op=body["op"]):
                status, payload, _ = self.call(role, worker_arn(), body)
                self.assertEqual((status, payload["error"]), (403, "forbidden"))
        self.assertEqual(self.head()["seq"], seq)
        self.assertEqual(self.store.get(*model.lease_key(OWNER))["epoch"], 1)
        self.assertEqual(self.store.query(model.journal_pk("2026-12-10")), [])

    def test_a_worker_cannot_write_another_attempts_facts(self):
        nonce = self.started()
        for body in ({"task_id": OTHER_TASK}, {"attempt": 2}):
            with self.subTest(body=body):
                status, payload, _ = self.call("work", worker_arn(), {
                    "op": "post", "kind": "MSG", "key": "k", "nonce": nonce, "body": "x", **body})
                self.assertEqual((status, payload["error"]), (403, "forbidden"))
        self.assertEqual(self.store.query(model.worker_pk(OTHER_TASK, 1)), [])
        self.assertEqual(self.store.query(model.worker_pk(TASK, 2)), [])
        status, _payload, _ = self.call("work", worker_arn().replace("w." + TASK + ".1", "lab-dev"),
                                        {"op": "post", "kind": "MSG", "key": "k", "nonce": nonce, "body": "x"})
        self.assertEqual(status, 403)
        self.assertEqual(self.store.query(model.worker_pk(TASK, 1)), [])

    def test_a_controller_cannot_post_worker_facts_and_strangers_are_refused(self):
        nonce = self.started()
        status, _payload, _ = self.call("work", CONTROLLER_ARN, {"op": "post", "kind": "MSG", "key": "k",
                                                                  "nonce": nonce, "body": "x"})
        self.assertEqual(status, 403)
        for caller in ("", f"arn:aws:iam::{ACCOUNT}:user/sampleadmin",
                       f"arn:aws:sts::{ACCOUNT}:assumed-role/other-role/lab-dev"):
            for role in ("control", "work", "read"):
                with self.subTest(caller=caller, role=role):
                    self.assertEqual(self.call(role, caller, {"op": "task", "task_id": TASK})[0], 403)
        self.assertEqual(self.store.query(model.worker_pk(TASK, 1)), [])

    def test_only_a_controller_on_the_control_function_may_import(self):
        item = {"pk": "T#" + TASK, "sk": "MSG#x", "body": "imported"}
        for role, caller in (("control", READER_ARN), ("control", worker_arn()), ("read", CONTROLLER_ARN),
                             ("work", worker_arn()), ("read", READER_ARN)):
            with self.subTest(role=role, caller=caller):
                status, _payload, _ = self.call(role, caller, {"type": "import", "items": [item]})
                self.assertEqual(status, 403)
        self.assertIsNone(self.store.get("T#" + TASK, "MSG#x"))
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]})
        self.assertEqual((status, payload), (200, {"results": [{"status": "added"}]}))
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]})
        self.assertEqual(payload["results"][0]["status"], "existing")
        self.assertEqual(self.logs[-1]["op"], "import")

    # ---------------------------------------------------------------------------------------------------
    # Protocol errors and the runtime

    def test_protocol_errors(self):
        self.assertEqual(self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER},
                                   method="GET")[:2], (405, {"error": "method"}))
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER, "v": 2})
        self.assertEqual((status, payload), (426, {"error": "upgrade", "supported": [1]}))
        self.assertEqual(self.call("control", CONTROLLER_ARN, "not json")[0], 422)
        self.assertEqual(self.call("control", CONTROLLER_ARN, {"op": "drop-table"})[0], 422)
        self.assertEqual(self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": 7})[0], 422)
        self.assertEqual(self.call("control", CONTROLLER_ARN, {"op": "lease"})[0], 422)
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        self.assertEqual(self.ok("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER, "v": 1},
                                 b64=True)["epoch"], 1)

    def test_an_unconfigured_function_is_503_unconfigured(self):
        for environ in ({}, {"ROLE": "admin"}):
            with self.subTest(environ=environ):
                status, payload, _ = self.call("x", CONTROLLER_ARN, {"op": "lease", "controller": OWNER},
                                               environ=environ)
                self.assertEqual((status, payload), (503, {"error": "unavailable", "kind": "unconfigured"}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):   # no TABLE, region or credentials: no store at all
            answer = lambda_handler.lambda_handler(event({"op": "lease", "controller": OWNER}, CONTROLLER_ARN),
                                                   None, environ={"ROLE": "control"})
        self.assertEqual((answer["statusCode"], json.loads(answer["body"])["kind"]), (503, "unconfigured"))
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))

    def test_throttling_is_503_with_retry_after(self):
        throttled = FaultyItemStore(self.store, [model.Unavailable("throttled", "x")] * 4)
        status, payload, headers = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER},
                                             store=throttled)
        self.assertEqual((status, payload, headers.get("retry-after")),
                         (503, {"error": "unavailable", "kind": "throttled"}, "2"))
        self.assertEqual(throttled.transacts, 4)
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))

    def test_an_unexpected_error_is_500_and_its_message_is_not_logged(self):
        status, payload, _ = self.call("read", READER_ARN, {"op": "task", "task_id": TASK}, store=Exploding())
        self.assertEqual((status, payload), (500, {"error": "internal"}))
        self.assertEqual((self.logs[-1]["outcome"], self.logs[-1]["status"], self.logs[-1]["exception"]),
                         ("internal_error", 500, "RuntimeError"))
        self.assertNotIn("leaky-detail-55aa", json.dumps(self.logs))

    def test_each_request_logs_role_outcome_and_caller_but_never_body_or_headers(self):
        self.lease()
        self.new(topic=SENTINEL)
        self.call("read", READER_ARN, {"op": "task", "task_id": TASK, "note": SENTINEL})
        self.call("control", READER_ARN, {"op": "journal", "day": "2026-12-10", "text": SENTINEL})
        line = self.logs[1]
        self.assertEqual({key: line[key] for key in ("role", "op", "outcome", "status", "caller", "task_id", "seq")},
                         {"role": "control", "op": "submit", "outcome": "ok", "status": 200,
                          "caller": CONTROLLER_ARN, "task_id": TASK, "seq": 1})
        self.assertEqual((self.logs[3]["outcome"], self.logs[3]["status"], self.logs[3]["caller"]),
                         ("forbidden", 403, READER_ARN))
        logged = json.dumps(self.logs)
        self.assertNotIn(SENTINEL, logged)
        self.assertNotIn("header-sentinel-91c2", logged)

    # ---------------------------------------------------------------------------------------------------
    # Hardening after review 3dcca185406a4f9b (N1-N8); each case failed on the handler of 9d12354c

    def test_without_a_deployed_legacy_session_an_unqualified_id_belongs_to_no_session(self):
        bare = {"ROLE": "control"}
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER}, environ=bare)
        self.assertEqual((status, payload.get("error")), (403, "forbidden"))
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        item = {"pk": "T#" + OTHER_TASK, "sk": "MSG#y", "body": "imported"}
        status, _payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]}, environ=bare)
        self.assertEqual(status, 403)
        self.assertEqual(self.ok("control", MAC_ARN, {"op": "lease", "controller": MAC_OWNER})["epoch"], 1)

    def test_n1_a_controller_session_acts_only_as_its_own_controllers(self):
        self.assertEqual(self.lease(), 1)   # lab-dev owns today's unqualified ids
        status, payload, _ = self.call("control", MAC_ARN, {"op": "lease", "controller": OWNER})
        self.assertEqual((status, payload.get("error")), (403, "forbidden"))
        self.assertEqual(self.store.get(*model.lease_key(OWNER))["epoch"], 1)
        status, _payload, _ = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": MAC_OWNER})
        self.assertEqual(status, 403)   # review I1: lab-dev claiming a Mac controller
        self.assertIsNone(self.store.get(*model.lease_key(MAC_OWNER)))
        self.assertEqual(self.ok("control", MAC_ARN, {"op": "lease", "controller": MAC_OWNER})["epoch"], 1)
        status, _payload, _ = self.call("control", MAC_ARN, self.command(
            "new", topic="t", cwd="/tmp", scope="s", acceptance=["a"]))   # actor OWNER belongs to lab-dev
        self.assertEqual(status, 403)
        self.assertIsNone(self.head())
        status, _payload, _ = self.call("control", MAC_ARN, {
            "op": "inbox_ack", "controller": OWNER, "lease_epoch": 1, "task_id": TASK, "attempt": 1, "message": "m"})
        self.assertEqual(status, 403)
        created = self.ok("control", CONTROLLER_ARN, self.command(
            "new", topic="t", cwd="/tmp", scope="s", acceptance=["a"]))
        self.assertEqual(created["seq"], 1)
        item = {"pk": "T#" + OTHER_TASK, "sk": "MSG#x", "body": "imported"}   # the importer's own session
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]})
        self.assertEqual((status, payload), (200, {"results": [{"status": "added"}]}))

    def test_b1_only_the_importer_session_may_import(self):
        forged = "9a9a9a9a9a9a9a9a"
        items = [{"pk": "T#" + forged, "sk": "HEAD", "owner": "hc:default#t4x", "seq": 1, "state": "running"},
                 {"pk": "O#hc:default#t4x", "sk": "L#" + forged, "task": forged, "state": "running"},
                 {"pk": "C#hc:never-leased#t9", "sk": "LEASE", "epoch": 7, "holder": ""}]
        status, payload, _ = self.call("control", MAC_ARN, {"type": "import", "items": items})
        self.assertEqual((status, payload.get("error")), (403, "forbidden"))
        self.assertIsNone(self.store.get("T#" + forged, "HEAD"))
        self.assertEqual(self.ok("read", READER_ARN, {"op": "live", "owner": "hc:default#t4x"}), [])
        self.assertIsNone(self.store.get(*model.lease_key("hc:never-leased#t9")))
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": items})
        self.assertEqual((status, payload), (200, {"results": [{"status": "added"}] * 3}))
        allowed = {"ROLE": "control", "IMPORT_SESSIONS": "mac.mini, other"}   # the environment sets the sessions
        item = {"pk": "T#" + OTHER_TASK, "sk": "MSG#y", "body": "imported"}
        status, _payload, _ = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]}, environ=allowed)
        self.assertEqual(status, 403)
        status, payload, _ = self.call("control", MAC_ARN, {"type": "import", "items": [item]}, environ=allowed)
        self.assertEqual((status, payload), (200, {"results": [{"status": "added"}]}))

    def test_a_hook_event_key_resent_with_another_line_is_409(self):
        self.started()
        self.ok("work", worker_arn(), {"op": "hook_event", "key": "e1", "line": "first"})
        self.assertTrue(self.ok("work", worker_arn(), {"op": "hook_event", "key": "e1", "line": "first"})["existing"])
        status, payload, _ = self.call("work", worker_arn(), {"op": "hook_event", "key": "e1", "line": "second"})
        self.assertEqual((status, payload.get("error")), (409, "conflict"))
        self.assertEqual(self.store.get(model.worker_pk(TASK, 1), "HE#e1")["body"], "first")


    def test_n2_a_hook_event_is_size_capped_and_needs_the_live_attempt(self):
        self.started()
        status, _payload, _ = self.call("work", worker_arn(), {"op": "hook_event", "key": "big",
                                                               "line": "x" * (100 * 1024)})
        self.assertEqual(status, 422)
        self.assertIsNone(self.store.get(model.worker_pk(TASK, 1), "HE#big"))
        for arn in (worker_arn(OTHER_TASK, 7), worker_arn(TASK, 2)):   # no such task; no such attempt
            with self.subTest(arn=arn):
                status, payload, _ = self.call("work", arn, {"op": "hook_event", "key": "e1", "line": "{}"})
                self.assertEqual((status, payload.get("error")), (422, "rejected"))
        self.assertEqual(self.store.query(model.worker_pk(OTHER_TASK, 7)), [])
        self.assertEqual(self.store.query(model.worker_pk(TASK, 2)), [])
        self.assertFalse(self.ok("work", worker_arn(), {"op": "hook_event", "key": "e1", "line": "{}"})["existing"])

    def test_n3_secret_shaped_lease_holder_blob_location_and_other_fields_are_refused(self):
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER,
                                                                    "holder": "pid 1 " + SECRET})
        self.assertEqual((status, payload), (422, {"error": "secret", "field": "holder"}))
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        nonce = self.started()
        sha = "c" * 64
        for role, caller in (("control", CONTROLLER_ARN), ("work", worker_arn())):
            with self.subTest(role=role):
                status, payload, _ = self.call(role, caller, {"op": "blob_commit", "sha256": sha, "size": 3,
                                                              "location": "s3://elsewhere/" + SECRET})
                self.assertEqual((status, payload), (422, {"error": "secret", "field": "location"}))
        self.assertIsNone(self.store.get(*model.blob_key(sha)))
        status, payload, _ = self.call("work", worker_arn(), {"op": "post", "kind": "MSG", "key": "k",
                                                              "nonce": nonce, "body": "x", "note": SECRET})
        self.assertEqual((status, payload), (422, {"error": "secret", "field": "note"}))
        status, _payload, _ = self.call("control", CONTROLLER_ARN, {"op": "journal", "day": "2026-12-10",
                                                                     "text": "x" * (20 * 1024)})
        self.assertEqual(status, 422)
        self.assertEqual(self.store.query(model.journal_pk("2026-12-10")), [])
        self.assertNotIn(SECRET, json.dumps(self.logs))

    def test_n4_malformed_requests_are_422_never_500(self):
        deep = "[" * 100000 + "]" * 100000
        cases = {
            "op is a list": json.dumps({"op": ["lease"], "controller": OWNER}),
            "op is an object": json.dumps({"op": {"x": 1}}),
            "invalid base64": ("b64", "!!!not base64!!!"),
            "invalid UTF-8": ("b64", base64.b64encode(b'{"op":"lease","controller":"\xff\xfe"}').decode()),
            "deep nesting": '{"op":"lease","controller":' + deep + "}",
            "NaN": '{"op":"lease","controller":"x","expected_epoch":NaN}',
            "lone surrogate": '{"op":"journal","day":"2026-12-10","text":"\\ud800"}',
            "cursor ms is a string": json.dumps({"op": "changes", "cursor": {"ms": "x"}}),
            "cursor seen is not keys": json.dumps({"op": "changes",
                                                   "cursor": {"ms": int(time.time() * 1000), "seen": [1]}}),
            "cursor seen has non-ASCII digits": json.dumps({"op": "changes", "cursor": {
                "ms": int(time.time() * 1000), "seen": ["\u00b2" * 13 + "#x"]}}),
        }
        for name, body in cases.items():
            with self.subTest(name):
                role = "read" if "cursor" in name else "control"
                caller = READER_ARN if role == "read" else CONTROLLER_ARN
                if isinstance(body, tuple):
                    sent = event("{}", caller)
                    sent.update(body=body[1], isBase64Encoded=True)
                    answer = self.raw(role, sent)
                else:
                    answer = self.raw(role, event(body, caller))
                self.assertEqual((answer[0], answer[1].get("error")), (422, "rejected"))
                self.assertNotIn("exception", self.logs[-1])
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        self.assertEqual(self.store.query(model.journal_pk("2026-12-10")), [])

    def test_n6_changes_reads_a_bounded_number_of_feed_partitions_per_call(self):
        now_ms = int(time.time() * 1000)
        for name, at in (("old", now_ms - 46 * 3600 * 1000), ("new", now_ms - 10 * 60 * 1000)):
            key = model.feed_key(at, name)
            self.store.put_if_absent({"pk": key[0], "sk": key[1], "kind": name, "task": TASK})
        counting = Counting(self.store)
        cursor, found, calls = {"ms": now_ms - 47 * 3600 * 1000, "seen": []}, [], 0
        while True:
            counting.queries = 0
            result = self.ok("read", READER_ARN, {"op": "changes", "cursor": cursor}, store=counting)
            calls += 1
            self.assertLessEqual(counting.queries, 6)
            found += [item["kind"] for item in result["changes"]]
            cursor = result["cursor"]
            if not cursor.get("more"):
                break
            self.assertLess(calls, 20)
        self.assertEqual(found, ["old", "new"])

    def test_n6_an_oversized_request_is_refused_before_any_write(self):
        status, payload, _ = self.call("control", CONTROLLER_ARN, {"op": "journal", "day": "2026-12-10",
                                                                    "text": "x" * (300 * 1024)})
        self.assertEqual((status, payload.get("error")), (422, "rejected"))
        self.assertEqual(self.store.query(model.journal_pk("2026-12-10")), [])

    def test_n6_a_journal_resend_with_its_key_adds_one_line(self):
        body = {"op": "journal", "day": "2026-12-10", "text": "note one", "key": "1796800000000#a1b2c3d4"}
        first = self.ok("control", CONTROLLER_ARN, body)
        again = self.ok("control", CONTROLLER_ARN, body)
        self.assertEqual((first["existing"], again["existing"]), (False, True))
        lines = self.ok("read", READER_ARN, {"op": "journal_lines", "day": "2026-12-10"})
        self.assertEqual([line["text"] for line in lines], ["note one\n"])
        status, payload, _ = self.call("control", CONTROLLER_ARN, {**body, "text": "other"})
        self.assertEqual((status, payload.get("error")), (409, "conflict"))
        self.assertEqual(len(self.store.query(model.journal_pk("2026-12-10"))), 1)

    def test_n7_a_caller_of_another_account_is_refused(self):
        for role, arn in (("control", f"arn:aws:sts::{OTHER_ACCOUNT}:assumed-role/cos-ledger-controller/lab-dev"),
                          ("read", f"arn:aws:sts::{OTHER_ACCOUNT}:assumed-role/cos-ledger-reader/lab-dev")):
            with self.subTest(role=role):
                body = {"op": "lease", "controller": OWNER} if role == "control" else {"op": "head", "task_id": TASK}
                status, payload, _ = self.call(role, arn, body)
                self.assertEqual((status, payload.get("error")), (403, "forbidden"))
        self.assertIsNone(self.store.get(*model.lease_key(OWNER)))
        status, _payload, _ = self.call("control", CONTROLLER_ARN, {"op": "lease", "controller": OWNER, "v": True})
        self.assertEqual(status, 426)
        throttled = FaultyItemStore(self.store, [model.Unavailable("throttled", "x")])
        item = {"pk": "T#" + TASK, "sk": "MSG#x", "body": "imported"}
        status, payload, headers = self.call("control", CONTROLLER_ARN, {"type": "import", "items": [item]},
                                             store=throttled)
        self.assertEqual((status, payload["kind"], headers.get("retry-after")), (503, "throttled", "2"))


class RuntimeWiring(unittest.TestCase):
    """With no store passed in, the function talks to DynamoDB in AWS_REGION on TABLE, signed with the
    execution role's credentials from the runtime environment. The HTTPS call is captured, not sent."""

    def test_the_runtime_environment_selects_the_regional_table_and_signs_with_the_session_token(self):
        import urllib.request
        from unittest import mock
        sent = []

        def capture(request, timeout=None):
            sent.append(request)
            return Response(200, b"{}")

        environ = {"ROLE": "read", "TABLE": "cos-ledger", "AWS_REGION": "ap-northeast-1",
                   "AWS_ACCESS_KEY_ID": "ASIA-TEST-KEY", "AWS_SECRET_ACCESS_KEY": "test-secret",
                   "AWS_SESSION_TOKEN": "test-session-token"}
        out = io.StringIO()
        with mock.patch.object(urllib.request, "urlopen", capture), contextlib.redirect_stdout(out):
            answer = lambda_handler.lambda_handler(event({"op": "head", "task_id": TASK}, READER_ARN), None,
                                                   environ=environ)
        self.assertEqual((answer["statusCode"], json.loads(answer["body"])), (200, {"result": None}))
        self.assertEqual(len(sent), 1)
        request = sent[0]
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(request.full_url, "https:" "//dynamodb.ap-northeast-1.amazonaws.com/")
        self.assertEqual(headers["x-amz-target"], "DynamoDB_20120810.GetItem")
        self.assertEqual(headers["x-amz-security-token"], "test-session-token")
        self.assertIn("Credential=ASIA-TEST-KEY/", headers["authorization"])
        self.assertIn("/ap-northeast-1/dynamodb/aws4_request", headers["authorization"])
        body = json.loads(request.data)
        self.assertEqual((body["TableName"], body["ConsistentRead"]), ("cos-ledger", True))
        self.assertNotIn("test-secret", out.getvalue() + answer["body"])


RUNTIME_ENVIRON = {**DEPLOYED, "TABLE": "cos-ledger", "AWS_REGION": "ap-northeast-1", "AWS_ACCESS_KEY_ID": "ASIA-TEST-KEY",
                   "AWS_SECRET_ACCESS_KEY": "test-secret", "AWS_SESSION_TOKEN": "test-session-token"}
LAMBDA_TIMEOUT = 10.0   # home-monitor cos-ledger.tf: timeout = 10 on all three functions


class LambdaContext:
    """The parts of the Lambda context the handler reads; remaining time drops as calls consume it."""
    invoked_function_arn = f"arn:aws:lambda:ap-northeast-1:{ACCOUNT}:function:cos-ledger-control"

    def __init__(self, seconds=LAMBDA_TIMEOUT):
        self.left = seconds

    def get_remaining_time_in_millis(self):
        return int(self.left * 1000)


class Deadlines(unittest.TestCase):
    """N5: a stuck DynamoDB call must end as 503 with its log line while the invocation still has time."""

    def run_handler(self, urlopen, body, role, caller, context=None):
        import urllib.request
        from unittest import mock
        out = io.StringIO()
        with mock.patch.object(urllib.request, "urlopen", urlopen), contextlib.redirect_stdout(out):
            answer = lambda_handler.lambda_handler(event(body, caller), context,
                                                   environ={"ROLE": role, **RUNTIME_ENVIRON})
        return answer, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_each_dynamodb_call_is_bounded_well_below_the_lambda_timeout(self):
        timeouts = []

        def capture(request, timeout=None):
            timeouts.append(timeout)
            return Response(200, b"{}")

        answer, _logs = self.run_handler(capture, {"op": "head", "task_id": TASK}, "read", READER_ARN)
        self.assertEqual(answer["statusCode"], 200)
        self.assertEqual(len(timeouts), 1)
        self.assertLessEqual(timeouts[0], LAMBDA_TIMEOUT / 3)

    def test_a_stuck_dynamodb_answers_503_and_logs_before_the_invocation_ends(self):
        import socket
        context = LambdaContext()
        calls = []

        def stuck(request, timeout=None):
            calls.append(timeout)
            context.left -= timeout   # the call hangs for its whole timeout
            raise socket.timeout("timed out")

        answer, logs = self.run_handler(stuck, {"op": "lease", "controller": OWNER}, "control", CONTROLLER_ARN,
                                        context)
        self.assertEqual((answer["statusCode"], json.loads(answer["body"])["kind"]), (503, "network"))
        self.assertEqual(answer["headers"].get("retry-after"), "1")
        self.assertEqual([(line["outcome"], line["status"]) for line in logs], [("unavailable:network", 503)])
        self.assertGreater(len(calls), 0)
        self.assertGreaterEqual(context.left, 1.0, f"time left after the calls {calls}")


VENDORED = ("lambda_handler.py", "ledger_model.py", "ledger_core.py", "item_store.py", "sigv4.py", "ledger_import.py")
VENDORED_PROBE = r"""
import io, json, sys, urllib.request, contextlib
sys.path.insert(0, sys.argv[1])        # the vendored directory only (-I drops the script and user paths)
sys.modules["sqlite3"] = None          # a runtime without the sqlite3 module
import lambda_handler

class Answer:
    status = 200
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *args): return False

sent = []
def urlopen(request, timeout=None):
    sent.append(json.loads(request.data)["TableName"])
    return Answer(b"{}")

urllib.request.urlopen = urlopen
account = "123456789012"
caller = f"arn:aws:sts::{account}:assumed-role/cos-ledger-reader/lab-dev"
event = {"version": "2.0", "body": json.dumps({"op": "head", "task_id": "a1b2c3d4e5f60718"}),
         "isBase64Encoded": False, "requestContext": {"accountId": account, "http": {"method": "POST"},
                                                      "authorizer": {"iam": {"userArn": caller}}}}
environ = {"ROLE": "read", "TABLE": "cos-ledger", "AWS_REGION": "ap-northeast-1",
           "AWS_ACCESS_KEY_ID": "k", "AWS_SECRET_ACCESS_KEY": "s"}
with contextlib.redirect_stdout(io.StringIO()):
    answer = lambda_handler.lambda_handler(event, None, environ=environ)
print(json.dumps({"status": answer["statusCode"], "body": json.loads(answer["body"]), "tables": sent,
                  "sqlite3_loaded": sys.modules.get("sqlite3") is not None}))
"""


class VendoredRuntime(unittest.TestCase):
    """N8: the six vendored files alone, in a Python without sqlite3, serve a DynamoDB-only route."""

    def test_the_vendored_files_serve_a_read_without_sqlite3(self):
        source = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            for name in VENDORED:
                shutil.copy2(source / name, directory)
            self.assertEqual(sorted(os.listdir(directory)), sorted(VENDORED))
            done = subprocess.run([sys.executable, "-I", "-B", "-c", VENDORED_PROBE, directory], cwd=directory,
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(json.loads(done.stdout), {"status": 200, "body": {"result": None}, "tables": ["cos-ledger"],
                                                   "sqlite3_loaded": False})


class SqliteHandler(HandlerCases, unittest.TestCase):
    def make_store(self):
        store = SqliteItemStore(self.base / "table.sqlite3")
        self.addCleanup(store.close)
        return store


def dynamo_unavailable():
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


DYNAMO_SKIP = dynamo_unavailable()


def dynamo_store(prefix):
    store = DynamoItemStore(prefix + uuid.uuid4().hex[:12], endpoint=ENDPOINT)
    store.create_table()
    return store


@unittest.skipIf(DYNAMO_SKIP, DYNAMO_SKIP or "")
class DynamoHandler(HandlerCases, unittest.TestCase):
    def make_store(self):
        store = dynamo_store("handler-")
        self.addCleanup(store.delete_table)
        return store


# -------------------------------------------------------------------------------------------------------
# PR 1439's importer client straight into the handler

class HandlerUrl(FunctionUrl):
    """The function URL in process, as test_ledger_import_remote.FunctionUrl, but answered by
    lambda_handler.lambda_handler with ROLE=role instead of ledger_import.function_url_event."""

    def __init__(self, store, role="control"):
        super().__init__(store)
        self.role, self.logs = role, []

    def __call__(self, request, timeout=None):
        self.bodies.append(request.data)
        caller = self._verify(request)
        if caller is None:
            raise http_error(403, {"Message": "Forbidden"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answer = lambda_handler.lambda_handler(
                {"version": "2.0", "rawPath": "/", "body": request.data.decode("utf-8"), "isBase64Encoded": False,
                 "requestContext": {"accountId": ACCOUNT, "http": {"method": request.get_method()},
                                    "authorizer": {"iam": {"userArn": caller, "accountId": ACCOUNT}}}},
                None, environ={"ROLE": self.role, **DEPLOYED}, store=self.store)
        self.logs.extend(json.loads(line) for line in out.getvalue().splitlines())
        if answer["statusCode"] != 200:
            raise http_error(answer["statusCode"], json.loads(answer["body"]))
        return Response(200, answer["body"].encode("utf-8"))


class ImporterThroughHandlerCases:
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.base.chmod(0o700)
        self.ledger = self.base / "ledger"
        self.ledger.mkdir(mode=0o700)
        build_ledger(self.ledger)
        self.store = self.make_store()
        self.url = HandlerUrl(self.store)

    def sink(self, credentials=CONTROLLER, url=None):
        return RemoteSink(URL, Static(credentials), region=REGION, manifest=Manifest(None, URL),
                          opener=url or self.url, sleep=lambda _seconds: None)

    def held(self, reference_path):
        """Every item the store holds under the partitions a local import of the same ledger writes."""
        reference = SqliteItemStore(reference_path)
        self.addCleanup(reference.close)
        Importer(reference, None).run(self.ledger)
        import sqlite3
        with sqlite3.connect(reference_path) as connection:
            partitions = sorted({row[0] for row in connection.execute("SELECT pk FROM items")})

        def items(store):
            return sorted((item for pk in partitions for item in store.query(pk)),
                          key=lambda item: (item["pk"], item["sk"]))
        return items(self.store), items(reference)

    def test_the_importer_client_imports_twice_through_the_handler_and_the_second_run_adds_nothing(self):
        first = remote_import(self.ledger, self.sink())
        self.assertEqual((first["errors"], first["conflicts"], first["complete"]), ([], [], True))
        self.assertGreater(first["added"], 0)
        self.assertEqual(first["server_added"], first["added"])
        held, reference = self.held(self.base / "reference.sqlite3")
        self.assertEqual(held, reference)
        second = remote_import(self.ledger, self.sink())
        self.assertEqual((second["added"], second["server_added"], second["errors"]), (0, 0, []))
        self.assertEqual(second["existing"], first["added"] + first["existing"])
        self.assertEqual(self.held(self.base / "reference2.sqlite3")[0], held)
        self.assertEqual({(line["role"], line["op"], line["outcome"], line["caller"]) for line in self.url.logs},
                         {("control", "import", "ok", CALLERS[CONTROLLER.access_key][1])})
        self.receipts = (first, second)

    def test_reader_and_worker_clients_are_forbidden_and_write_nothing(self):
        for credentials in (READER, WORKER):
            with self.subTest(credentials.access_key), self.assertRaises(Forbidden):
                remote_import(self.ledger, self.sink(credentials))
        self.assertEqual(self.store.query(model.head_key(T1)[0]), [])
        self.assertEqual({line["status"] for line in self.url.logs}, {403})

    def test_the_importer_cannot_write_through_the_work_or_read_function(self):
        for role in ("work", "read"):
            with self.subTest(role=role), self.assertRaises(Forbidden):
                remote_import(self.ledger, self.sink(url=HandlerUrl(self.store, role)))
        self.assertEqual(self.store.query(model.head_key(T1)[0]), [])


class SqliteImporterThroughHandler(ImporterThroughHandlerCases, unittest.TestCase):
    def make_store(self):
        store = SqliteItemStore(self.base / "server.sqlite3")
        self.addCleanup(store.close)
        return store


@unittest.skipIf(DYNAMO_SKIP, DYNAMO_SKIP or "")
class DynamoImporterThroughHandler(ImporterThroughHandlerCases, unittest.TestCase):
    def make_store(self):
        store = dynamo_store("handler-import-")
        self.addCleanup(store.delete_table)
        return store


if __name__ == "__main__":
    unittest.main()

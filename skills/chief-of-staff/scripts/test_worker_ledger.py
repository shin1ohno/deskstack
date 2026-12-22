"""Ledger step M8 (ledger design sections 9.4, 11.1, 12): worker facts through the work function.

inbox.py and cosl queue worker facts in the attempt outbox and drain them to the work function, signed with the
attempt's own credential file, through the in-process handler (remote-inproc: lambda_handler over a SQLite
store). The read function then shows them. Negative controls: a fact naming another attempt or task is refused
by the function (403) and parked; expired or missing attempt credentials and an offline service leave the facts
queued until renewal or recovery; files mode (the default) touches nothing but the task directory."""

import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import aws_creds  # noqa: E402
import ledger_client as client  # noqa: E402
import ledger_model as model  # noqa: E402
import sigv4  # noqa: E402

COSL = SCRIPTS / "cosl"
INBOX = SCRIPTS / "inbox.py"
TASK = "a1b2c3d4e5f60718"
OTHER_TASK = "0f0e0d0c0b0a0908"
NONCE = "0123456789abcdef"
OWNER = "/run/herdr.sock#w1:p1"     # unqualified: owned by the legacy controller session lab-dev
REGION = "ap-northeast-1"
URLS = {name: "https://" + name[0] * 32 + f".lambda-url.{REGION}.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::123456789012:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
SECRET_KEY = "worker-secret-for-tests-9f3c"


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def load_cosl():
    loader = SourceFileLoader("cosl_under_test", str(COSL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


cosl = load_cosl()


def fake_session(expires):
    """aws_creds callables that never reach AWS: the base profile, then an AssumeRole answer."""
    calls = []

    def base(profile, **_kwargs):
        calls.append(("base", profile))
        return sigv4.Credentials("AKIDBASEFORTESTS", "base-secret", None)

    def assume(_base, role, name, region, **_kwargs):
        calls.append(("assume", role, name, region))
        return aws_creds.Session(sigv4.Credentials("AKIDWORKERTEST01", SECRET_KEY, "worker-token"), expires)
    return base, assume, calls


class WorkerLedgerCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.base.chmod(0o700)
        self.state = self.base / "cos-ledger"
        self.tasks_root = self.base / "cos"
        self.fail_file = self.base / "inproc-fail"
        self.config_path = self.base / "config.json"
        self.config = {"schema": 1, "boundary": "personal", "backend": "dual", "region": REGION, "urls": URLS,
                       "roles": ROLES, "source_profile": "pve-bootstrap-ssm", "session_name": "lab-dev",
                       "transport": "inproc", "inproc_store": str(self.base / "ledger.sqlite3"),
                       "inproc_fail": str(self.fail_file)}
        self.config_path.write_text(json.dumps(self.config))
        self.env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], client.CONFIG_ENV: str(self.config_path), client.STATE_ENV: str(self.state),
                    "COS_STATE_DIR": str(self.tasks_root), "COS_LEDGER_MODE": "work"}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(cosl.CREDS_ENV, None)
        self.controller = client.open_inproc(self.config)
        self.seed(TASK)
        self.issue(TASK, 1, time.time() + 3600)

    # Fixtures -------------------------------------------------------------------------------------------
    def command(self, kind, task_id, **payload):
        return {"type": kind, "task_id": task_id, "request_id": "req-" + uuid.uuid4().hex[:12], "actor": OWNER,
                "lease_epoch": self.epoch, "payload": payload}

    def seed(self, task_id, nonce=NONCE):
        """A live attempt 1 on the service (controller commands through the control function) and the task
        directory the worker's brief names."""
        self.epoch = self.controller.claim_lease(OWNER)
        self.controller.submit(self.command("new", task_id, topic="t", cwd="/tmp", scope="s", acceptance=["a"],
                                            fresh_worker=True))
        reserved = self.controller.submit(self.command("attempt", task_id, reason="go", nonce=nonce))
        self.assertEqual(reserved["response"]["nonce"], nonce)
        self.controller.submit(self.command("bind", task_id, pane="w2:p2"))
        task_dir = self.tasks_root / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "task.json").write_text(json.dumps({"id": task_id, "attempts": [{"number": 1, "nonce": nonce}]}))

    def issue(self, task_id, attempt, expires):
        base, assume, calls = fake_session(expires)
        path, _ = aws_creds.issue_attempt_credentials(self.config, task_id, attempt, state=self.state, base=base,
                                                      assume=assume)
        self.assertEqual(calls[1][2], f"w.{task_id}.{attempt}")
        return path

    def facts(self, task_id=TASK, attempt=1, kind=""):
        return self.controller.call("read", "facts", task_id=task_id, attempt=attempt, kind=kind)

    def inbox(self, *args, env=None):
        return subprocess.run([sys.executable, str(INBOX), *args], env=env or dict(os.environ), text=True,
                              capture_output=True, timeout=30)

    def post_args(self, task_id=TASK, attempt="1", text="halfway"):
        return ["post", "--task-dir", str(self.tasks_root / task_id), "--task-id", task_id, "--attempt", attempt,
                "--nonce", NONCE, "--kind", "step", "--step", "1/2", "--text", text]

    def drain(self, task_id=TASK, attempt=1, **kwargs):
        return cosl.drain_attempt(task_id, attempt, state=self.state, **kwargs)


class FilesModeTests(WorkerLedgerCase):
    def test_files_mode_is_the_default_and_touches_only_the_task_directory(self):
        for value in (None, "files", "Work", "dual"):
            env = dict(os.environ)
            env.pop("COS_LEDGER_MODE")
            if value is not None:
                env["COS_LEDGER_MODE"] = value
            with self.subTest(mode=value):
                done = self.inbox(*self.post_args(), env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                result = json.loads(done.stdout)
                self.assertNotIn("ledger", result)
                self.assertTrue((self.tasks_root / TASK / "inbox" / result["posted"]).is_file())
                self.assertFalse((self.state / "worker").exists())
        self.assertEqual(self.facts(), [])

    def test_cosl_post_refuses_in_files_mode(self):
        env = dict(os.environ, COS_LEDGER_MODE="files")
        done = subprocess.run([sys.executable, "-I", "-B", str(COSL), "post", "--task-id", TASK, "--attempt", "1",
                               "--nonce", NONCE, "--kind", "note", "--text", "x"], env=env, text=True,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn("COS_LEDGER_MODE is not work", done.stderr)
        self.assertFalse((self.state / "worker").exists())


class WorkModeTests(WorkerLedgerCase):
    def test_inbox_post_and_checklist_reach_the_work_function_and_the_read_function(self):
        done = self.inbox(*self.post_args())
        self.assertEqual(done.returncode, 0, done.stderr)
        posted = json.loads(done.stdout)
        self.assertEqual((posted["ledger"]["queued"], posted["ledger"]["sent"], posted["ledger"]["left"]),
                         (True, 1, 0), posted)
        file_body = (self.tasks_root / TASK / "inbox" / posted["posted"]).read_text().rstrip("\n")
        items = '[{"text": "Build", "state": "doing"}]'
        checked = self.inbox("tasks", "--task-dir", str(self.tasks_root / TASK), "--task-id", TASK, "--attempt", "1",
                             "--nonce", NONCE, "--items", items)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["ledger"]["sent"], 1)
        facts = {item["sk"]: item for item in self.facts()}
        key = "MSG#" + posted["posted"][:-len(".json")]
        self.assertEqual(facts[key]["body"], file_body)          # the same bytes as the inbox file
        self.assertEqual(json.loads(facts["CHK"]["body"])["items"], [{"text": "Build", "state": "doing"}])
        unread = self.controller.call("read", "inbox", task_id=TASK, attempt=1)
        self.assertEqual([item["sk"] for item in unread], [key])
        self.assertEqual(json.loads((self.state / "worker" / f"{TASK}.1" / "nonce").read_text()), {"nonce": NONCE})

    def test_hook_entries_without_a_nonce_take_it_from_the_task_record(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 5, "body": '{"status": "working"}'})
        box.put("he", "hook_event", {"key": "100-ab", "line": '{"event": "PostToolUse"}'})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["left"]), (2, 0), summary)
        facts = {item["sk"]: item["body"] for item in self.facts()}
        self.assertEqual(facts["HOOK"], '{"status": "working"}')
        self.assertEqual(facts["HE#100-ab"], '{"event": "PostToolUse"}')

    def test_without_a_known_nonce_worker_state_waits_and_hook_events_still_go(self):
        (self.tasks_root / TASK / "task.json").write_text(json.dumps({"id": TASK, "attempts": []}))
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 5, "body": "{}"})
        box.put("he", "hook_event", {"key": "101-ab", "line": "{}"})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["waiting_nonce"], summary["left"]), (1, 1, 1), summary)
        box.write_nonce(NONCE)
        self.assertEqual(self.drain()["sent"], 1)
        self.assertEqual({item["sk"] for item in self.facts()}, {"HOOK", "HE#101-ab"})

    def test_a_newer_worker_state_supersedes_a_queued_one(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 1, "body": "old"})
        first = box.names()
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 2, "body": "new"})
        self.assertEqual(len(box.names()), 1)
        self.assertNotEqual(box.names(), first)
        self.drain()
        self.assertEqual([item["body"] for item in self.facts(kind="HOOK")], ["new"])

    def test_the_outbox_is_capped(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        line = "x" * 4000
        queued = [box.put("he", "hook_event", {"key": f"k{i}", "line": line}) for i in range(80)]
        self.assertIn(None, queued)
        self.assertLessEqual(box.size(), cosl.OUTBOX_CAP)
        self.assertEqual(queued.index(None), len(box.names()))

    def test_a_secret_shaped_body_never_leaves_the_host(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "s1", "line": "token ghp_" + "A1b2C3d4" * 4 + "Zz9Y"})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"]), (0, 1))
        self.assertIn("SecretDetected", json.loads((box.parked_dir / box.parked()[0]).read_text())["parked"])
        self.assertEqual(self.facts(), [])


class DeniedWriteTests(WorkerLedgerCase):
    """The function takes the attempt from the session name; the body cannot widen it."""

    def test_a_fact_for_another_attempt_or_task_is_refused_and_parked(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("msg", "post", {"attempt": 2, "kind": "MSG", "key": "2-1-aa", "body": "{}", "nonce": NONCE})
        box.put("msg", "post", {"task_id": OTHER_TASK, "kind": "MSG", "key": "1-1-bb", "body": "{}", "nonce": NONCE})
        box.put("msg", "post", {"kind": "MSG", "key": "1-1-cc", "body": "{}", "nonce": NONCE})   # positive control
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"], summary["left"]), (1, 2, 0), summary)
        reasons = [json.loads((box.parked_dir / name).read_text())["parked"] for name in box.parked()]
        self.assertEqual(reasons, ["Forbidden: a worker session may write only its own attempt's facts"] * 2)
        self.assertEqual([item["sk"] for item in self.facts()], ["MSG#1-1-cc"])
        self.assertEqual(self.controller.store.query(model.worker_pk(TASK, 2)), [])
        self.assertEqual(self.controller.store.query(model.worker_pk(OTHER_TASK, 1)), [])

    def test_attempt_two_credentials_cannot_write_while_attempt_one_is_live(self):
        """An attempt 2 session (another attempt of the same task) cannot write: the service has no live
        attempt 2, so the kernel refuses it (422) and nothing lands."""
        self.issue(TASK, 2, time.time() + 3600)
        box = cosl.AttemptOutbox(TASK, 2, self.state)
        box.put("msg", "post", {"kind": "MSG", "key": "2-1-dd", "body": "{}", "nonce": NONCE})
        summary = self.drain(attempt=2)
        self.assertEqual((summary["sent"], summary["parked"]), (0, 1), summary)
        self.assertEqual(self.controller.store.query(model.worker_pk(TASK, 2)), [])

    def test_a_credential_file_of_another_attempt_is_not_used(self):
        other = self.issue(TASK, 2, time.time() + 3600)
        os.environ[cosl.CREDS_ENV] = str(other)          # attempt 2's file named for attempt 1's outbox
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("msg", "post", {"kind": "MSG", "key": "1-2-ee", "body": "{}", "nonce": NONCE})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["stopped"], summary["left"]), (0, "unavailable:unconfigured", 1))
        self.assertEqual(self.facts(), [])

    def test_a_wrong_nonce_is_refused_by_the_kernel(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("msg", "post", {"kind": "MSG", "key": "1-3-ff", "body": "{}", "nonce": "f" * 16})
        summary = self.drain()
        self.assertEqual(summary["parked"], 1)
        self.assertIn("nonce", json.loads((box.parked_dir / box.parked()[0]).read_text())["parked"])
        self.assertEqual(self.facts(), [])


class QueueingTests(WorkerLedgerCase):
    def test_expired_credentials_queue_and_drain_after_renewal(self):
        self.issue(TASK, 1, time.time() - 10)
        done = self.inbox(*self.post_args(text="while expired"))
        self.assertEqual(done.returncode, 0, done.stderr)
        ledger = json.loads(done.stdout)["ledger"]
        self.assertEqual((ledger["queued"], ledger["sent"], ledger["stopped"], ledger["left"]),
                         (True, 0, "unavailable:credentials_expired", 1), ledger)
        self.assertEqual(self.facts(), [])
        status = json.loads((self.state / "worker" / f"{TASK}.1" / "status.json").read_text())
        self.assertEqual(status["last_error"]["kind"], "unavailable:credentials_expired")
        # The breaker holds a second automatic drain; renewal plus the explicit drain sends it.
        self.assertEqual(self.drain(blocking=False)["stopped"], "breaker")
        self.issue(TASK, 1, time.time() + 3600)
        renewed = self.drain(reset=True)
        self.assertEqual((renewed["sent"], renewed["left"]), (1, 0), renewed)
        self.assertEqual(len(self.facts(kind="MSG#")), 1)

    def test_missing_credentials_queue(self):
        aws_creds.remove_attempt_credentials(self.state, TASK, 1)
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "m1", "line": "{}"})
        self.assertEqual(self.drain()["stopped"], "unavailable:credentials_expired")
        self.issue(TASK, 1, time.time() + 3600)
        self.assertEqual(self.drain(reset=True)["sent"], 1)

    def test_offline_queues_and_drains_when_back(self):
        for word in ("refused", "503", "500"):
            with self.subTest(failure=word):
                self.fail_file.write_text(word)
                done = self.inbox(*self.post_args(text="offline " + word))
                ledger = json.loads(done.stdout)["ledger"]
                self.assertEqual((ledger["queued"], ledger["sent"]), (True, 0), ledger)
                self.assertTrue(ledger["stopped"].startswith("unavailable:"), ledger)
                self.fail_file.unlink()
                self.assertEqual(self.drain(reset=True)["left"], 0)
        self.assertEqual(len(self.facts(kind="MSG#")), 3)

    def test_the_cosl_cli_drains_and_observe_prints_no_key(self):
        self.issue(TASK, 1, time.time() - 10)
        env = dict(os.environ)
        posted = subprocess.run([sys.executable, "-I", "-B", str(COSL), "post", "--task-id", TASK, "--attempt", "1",
                                 "--nonce", NONCE, "--kind", "note", "--text", "remote note"], env=env, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(posted.returncode, 0, posted.stderr)
        observed = subprocess.run([sys.executable, "-I", "-B", str(COSL), "observe", "--task-id", TASK, "--attempt",
                                   "1"], env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(observed.returncode, 0, observed.stderr)
        self.assertEqual(len(json.loads(observed.stdout)["outbox"]), 1)
        self.assertNotIn(SECRET_KEY, observed.stdout + posted.stdout)
        self.issue(TASK, 1, time.time() + 3600)
        drained = subprocess.run([sys.executable, "-I", "-B", str(COSL), "drain", "--task-id", TASK, "--attempt", "1"],
                                 env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual((drained.returncode, json.loads(drained.stdout)["sent"]), (0, 1), drained.stderr)
        self.assertEqual(len(self.facts(kind="MSG#")), 1)

    def test_cosl_publish_sends_the_envelope_once(self):
        envelope = self.base / "envelope-1.json"
        envelope.write_text(json.dumps({"status": "done"}))
        for _ in range(2):
            done = subprocess.run([sys.executable, "-I", "-B", str(COSL), "publish", "--task-id", TASK, "--attempt",
                                   "1", "--nonce", NONCE, "--envelope", str(envelope)], env=dict(os.environ),
                                  text=True, capture_output=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["sent"], 1)
        self.assertEqual([item["body"] for item in self.facts(kind="ENV")], [envelope.read_text()])


class CoslCommandTests(WorkerLedgerCase):
    def cosl(self, *args, env=None):
        return subprocess.run([sys.executable, "-I", "-B", str(COSL), *args], env=env or dict(os.environ), text=True,
                              capture_output=True, timeout=30)

    def test_creds_remove_deletes_the_attempt_file(self):
        path = self.state / "creds" / f"{TASK}.1.json"
        self.assertTrue(path.is_file())
        done = self.cosl("creds", "--remove", "--task-id", TASK, "--attempt", "1")
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {"removed": True}), done.stderr)
        self.assertFalse(path.exists())

    def test_creds_refuses_a_work_boundary_before_any_aws_call(self):
        self.config_path.write_text(json.dumps({**self.config, "transport": None, "boundary": "work"}))
        env = dict(os.environ, PATH="/nonexistent")          # an aws CLI call would fail differently
        done = self.cosl("creds", "--task-id", TASK, "--attempt", "2", env=env)
        self.assertEqual(done.returncode, 1)
        self.assertRegex(done.stderr, 'boundary personal|boundary "work" runs only a local backend')
        self.assertFalse((self.state / "creds" / f"{TASK}.2.json").exists())

    def test_brief_prints_only_a_local_brief(self):
        missing = self.cosl("brief", "--task-id", TASK, "--attempt", "1")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no read function", missing.stderr)
        (self.tasks_root / TASK / "brief-1.md").write_text("the brief\n")
        self.assertEqual(self.cosl("brief", "--task-id", TASK, "--attempt", "1").stdout, "the brief\n")

    def test_identity_is_checked(self):
        for task_id, attempt in (("XYZ", "1"), (TASK, "0"), (TASK, "1000")):
            done = self.cosl("observe", "--task-id", task_id, "--attempt", attempt)
            self.assertEqual(done.returncode, 1, (task_id, attempt))
        self.assertFalse((self.state / "worker").exists())


class NonceTests(WorkerLedgerCase):
    """Review note N2: one post with a mistyped nonce must not become the nonce of later hook facts."""

    def wrong_post(self):
        args = self.post_args(text="typo")
        args[args.index("--nonce") + 1] = "0" * 16
        done = self.inbox(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["ledger"]

    def test_a_wrong_nonce_post_does_not_poison_later_hook_facts(self):
        ledger = self.wrong_post()
        self.assertEqual((ledger["sent"], ledger["parked"]), (0, 1), ledger)     # the typo alone is refused
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 7, "body": '{"status": "working"}'})
        box.put("he", "hook_event", {"key": "200-ab", "line": "{}"})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"], summary["left"]), (2, 0, 0), summary)
        self.assertEqual({item["sk"] for item in self.facts()}, {"HOOK", "HE#200-ab"})
        self.assertFalse((self.state / "worker" / f"{TASK}.1" / "nonce").exists())

    def remote_post(self, nonce, key):
        """cosl post's path on a remote worker host: no task directory, the brief's nonce in the entry."""
        return cosl.queue_and_drain(TASK, 1, "msg", "post", {"kind": "MSG", "key": key, "body": "{}"}, nonce=nonce,
                                    state=self.state)

    def test_without_the_task_record_only_an_accepted_nonce_is_used(self):
        (self.tasks_root / TASK / "task.json").unlink()                             # a remote worker
        typo = self.remote_post("0" * 16, "1-1-aa")
        self.assertEqual((typo["sent"], typo["parked"]), (0, 1), typo)
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 7, "body": "{}"})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"], summary["waiting_nonce"]), (0, 0, 1), summary)
        right = self.remote_post(NONCE, "1-2-bb")                                   # accepted: recorded
        self.assertEqual((right["sent"], right["left"], right["waiting_nonce"]), (2, 0, 0), right)
        self.assertEqual(json.loads((self.state / "worker" / f"{TASK}.1" / "nonce").read_text()), {"nonce": NONCE})
        self.assertIn("HOOK", {item["sk"] for item in self.facts()})              # sent in the same drain

    def test_a_malformed_nonce_is_refused_before_anything_is_queued(self):
        result = self.remote_post("not-a-nonce", "1-3-cc")
        self.assertEqual((result["queued"], result["stopped"]), (False, "error:Refused"), result)
        self.assertEqual(cosl.AttemptOutbox(TASK, 1, self.state).names(), [])

    def test_a_malformed_record_or_file_is_no_nonce(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.secure()
        record = self.tasks_root / TASK / "task.json"
        data = json.loads(record.read_text())
        data["attempts"][0]["nonce"] = "not-hex"
        record.write_text(json.dumps(data))
        client.write_private(box.root / "nonce", {"nonce": "e" * 16})
        self.assertEqual(box.nonce(self.tasks_root), "e" * 16)
        client.write_private(box.root / "nonce", {"nonce": "e" * 15})
        self.assertIsNone(box.nonce(self.tasks_root))

    def test_a_hook_fact_sent_without_any_nonce_records_none(self):
        (self.tasks_root / TASK / "task.json").unlink()
        result = cosl.queue_and_drain(TASK, 1, "he", "hook_event", {"key": "205-aa", "line": "{}"}, state=self.state)
        self.assertEqual(result["sent"], 1, result)
        self.assertFalse((self.state / "worker" / f"{TASK}.1" / "nonce").exists())

    def test_a_nonce_is_recorded_only_into_a_real_attempt_directory(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        target = self.base / "elsewhere"
        target.mkdir(mode=0o700)
        box.root.parent.mkdir(parents=True, mode=0o700)
        box.root.symlink_to(target)
        with self.assertRaises(cosl.Refused):
            box.write_nonce(NONCE)
        self.assertEqual(os.listdir(target), [])

    def passes(self, box, remote=None):
        real = cosl._drain_pass
        with mock.patch.object(cosl, "_drain_pass", side_effect=real) as counted:
            summary = cosl.drain(box, remote or self.remote(), client.Breaker(box.root / "breaker.json"))
        return summary, counted.call_count

    def remote(self):
        credentials = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        return cosl.open_work(self.config, credentials)

    def test_a_drain_passes_again_only_when_a_nonce_arrived_for_waiting_entries(self):
        (self.tasks_root / TASK / "task.json").unlink()
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 1, "body": "{}"})
        summary, passes = self.passes(box)                                     # waiting, no nonce: one pass
        self.assertEqual((summary["waiting_nonce"], passes), (1, 1), summary)
        box.put("msg", "post", {"kind": "MSG", "key": "1-4-aa", "body": "{}", "nonce": NONCE})
        summary, passes = self.passes(box)                                     # the nonce arrives: a second pass
        self.assertEqual((summary["sent"], summary["waiting_nonce"], passes), (2, 0, 2), summary)
        box.put("msg", "post", {"kind": "MSG", "key": "1-5-aa", "body": "{}", "nonce": NONCE})
        summary, passes = self.passes(box)                                     # nothing waited: one pass
        self.assertEqual((summary["sent"], passes), (1, 1), summary)

    def test_an_unrecorded_nonce_is_no_reason_to_pass_again(self):
        (self.tasks_root / TASK / "task.json").unlink()
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 1, "body": "{}"})
        box.put("msg", "post", {"kind": "MSG", "key": "1-6-aa", "body": "{}", "nonce": NONCE})
        with mock.patch.object(cosl.AttemptOutbox, "write_nonce", side_effect=OSError(28, "No space left")):
            summary, passes = self.passes(box)
        self.assertEqual((summary["sent"], summary["waiting_nonce"], passes), (1, 1, 1), summary)

    def test_the_task_record_wins_over_a_stale_nonce_file(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.root.mkdir(parents=True, mode=0o700)
        client.write_private(box.root / "nonce", {"nonce": "e" * 16})               # written by an M8 inbox.py
        box.put("hook", "put_state", {"kind": "HOOK", "seq": 9, "body": "{}"})
        self.assertEqual(self.drain()["sent"], 1)


class LostWakeupTests(WorkerLedgerCase):
    """Review note N3: an entry queued while another drain holds the lock is sent without a later hook event."""

    def test_an_entry_queued_during_a_drain_is_sent_by_the_holder(self):
        import threading
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "300-aa", "line": "{}"})
        entered, release = threading.Event(), threading.Event()
        credentials = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        remote = cosl.open_work(self.config, credentials)

        class Slow:
            def call(self, *args, **kwargs):
                if not entered.is_set():
                    entered.set()
                    release.wait(10)
                return remote.call(*args, **kwargs)
        results = {}
        holder = threading.Thread(target=lambda: results.update(a=cosl.drain(
            box, Slow(), client.Breaker(box.root / "breaker.json"))))
        holder.start()
        self.assertTrue(entered.wait(10))
        box.put("he", "hook_event", {"key": "300-bb", "line": "{}"})                # the Notification's entry
        second = cosl.drain(box, remote, client.Breaker(box.root / "breaker.json"))  # the spawned drain
        self.assertEqual(second["stopped"], "busy", second)
        release.set()
        holder.join(20)
        self.assertEqual((results["a"]["sent"], results["a"]["left"]), (2, 0), results)
        self.assertEqual({item["sk"] for item in self.facts()}, {"HE#300-aa", "HE#300-bb"})
        self.assertFalse(box.rerun_requested())

    def remote(self):
        credentials = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        return cosl.open_work(self.config, credentials)

    def test_the_rerun_flag_never_follows_a_link_and_may_be_raised_twice(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.secure()
        target = self.base / "flag-target"
        box.rerun_flag.symlink_to(target)
        box.request_rerun()
        self.assertFalse(target.exists())
        self.assertTrue(box.rerun_requested())
        box.take_rerun()
        box.request_rerun()
        box.request_rerun()
        self.assertTrue(box.rerun_requested())

    def test_a_service_failure_ends_the_drain_even_with_a_rerun_flag(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "302-aa", "line": "{}"})

        class Offline:
            def call(self, *_args, **_kwargs):
                box.request_rerun()
                raise model.Unavailable("network", "offline")
        summary = cosl.drain(box, Offline(), client.Breaker(box.root / "breaker.json"))
        self.assertEqual((summary["stopped"], summary["left"]), ("unavailable:network", 1), summary)

    def test_a_blocking_drain_waits_for_the_holder(self):
        import threading
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "303-aa", "line": "{}"})
        held, release = threading.Event(), threading.Event()

        def hold():
            with box.lock(True):
                held.set()
                release.wait(10)
        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(10))
        threading.Timer(0.5, release.set).start()
        summary = cosl.drain(box, self.remote(), client.Breaker(box.root / "breaker.json"), blocking=True)
        holder.join(10)
        self.assertEqual((summary["sent"], summary["stopped"]), (1, None), summary)

    def test_a_failed_nonce_record_does_not_stop_the_drain(self):
        (self.tasks_root / TASK / "task.json").unlink()
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("msg", "post", {"kind": "MSG", "key": "1-9-aa", "body": "{}", "nonce": NONCE})
        box.put("he", "hook_event", {"key": "304-aa", "line": "{}"})
        box.put("msg", "post", {"kind": "MSG", "key": "1-9-bb", "body": "{}", "nonce": NONCE})
        for failure in (OSError(28, "No space left"), cosl.Refused("a symlinked attempt directory")):
            with self.subTest(failure=type(failure).__name__):
                box.put("he", "hook_event", {"key": "304-" + type(failure).__name__, "line": "{}"})
                key = "1-9-" + type(failure).__name__[:2].lower()
                box.put("msg", "post", {"kind": "MSG", "key": key, "body": "{}", "nonce": NONCE})
                with mock.patch.object(cosl.AttemptOutbox, "write_nonce", side_effect=failure):
                    summary = cosl.drain(box, self.remote(), client.Breaker(box.root / "breaker.json"))
                self.assertEqual(summary["left"], 0, summary)

    def test_a_rerun_flag_raised_forever_ends_after_max_rounds(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.secure()
        real = cosl._drain_pass
        with mock.patch.object(cosl.AttemptOutbox, "rerun_requested", return_value=True), \
                mock.patch.object(cosl, "_drain_pass", side_effect=real) as counted:
            summary = cosl.drain(box, self.remote(), client.Breaker(box.root / "breaker.json"))
        self.assertEqual((summary["stopped"], counted.call_count), (None, 50), summary)   # MAX_ROUNDS

    def test_a_drain_that_finds_the_lock_busy_tries_again(self):
        """The holder may release between the first try and the flag; the second try then drains."""
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.put("he", "hook_event", {"key": "301-aa", "line": "{}"})
        real = box.lock
        tries = []

        @__import__("contextlib").contextmanager
        def first_busy(blocking=False):
            tries.append(blocking)
            if len(tries) == 1:
                yield False
                return
            with real(blocking) as held:
                yield held
        box.lock = first_busy
        credentials = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        summary = cosl.drain(box, cosl.open_work(self.config, credentials), client.Breaker(box.root / "breaker.json"))
        self.assertEqual((summary["sent"], summary["left"], len(tries)), (1, 0, 2), summary)


class PathSafetyTests(WorkerLedgerCase):
    """Review note N4: the Python path refuses what the Ruby hooks refuse."""

    def test_a_symlinked_outbox_is_refused_not_followed(self):
        target = self.base / "elsewhere"
        target.mkdir(mode=0o755)
        target.chmod(0o755)
        attempt = self.state / "worker" / f"{TASK}.1"
        attempt.mkdir(parents=True, mode=0o700)
        (attempt / "outbox").symlink_to(target)
        done = self.inbox(*self.post_args(text="through a link"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["ledger"]["queued"], False, done.stdout)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        self.assertEqual(os.listdir(target), [])
        self.assertTrue((self.tasks_root / TASK / "inbox").is_dir())               # the files are still written

    def test_a_linked_entry_never_copies_its_target_into_parked(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.dir.mkdir(parents=True, mode=0o700)
        creds = self.state / "creds" / f"{TASK}.1.json"
        (box.dir / f"{time.time_ns():020d}-0000001-he-deadbeef.json").symlink_to(creds)
        summary = self.drain()
        self.assertEqual((summary["parked"], summary["left"]), (1, 0), summary)
        for path in box.parked_dir.iterdir():
            self.assertNotIn(SECRET_KEY, path.read_text())
            self.assertEqual(json.loads(path.read_text()), {"parked": "unreadable outbox entry"})
        self.assertIn(SECRET_KEY, creds.read_text())                                # the link target is untouched

    def test_a_relative_state_directory_is_refused(self):
        cwd = self.base / "checkout"
        cwd.mkdir()
        env = dict(os.environ, COS_LEDGER_STATE="rel-state")
        done = subprocess.run([sys.executable, str(INBOX), *self.post_args(text="relative")], env=env, cwd=cwd,
                              text=True, capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["ledger"]["queued"], False, done.stdout)
        self.assertEqual(os.listdir(cwd), [])

    def outbox(self):
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.dir.mkdir(parents=True, mode=0o700)
        return box

    def entry_name(self, label="he"):
        return f"{time.time_ns():020d}-0000001-{label}-{uuid.uuid4().hex[:8]}.json"

    def test_a_foreign_owned_level_is_refused(self):
        with mock.patch.object(cosl.os, "getuid", return_value=os.getuid() + 1):
            result = cosl.queue_and_drain(TASK, 1, "he", "hook_event", {"key": "k", "line": "{}"}, state=self.state)
        self.assertEqual((result["queued"], result["stopped"]), (False, "error:Refused"), result)
        self.assertEqual(cosl.AttemptOutbox(TASK, 1, self.state).names(), [])

    def test_a_symlinked_parked_directory_is_refused(self):
        box = self.outbox()
        target = self.base / "elsewhere"
        target.mkdir(mode=0o755)
        target.chmod(0o755)
        (box.dir / "parked").symlink_to(target)
        (box.dir / self.entry_name()).write_text('{"function": "control"}')
        summary = self.drain()
        self.assertTrue(summary["stopped"].startswith("refused:"), summary)
        self.assertEqual((os.listdir(target), stat.S_IMODE(target.stat().st_mode)), ([], 0o755))

    def test_drain_itself_refuses_a_symlinked_outbox(self):
        target = self.base / "elsewhere"
        target.mkdir(mode=0o700)
        box = cosl.AttemptOutbox(TASK, 1, self.state)
        box.root.mkdir(parents=True, mode=0o700)
        box.dir.symlink_to(target)
        credentials = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        with self.assertRaises(cosl.Refused):
            cosl.drain(box, cosl.open_work(self.config, credentials), client.Breaker(self.base / "breaker.json"))
        self.assertEqual(os.listdir(target), [])

    def test_a_linked_valid_entry_is_parked_not_sent(self):
        box = self.outbox()
        outside = self.base / "outside.json"
        outside.write_text(json.dumps({"v": 1, "function": "work", "op": "hook_event", "task_id": TASK, "attempt": 1,
                                       "arguments": {"task_id": TASK, "attempt": 1, "key": "x1", "line": "{}"}}))
        (box.dir / self.entry_name()).symlink_to(outside)
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"], summary["left"]), (0, 1, 0), summary)
        self.assertEqual(self.facts(), [])
        self.assertTrue(outside.exists())

    def test_a_dangling_link_is_parked_and_removed(self):
        box = self.outbox()
        (box.dir / self.entry_name()).symlink_to(self.base / "nothing-here.json")
        summary = self.drain()
        self.assertEqual((summary["parked"], summary["left"]), (1, 0), summary)

    def test_a_directory_under_an_entry_name_does_not_stop_the_drain(self):
        box = self.outbox()
        (box.dir / f"{1:020d}-0000001-he-00000000.json").mkdir()
        box.put("he", "hook_event", {"key": "d1", "line": "{}"})
        summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"]), (1, 1), summary)
        self.assertEqual([item["sk"] for item in self.facts()], ["HE#d1"])

    def test_misshapen_or_oversized_entries_park_their_reason_only(self):
        box = self.outbox()
        (box.dir / self.entry_name()).write_text(json.dumps({"function": "control", "op": "submit", "arguments": {},
                                                             "secret_key": SECRET_KEY}))
        big = {"v": 1, "function": "work", "op": "hook_event", "task_id": TASK, "attempt": 1,
               "arguments": {"task_id": TASK, "attempt": 1, "key": "big", "line": json.dumps("x" * 256 * 1024)}}
        (box.dir / self.entry_name()).write_text(json.dumps(big))
        good = {"v": 1, "function": "work", "op": "hook_event", "task_id": TASK, "attempt": 1,
                "arguments": {"task_id": TASK, "attempt": 1, "key": "m1", "line": "{}"}}
        for change in ({"function": "control"}, {"op": "put_state"}, {"arguments": ["key", "m1"]}):
            (box.dir / self.entry_name()).write_text(json.dumps({**good, **change}))
        summary = self.drain()
        self.assertEqual((summary["parked"], summary["sent"]), (5, 0), summary)
        for name in box.parked():
            self.assertEqual(json.loads((box.parked_dir / name).read_text()), {"parked": "unreadable outbox entry"})

    def test_a_refused_entry_leaves_no_descriptor_open(self):
        box = self.outbox()
        names = [f"{n:020d}-0000001-he-0000000{n}.json" for n in (1, 2)]
        (box.dir / names[0]).mkdir()
        (box.dir / names[1]).write_bytes(b"x" * (256 * 1024 + 1))
        before = len(os.listdir("/dev/fd"))
        for _ in range(5):
            self.assertEqual([box.read(name) for name in names], [None, None])
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_a_symlinked_lock_file_is_not_followed(self):
        box = self.outbox()
        target = self.base / "lock-target"
        target.write_text("keep")
        (box.dir / ".lock").symlink_to(target)
        result = cosl.queue_and_drain(TASK, 1, "he", "hook_event", {"key": "l1", "line": "{}"}, state=self.state)
        self.assertNotEqual(result.get("sent"), 1, result)
        self.assertEqual(self.facts(), [])
        self.assertEqual(target.read_text(), "keep")

    def test_every_level_is_checked_and_created_private(self):
        for level in ("state", "worker", "attempt", "outbox"):
            with self.subTest(level=level):
                state = self.base / ("levels-" + level)
                paths = {"state": state, "worker": state / "worker", "attempt": state / "worker" / f"{TASK}.1",
                         "outbox": state / "worker" / f"{TASK}.1" / "outbox"}
                target = self.base / ("target-" + level)
                target.mkdir(mode=0o700)
                paths[level].parent.mkdir(parents=True, exist_ok=True)
                paths[level].symlink_to(target)
                result = cosl.queue_and_drain(TASK, 1, "he", "hook_event", {"key": "v", "line": "{}"}, state=state)
                self.assertEqual((result["queued"], result["stopped"]), (False, "error:Refused"), result)
                self.assertEqual(os.listdir(target), [])
        state = self.base / "levels-fresh"
        cosl.queue_and_drain(TASK, 1, "he", "hook_event", {"key": "w", "line": "{}"}, state=state)
        attempt = state / "worker" / f"{TASK}.1"
        for path in (state, state / "worker", attempt, attempt / "outbox"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)

    def test_a_fifo_under_an_entry_name_neither_blocks_nor_stops_the_drain(self):
        import threading
        box = self.outbox()
        os.mkfifo(box.dir / f"{1:020d}-0000001-he-00000001.json", 0o600)
        box.put("he", "hook_event", {"key": "f1", "line": "{}"})
        done = {}
        worker = threading.Thread(target=lambda: done.update(summary=self.drain()), daemon=True)
        worker.start()
        worker.join(20)
        self.assertIn("summary", done, "the drain blocked on a FIFO")
        self.assertEqual((done["summary"]["sent"], done["summary"]["parked"]), (1, 1), done)

    def test_an_entry_gone_since_the_listing_is_skipped_not_parked(self):
        box = self.outbox()
        box.put("he", "hook_event", {"key": "g1", "line": "{}"})
        ghost = f"{1:020d}-0000001-he-0000000f.json"      # listed, then gone before it is read
        real = cosl.AttemptOutbox.names

        def names(outbox):
            listed = real(outbox)
            return sorted([*listed, ghost]) if listed else []
        with mock.patch.object(cosl.AttemptOutbox, "names", names):
            summary = self.drain()
        self.assertEqual((summary["sent"], summary["parked"]), (1, 0), summary)
        self.assertEqual(box.parked(), [])

    def test_an_entry_that_cannot_be_unlinked_does_not_stop_the_drain(self):
        box = self.outbox()
        box.put("he", "hook_event", {"key": "u1", "line": "{}"})
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.parent == box.dir and path.name.endswith(".json"):
                raise PermissionError(1, "Operation not permitted")   # macOS unlink(2) of a directory
            return real(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink):
            summary = self.drain()
        self.assertEqual(summary["sent"], 1, summary)

    def test_an_unwritable_level_is_a_refusal_with_no_status(self):
        with mock.patch.object(cosl, "real_dir", side_effect=PermissionError(13, "Permission denied")):
            summary = cosl.drain_attempt(TASK, 1, state=self.state, config=self.config)
        self.assertTrue(summary["stopped"].startswith("refused:"), summary)
        self.assertFalse((self.state / "worker" / f"{TASK}.1" / "status.json").exists())

    def test_issuance_checks_the_work_config_before_any_credential(self):
        issue = mock.Mock()
        remote = {key: value for key, value in self.config.items() if not key.startswith("inproc")}
        remote.pop("transport")
        for config in ({**remote, "boundary": "work"},
                       {**remote, "roles": {**ROLES, "worker": "arn:aws:iam::123456789012:role/other"}}):
            with self.subTest(config=config.get("boundary")), self.assertRaises(Exception):
                cosl.issue_credentials(TASK, 1, config=config, state=self.state, issue=issue)
        with mock.patch.dict(os.environ):
            os.environ.pop(client.CONFIG_ENV)
            with self.assertRaises(model.Unavailable):
                cosl.issue_credentials(TASK, 1, config=self.config, state=self.state, issue=issue)
        issue.assert_not_called()

    def test_the_credential_helpers_refuse_a_relative_state_directory(self):
        with self.assertRaises(cosl.Refused):
            cosl.issue_credentials(TASK, 1, config=self.config, state="relative", issue=mock.Mock())
        with self.assertRaises(cosl.Refused):
            cosl.remove_credentials(TASK, 1, state="relative")

    def test_a_symlinked_attempt_directory_gets_no_status_or_breaker(self):
        target = self.base / "elsewhere"
        target.mkdir(mode=0o755)
        (self.state / "worker").mkdir(parents=True, mode=0o700)
        (self.state / "worker" / f"{TASK}.1").symlink_to(target)
        summary = cosl.drain_attempt(TASK, 1, state=self.state, reset=True)
        self.assertTrue(summary["stopped"].startswith("refused:"), summary)
        self.assertEqual(os.listdir(target), [])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)


class PythonVersionTests(unittest.TestCase):
    """Review note N6: cosl needs 3.10+ (sigv4's PEP 604 annotations); an older interpreter gets one line, exit 3."""

    RUN = ("import runpy, sys; sys.version_info = (3, 9, 6, 'final', 0); sys.argv = [sys.argv[1], 'observe', "
           "'--task-id', 'a1b2c3d4e5f60718', '--attempt', '1']; runpy.run_path(sys.argv[0], run_name='__main__')")

    def test_an_old_interpreter_exits_3_with_one_line(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([sys.executable, "-I", "-B", "-c", self.RUN, str(COSL)], text=True,
                                  capture_output=True, timeout=30, env={"HOME": home, "PATH": "/usr/bin:/bin"})
            self.assertEqual(done.returncode, 3, done.stderr)
            self.assertEqual(done.stdout, "")
            self.assertRegex(done.stderr, r"\Acosl: refused: Python 3\.10 or later is required; .+\n\Z")
            self.assertEqual(os.listdir(home), [])

    def test_loading_it_as_a_module_raises_import_error_not_exit(self):
        loader = SourceFileLoader("cosl_old_python", str(COSL))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        with mock.patch.object(sys, "version_info", (3, 9, 6, "final", 0)):
            with self.assertRaises(ImportError):
                loader.exec_module(module)


class RemoteDocTests(unittest.TestCase):
    """Review note N1: references/remote.md says what the controller reads at this step."""

    TEXT = (SCRIPTS.parent / "references" / "remote.md").read_text(encoding="utf-8")

    def test_it_does_not_promise_that_the_controller_reads_the_read_function(self):
        text = " ".join(self.TEXT.split())
        self.assertFalse("controller reads them from the read function" in text)
        self.assertTrue("still reads the task-directory files" in text)
        self.assertTrue("not yet a replacement for the inbox helper" in text)

    def test_cosl_is_run_through_python3(self):
        """cosl is deployed 0644: a bare `cosl ...` command line would not run."""
        section = self.TEXT[self.TEXT.index("Ledger work mode (step M8"):self.TEXT.index("# remote-phase: directory")]
        spans = __import__("re").findall(r"`([^`]+)`", section.split("```")[0])
        commands = [span for span in spans if __import__("re").search(r"\bcosl [a-z]+", span)]
        self.assertTrue(commands)
        for command in (" ".join(command.split()) for command in commands):
            self.assertTrue(command.startswith("python3 ") and "scripts/cosl " in command, command)


class ControllerWiringTests(WorkerLedgerCase):
    """worker-open --ledger-mode work issues the credentials, placement puts the ledger variables into the
    worker's env_set, receive/retry/cancel delete the file and watch.py renews it while the attempt is live."""

    def setUp(self):
        super().setUp()
        import argparse
        import placement
        import tasks
        import watch
        self.tasks, self.placement, self.watch, self.argparse = tasks, placement, watch, argparse
        aws_creds.remove_attempt_credentials(self.state, TASK, 1)      # the controller issues it below
        self.task = {"id": TASK, "state": "running", "attempts": [{"number": 1, "nonce": NONCE}]}
        self.calls = []

    def issuer(self, expires, real=aws_creds.issue_attempt_credentials):
        def issue(config, task_id, attempt, *, state, timeout=None):
            base, assume, calls = fake_session(expires)
            self.calls.append((task_id, attempt, str(state)))
            return real(config, task_id, attempt, state=state, base=base, assume=assume, timeout=timeout)
        return issue

    def open(self, mode="work", machine=None, expires=None):
        args = self.argparse.Namespace(ledger_mode=mode, machine=machine)
        return self.tasks.open_ledger_mode(self.task, self.task["attempts"][-1], args,
                                           issue=self.issuer(expires or time.time() + 3600))

    def env_set(self, recipe=None):
        recipe = recipe or {"argv": ["claude"], "env_set": {}, "env_unset": []}
        return self.placement.sanitized(recipe, self.task, self.task["attempts"][-1], self.tasks_root)["env_set"]

    def test_worker_open_in_work_mode_reaches_the_work_function_through_the_worker_env(self):
        record = self.open()
        creds = self.state / "creds" / f"{TASK}.1.json"
        self.assertEqual(self.calls, [(TASK, 1, str(self.state))])
        self.assertEqual(record["creds"], str(creds))
        self.assertEqual(stat.S_IMODE(creds.stat().st_mode), 0o600)
        env = self.env_set({"argv": ["claude"], "env_set": {"COS_LEDGER_MODE": "files", "COS_LEDGER_CREDS": "/x"},
                            "env_unset": []})
        self.assertEqual({key: value for key, value in env.items() if key.startswith("COS_LEDGER_")},
                         {"COS_LEDGER_MODE": "work", "COS_LEDGER_CREDS": str(creds),
                          "COS_LEDGER_STATE": str(self.state), "COS_LEDGER_CONFIG": str(self.config_path)})
        worker = {key: value for key, value in os.environ.items() if not key.startswith("COS_LEDGER_")}
        worker.update(env)
        done = self.inbox(*self.post_args(text="from the opened worker"), env=worker)
        self.assertEqual(json.loads(done.stdout)["ledger"]["sent"], 1, done.stdout + done.stderr)
        self.assertEqual(len(self.facts(kind="MSG#")), 1)

    def test_files_mode_is_the_default_and_sets_nothing(self):
        for mode in (None, "files"):
            self.assertIsNone(self.open(mode))
        self.assertEqual(self.calls, [])
        env = self.env_set({"argv": ["claude"], "env_set": {"COS_LEDGER_MODE": "work"}, "env_unset": []})
        self.assertFalse([key for key in env if key.startswith("COS_LEDGER_")], env)
        self.assertFalse((self.state / "creds" / f"{TASK}.1.json").exists())

    def test_the_record_names_the_expiry_and_omits_an_unset_config(self):
        stub = mock.Mock()
        stub.issue_credentials.return_value = (self.state / "creds" / f"{TASK}.1.json", 1234.5)
        stub.state_root.return_value = self.state
        with mock.patch.object(self.tasks, "ledger_cosl", return_value=stub):
            with mock.patch.dict(os.environ):
                os.environ.pop(client.CONFIG_ENV)
                record = self.open()
        self.assertEqual(record, {"mode": "work", "creds": str(self.state / "creds" / f"{TASK}.1.json"),
                                  "state": str(self.state), "expires": 1234.5})
        self.assertNotIn("COS_LEDGER_CONFIG", self.env_set())

    def test_a_relative_config_variable_is_recorded_absolute(self):
        stub = mock.Mock()                                                     # no config is read here
        stub.issue_credentials.return_value = (self.state / "creds" / f"{TASK}.1.json", 1234.5)
        stub.state_root.return_value = self.state
        with mock.patch.object(self.tasks, "ledger_cosl", return_value=stub), \
                mock.patch.dict(os.environ, {client.CONFIG_ENV: "config.json"}), \
                mock.patch("os.getcwd", return_value=str(self.base)):
            record = self.open()
        self.assertEqual(record["config"], str(self.base / "config.json"))
        self.assertEqual(self.env_set()["COS_LEDGER_CONFIG"], str(self.base / "config.json"))

    def test_a_malformed_ledger_record_never_stops_a_save(self):
        self.task["attempts"] = [{"number": 1, "ledger": "work"},
                                 {"number": 2, "ledger": {"mode": "work", "state": "relative"}},
                                 {"number": 3}]
        self.task["state"] = "retry"
        self.tasks.settle_ledger_credentials(self.task)
        self.assertEqual(self.task["attempts"][0]["ledger"], "work")
        self.assertTrue(self.task["attempts"][1]["ledger"]["creds_error"].startswith("Refused: "))
        self.assertIsNone(self.watch.ledger_state({"ledger": "work"}))

    def test_a_missing_creds_path_is_refused(self):
        self.open()
        del self.task["attempts"][-1]["ledger"]["creds"]
        with self.assertRaisesRegex(ValueError, "absolute creds path"):
            self.env_set()

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, "local worker"):
            self.open(machine="mini-profile")
        self.task["attempts"][-1]["ended_at"] = "2026-12-12T00:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "live attempt"):
            self.open()
        del self.task["attempts"][-1]["ended_at"]
        self.task["state"] = "cancelled"
        with self.assertRaisesRegex(ValueError, "live attempt"):
            self.open()
        self.task["state"] = "running"
        self.config_path.write_text(json.dumps({**self.config, "transport": None, "boundary": "work"}))
        with self.assertRaisesRegex(ValueError, "not issued"):
            self.open()
        self.assertEqual(self.calls, [])                       # refused before any AWS call
        self.config_path.write_text(json.dumps(self.config))
        self.open()
        with self.assertRaisesRegex(ValueError, "reopen it with --ledger-mode work"):
            self.open("files")
        for bad in ("relative.json", "/tmp/a\0b"):
            self.task["attempts"][-1]["ledger"]["creds"] = bad
            with self.assertRaisesRegex(ValueError, "absolute creds path"):
                self.env_set()

    def test_the_parser_takes_ledger_mode_on_worker_open_only(self):
        parsed = self.tasks.parser().parse_args(["worker-open", TASK, "--hc-session", "s", "--ledger-mode", "work"])
        self.assertEqual(parsed.ledger_mode, "work")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            self.tasks.parser().parse_args(["helper-open", TASK, "--hc-session", "s", "--ledger-mode", "work"])

    def test_receive_retry_and_cancel_delete_the_file_and_a_live_attempt_keeps_it(self):
        creds = self.state / "creds" / f"{TASK}.1.json"
        for state, removed in (("running", False), ("needs-user", False), ("reviewing", True), ("accepted", True),
                               ("retry", True), ("cancelled", True)):
            with self.subTest(state=state):
                self.task = {"id": TASK, "state": "running", "attempts": [{"number": 1, "nonce": NONCE}]}
                self.open()
                self.task["state"] = state
                self.tasks.settle_ledger_credentials(self.task)
                ledger = self.task["attempts"][-1]["ledger"]
                self.assertEqual(creds.exists(), not removed)
                self.assertEqual((bool(ledger.get("creds_removed_at")), ledger.get("creds_removed")),
                                 (removed, True if removed else None))
        self.task = {"id": TASK, "state": "running", "attempts": [{"number": 1, "nonce": NONCE}]}
        self.open()
        self.task["attempts"][-1]["ended_at"] = "2026-12-12T00:00:00+00:00"   # criteria --end-attempt
        self.tasks.settle_ledger_credentials(self.task)
        self.assertFalse(creds.exists())
        first = self.task["attempts"][-1]["ledger"]["creds_removed_at"]
        with mock.patch.object(self.tasks, "remove_ledger_credentials") as again:
            self.tasks.settle_ledger_credentials(self.task)                     # removed once, not again
        again.assert_not_called()
        self.assertEqual(self.task["attempts"][-1]["ledger"]["creds_removed_at"], first)

    def test_an_earlier_attempt_loses_its_file_while_the_latest_keeps_its_own(self):
        self.open()
        self.task["attempts"].append({"number": 2, "nonce": NONCE})
        self.tasks.open_ledger_mode(self.task, self.task["attempts"][-1],
                                    self.argparse.Namespace(ledger_mode="work", machine=None),
                                    issue=self.issuer(time.time() + 3600))
        self.tasks.settle_ledger_credentials(self.task)
        self.assertEqual(self.task["attempts"][0]["ledger"]["creds_removed"], True)
        self.assertNotIn("creds_removed_at", self.task["attempts"][1]["ledger"])
        self.assertFalse((self.state / "creds" / f"{TASK}.1.json").exists())
        self.assertTrue((self.state / "creds" / f"{TASK}.2.json").exists())

    def test_a_failed_removal_is_reported_and_retried(self):
        self.open()
        self.task["state"] = "retry"
        with mock.patch.object(aws_creds, "remove_attempt_credentials", side_effect=PermissionError("denied")):
            self.tasks.settle_ledger_credentials(self.task)
        ledger = self.task["attempts"][-1]["ledger"]
        self.assertEqual(ledger["creds_error"], "PermissionError: denied")
        self.assertNotIn("creds_removed_at", ledger)
        self.tasks.settle_ledger_credentials(self.task)
        self.assertFalse((self.state / "creds" / f"{TASK}.1.json").exists())
        self.assertNotIn("creds_error", ledger)

    def test_the_retry_command_deletes_the_file_through_the_cli(self):
        script = SCRIPTS / "tasks.py"
        self.open()
        task_dir = self.tasks_root / TASK
        record = {"id": TASK, "state": "running", "owner": OWNER, "topic": "t", "cwd": "/tmp", "scope": "s",
                  "acceptance": ["a"], "max_attempts": 3, "history": [], "attempts": [self.task["attempts"][-1]]}
        record["attempts"][-1].update(kind="claude", model="m", pane="w2:p2", created_at="2026-12-12T00:00:00+00:00")
        (task_dir / "task.json").write_text(json.dumps(record))
        env = dict(os.environ)
        done = subprocess.run([sys.executable, str(script), "update", TASK, "--state", "retry", "--note", "n",
                               "--evidence", "e"], env=env, text=True, capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["task"]["attempts"][-1]["ledger"]["creds_removed"], True)
        self.assertFalse((self.state / "creds" / f"{TASK}.1.json").exists())

    def test_watch_renews_a_live_work_mode_attempt_when_it_is_due(self):
        clock = [time.time()]
        self.open(expires=clock[0] + 3600)
        item = self.watch.live_item(self.task, TASK)
        self.assertEqual(item["ledger_state"], str(self.state))
        retry = {}
        renew = lambda: self.watch.renew_ledger_credentials([item], retry, now=lambda: clock[0],
                                                            issue=self.issuer(clock[0] + 3600))
        self.assertEqual(renew(), {(TASK, 1): "fresh"})                      # 60 min left
        clock[0] += 44 * 60
        self.assertEqual(renew(), {(TASK, 1): "fresh"})                      # 16 min left
        clock[0] += 2 * 60
        outcome = renew()[(TASK, 1)]                                         # 14 min left: renewed
        self.assertAlmostEqual(outcome, clock[0] + 3600, delta=1)
        self.assertEqual(len(self.calls), 2)
        reader = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        self.assertAlmostEqual(reader.expires(), clock[0] + 3600, delta=1)

    def test_watch_reissues_a_dangling_credential_link(self):
        self.open()
        item = self.watch.live_item(self.task, TASK)
        creds = self.state / "creds" / f"{TASK}.1.json"
        creds.unlink()
        creds.symlink_to(self.base / "gone.json")
        outcome = self.watch.renew_ledger_credentials([item], {}, issue=self.issuer(time.time() + 3600))[(TASK, 1)]
        self.assertIsInstance(outcome, float)
        self.assertTrue(stat.S_ISREG(os.lstat(creds).st_mode))

    def test_watch_reissues_an_unreadable_credential_file(self):
        self.open()
        item = self.watch.live_item(self.task, TASK)
        (self.state / "creds" / f"{TASK}.1.json").write_text("not json")
        with mock.patch.dict(os.environ, {client.STATE_ENV: str(self.base / "another-state")}):  # the record wins
            outcome = self.watch.renew_ledger_credentials([item], {}, issue=self.issuer(time.time() + 3600))[(TASK, 1)]
        self.assertIsInstance(outcome, float)
        self.assertEqual(aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1).expires(),
                         outcome)

    def test_the_watch_loop_renews_before_it_waits(self):
        record = {"id": TASK, "state": "running", "owner": OWNER, "attempts": [
            {"number": 1, "nonce": NONCE, "route": "agent"}]}
        self.task = record
        self.open(expires=time.time() + 60)
        (self.tasks_root / TASK / "task.json").write_text(json.dumps(record))
        args = self.argparse.Namespace(owner=OWNER, max_seconds=0.2, interval=0.1)
        with mock.patch.object(aws_creds, "issue_attempt_credentials", self.issuer(time.time() + 3600)), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(self.watch.wait(args), 0)
        self.assertIn("wake: heartbeat", out.getvalue())
        self.assertEqual(len(self.calls), 2)                                   # worker-open, then the renewal
        reader = aws_creds.AttemptCredentials(self.state / "creds" / f"{TASK}.1.json", TASK, 1)
        self.assertGreater(reader.expires(), time.time() + 3000)

    def test_watch_skips_files_mode_removed_and_failing_renewals(self):
        files_task = {"id": OTHER_TASK, "state": "running", "attempts": [{"number": 1}]}
        files_item = self.watch.live_item(files_task, OTHER_TASK)
        self.assertIsNone(files_item["ledger_state"])
        with mock.patch.object(self.watch, "ledger_cosl", side_effect=AssertionError("files mode loads no cosl")):
            self.assertEqual(self.watch.renew_ledger_credentials([files_item], {}), {})
        self.open(expires=time.time() + 60)
        item = self.watch.live_item(self.task, TASK)
        self.tasks.remove_ledger_credentials(self.task, self.task["attempts"][-1])
        self.assertIsNone(self.watch.live_item(self.task, TASK)["ledger_state"])
        relative = {"id": TASK, "state": "running", "attempts": [{"number": 1, "ledger": {"state": "rel"}}]}
        self.assertIsNone(self.watch.live_item(relative, TASK)["ledger_state"])
        self.assertEqual(self.watch.renew_ledger_credentials([item], {}, issue=self.issuer(time.time() + 3600)),
                         {(TASK, 1): "absent"})                              # a removed file is not reissued
        self.open(expires=time.time() + 60)
        retry, clock = {}, [time.time()]

        def broken(*_args, **_kwargs):
            raise aws_creds.CredentialError("credentials_expired", "base profile expired")
        with mock.patch("sys.stderr", io.StringIO()) as err:
            first = self.watch.renew_ledger_credentials([item], retry, now=lambda: clock[0], issue=broken)
            second = self.watch.renew_ledger_credentials([item], retry, now=lambda: clock[0], issue=broken)
        self.assertEqual((first, second), ({(TASK, 1): "failed"}, {}))
        self.assertIn("CredentialError", err.getvalue())
        self.assertNotIn(SECRET_KEY, err.getvalue())
        clock[0] += 61                                                         # RENEW_RETRY is 60 s
        self.assertIsInstance(self.watch.renew_ledger_credentials([item], retry, now=lambda: clock[0],
                                                                  issue=self.issuer(clock[0] + 3600))[(TASK, 1)],
                              float)


class AttemptCredentialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.config = {"source_profile": "p", "region": REGION, "roles": ROLES}

    def test_the_session_name_and_path_follow_design_9_4(self):
        self.assertEqual(aws_creds.attempt_session_name(TASK, 12), f"w.{TASK}.12")
        self.assertEqual(len(aws_creds.attempt_session_name(TASK, 9999)), 23)
        for task_id, attempt in (("A1B2C3D4E5F60718", 1), (TASK, 0), (TASK, "1"), ("../x", 1), (TASK, 10000)):
            with self.subTest(task_id=task_id, attempt=attempt):
                with self.assertRaises(aws_creds.CredentialError):
                    aws_creds.attempt_creds_path(self.state, task_id, attempt)
        self.assertEqual(aws_creds.attempt_creds_path(self.state, TASK, 3), self.state / "creds" / f"{TASK}.3.json")

    def test_issue_writes_a_private_file_the_worker_reads(self):
        base, assume, calls = fake_session(time.time() + 3600)
        path, expires = aws_creds.issue_attempt_credentials(self.config, TASK, 1, state=self.state, base=base,
                                                            assume=assume)
        self.assertEqual(calls, [("base", "p"), ("assume", ROLES["worker"], f"w.{TASK}.1", REGION)])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        reader = aws_creds.AttemptCredentials(path, TASK, 1)
        self.assertEqual(reader.credentials().secret_key, SECRET_KEY)
        self.assertEqual(reader.expires(), expires)
        self.assertTrue(aws_creds.remove_attempt_credentials(self.state, TASK, 1))
        self.assertFalse(aws_creds.remove_attempt_credentials(self.state, TASK, 1))

    def test_issue_needs_the_worker_role(self):
        for config in ({**self.config, "roles": {"worker": ROLES["controller"]}}, {**self.config, "region": ""}):
            with self.assertRaises(aws_creds.CredentialError) as raised:
                aws_creds.issue_attempt_credentials(config, TASK, 1, state=self.state,
                                                    base=lambda *_a, **_k: self.fail("no AWS call"))
            self.assertEqual(raised.exception.kind, "unconfigured")

    def test_the_reader_refuses_what_it_must_not_use(self):
        base, assume, _ = fake_session(time.time() + 3600)
        path, _ = aws_creds.issue_attempt_credentials(self.config, TASK, 1, state=self.state, base=base, assume=assume)
        cases = {"another session": (aws_creds.AttemptCredentials(path, TASK, 2), "unconfigured"),
                 "missing": (aws_creds.AttemptCredentials(self.state / "none.json", TASK, 1), "credentials_expired"),
                 "expired": (aws_creds.AttemptCredentials(path, TASK, 1, now=lambda: time.time() + 3590),
                             "credentials_expired")}
        for name, (reader, kind) in cases.items():
            with self.subTest(name):
                with self.assertRaises(aws_creds.CredentialError) as raised:
                    reader.credentials()
                self.assertEqual(raised.exception.kind, kind)
                self.assertNotIn(SECRET_KEY, str(raised.exception))
        path.chmod(0o640)
        with self.assertRaises(aws_creds.CredentialError) as raised:
            aws_creds.AttemptCredentials(path, TASK, 1).credentials()
        self.assertEqual(raised.exception.kind, "unconfigured")
        link = self.state / "link.json"
        path.chmod(0o600)
        link.symlink_to(path)
        with self.assertRaises(aws_creds.CredentialError):
            aws_creds.AttemptCredentials(link, TASK, 1).credentials()


class WorkConfigTests(unittest.TestCase):
    CONFIG = {"schema": 1, "boundary": "personal", "backend": "dual", "region": REGION, "urls": URLS,
              "roles": ROLES, "source_profile": "pve-bootstrap-ssm", "session_name": "lab-dev"}

    def test_the_deployed_shape_passes(self):
        self.assertIs(cosl.work_config(self.CONFIG, host="lab-dev"), self.CONFIG)

    def test_refusals_before_any_credential_is_read(self):
        cases = {"work boundary": ({**self.CONFIG, "boundary": "work"}, "lab-dev"),
                 "work host": (self.CONFIG, "ab12cd34ef"),
                 "no work URL": ({**self.CONFIG, "urls": {k: v for k, v in URLS.items() if k != "work"}}, "lab-dev"),
                 "foreign URL": ({**self.CONFIG, "urls": {**URLS, "work": "https://example.com/"}}, "lab-dev"),
                 "controller as worker": ({**self.CONFIG, "roles": {**ROLES, "worker": ROLES["controller"]}},
                                          "lab-dev")}
        for name, (config, host) in cases.items():
            with self.subTest(name):
                with self.assertRaises(model.Unavailable) as raised:
                    cosl.work_config(config, host=host)
                self.assertEqual(raised.exception.kind, "unconfigured")

    def test_inproc_needs_the_test_config_variable(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(client.CONFIG_ENV, None)
            with self.assertRaises(model.Unavailable):
                cosl.work_config({"transport": "inproc"})


def fixture_cli(argv):
    """The hook shell tests' fixture (no unittest run):
      --fixture <base> <task> 1 <task-root>: inproc config <base>/config.json over <base>/ledger.sqlite3,
          a live attempt 1 of <task> with nonce NONCE, its credential file under <base>/state, and
          <task-root>/<task>/task.json naming the nonce. Prints the config path.
      --facts <config> <task> <attempt>: the facts the read function returns, as JSON."""
    if argv[0] == "--facts":
        os.environ[client.CONFIG_ENV] = argv[1]
        remote = client.open_inproc(json.loads(Path(argv[1]).read_text()))
        print(json.dumps(remote.call("read", "facts", task_id=argv[2], attempt=int(argv[3])), sort_keys=True))
        return 0
    base, task_id, attempt, task_root = Path(argv[1]), argv[2], int(argv[3]), Path(argv[4])
    if attempt != 1:
        raise SystemExit("the fixture opens attempt 1 only")
    config = {"schema": 1, "boundary": "personal", "backend": "dual", "region": REGION, "urls": URLS, "roles": ROLES,
              "source_profile": "test", "session_name": "lab-dev", "transport": "inproc",
              "inproc_store": str(base / "ledger.sqlite3")}
    path = base / "config.json"
    path.write_text(json.dumps(config))
    os.environ[client.CONFIG_ENV] = str(path)
    remote = client.open_inproc(config)
    epoch = remote.claim_lease(OWNER)

    def submit(kind, **payload):
        return remote.submit({"type": kind, "task_id": task_id, "request_id": "req-" + uuid.uuid4().hex[:12],
                              "actor": OWNER, "lease_epoch": epoch, "payload": payload})
    submit("new", topic="t", cwd="/tmp", scope="s", acceptance=["a"], fresh_worker=True)
    submit("attempt", reason="go", nonce=NONCE)
    submit("bind", pane="w2:p2")
    attempts = [{"number": 1, "nonce": NONCE}]
    (task_root / task_id).mkdir(parents=True, exist_ok=True)
    (task_root / task_id / "task.json").write_text(json.dumps({"id": task_id, "attempts": attempts}))
    base_fn, assume, _ = fake_session(time.time() + 3600)
    aws_creds.issue_attempt_credentials(config, task_id, attempt, state=base / "state", base=base_fn, assume=assume)
    print(path)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--fixture", "--facts"):
        sys.exit(fixture_cli(sys.argv[1:]))
    unittest.main()

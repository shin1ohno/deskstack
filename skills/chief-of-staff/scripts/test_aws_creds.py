"""aws_creds.py on its own: the split keeps the credential contract, adds call timeouts, and the Lambda bundle
(which vendors ledger_import.py but not aws_creds.py) still imports and answers without it."""

import io
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_creds  # noqa: E402
import ledger_import  # noqa: E402
import sigv4  # noqa: E402

ROLE = "arn:aws:iam::123456789012:role/cos-ledger-controller"
BASE = sigv4.Credentials("base-access-key-1", "base-secret")
ASSUMED = b"""<AssumeRoleResponse xmlns="https://sts.sample.example/doc/2011-06-15/"><AssumeRoleResult>
<Credentials><AccessKeyId>role-access-key-1</AccessKeyId><SecretAccessKey>role-secret</SecretAccessKey>
<SessionToken>role-token</SessionToken><Expiration>2026-12-10T03:00:00Z</Expiration></Credentials>
</AssumeRoleResult></AssumeRoleResponse>"""
EXPIRES = 1796871600.0


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class SplitTests(unittest.TestCase):
    def test_ledger_import_names_are_the_aws_creds_objects(self):
        for name in ("CredentialError", "Session", "RoleSession", "base_credentials", "assume_role",
                     "STS_VERSION", "REFRESH_MARGIN", "SESSION_SECONDS"):
            self.assertIs(getattr(ledger_import, name), getattr(aws_creds, name), name)
        with self.assertRaises(AttributeError):
            ledger_import.no_such_name

    def test_the_lambda_bundle_imports_ledger_import_without_aws_creds(self):
        # The six files home-monitor vendors (lambda_handler's docstring); aws_creds.py is not one of them.
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            for name in ("lambda_handler.py", "ledger_model.py", "ledger_core.py", "item_store.py", "sigv4.py",
                         "ledger_import.py"):
                shutil.copy(HERE / name, bundle / name)
            probe = (
                "import sys; sys.path.insert(0, sys.argv[2])\n"
                "import json, ledger_import, item_store\n"
                "assert 'aws_creds' not in sys.modules\n"
                "store = item_store.SqliteItemStore(sys.argv[1])\n"
                "event = {'version': '2.0', 'body': json.dumps({'type': 'import', 'items': "
                "[{'pk': 'J#2026-12-10', 'sk': 'L#000001', 'text': 'x'}]}), 'requestContext': {'http': "
                "{'method': 'POST'}, 'authorizer': {'iam': {'userArn': "
                "'arn:aws:sts::123456789012:assumed-role/cos-ledger-controller/lab-dev'}}}}\n"
                "answer = ledger_import.function_url_event(store, event)\n"
                "print(answer['statusCode'], json.loads(answer['body'])['results'][0]['status'],"
                " 'aws_creds' in sys.modules)\n")
            done = subprocess.run([sys.executable, "-I", "-c", probe, str(bundle / "t.sqlite3"), str(bundle)], cwd=bundle,
                                  capture_output=True, text=True, timeout=60,
                                  env={"PYTHONPATH": str(bundle), "PATH": "/usr/bin:/bin"})
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "200 added False"), done.stderr)

    def test_the_remote_main_reports_a_credential_error_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({
                "schema": 1, "boundary": "personal", "backend": "files", "region": "ap-northeast-1",
                "urls": {"control": "https://" + "a" * 32 + ".lambda-url.ap-northeast-1.on.aws/"},
                "roles": {"controller": ROLE}, "source_profile": "no-such-profile-for-tests",
                "session_name": "lab-dev"}))
            task = Path(directory) / "ledger" / "0123456789abcdef"
            task.mkdir(parents=True)
            (task / "task.json").write_text(json.dumps({
                "id": "0123456789abcdef", "owner": "o", "topic": "t", "state": "cancelled", "attempts": [],
                "history": [], "created_at": "2026-12-10T00:00:00+00:00", "report_pending": False}, indent=2) + "\n")
            overlay = Path(directory) / ".config" / "deskstack" / "work-hosts.json"   # this host is personal
            overlay.parent.mkdir(parents=True)
            overlay.write_text(json.dumps({"schema": 1, "work_hosts": []}))
            done = subprocess.run(
                [sys.executable, str(HERE / "ledger_import.py"), "--from", str(Path(directory) / "ledger"),
                 "--to", "remote:" + str(config), "--max-requests", "1"],
                capture_output=True, text=True, timeout=60,
                env={"PATH": str(Path(directory)), "HOME": directory, "COS_LEDGER_STATE": str(Path(directory) / "s")})
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertEqual(json.loads(done.stderr)["error"], "CredentialError")
            self.assertNotIn("Traceback", done.stderr)


class TimeoutTests(unittest.TestCase):
    def test_base_credentials_passes_its_timeout_to_the_cli(self):
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"AccessKeyId": "AKIDX", "SecretAccessKey": "s"}), "")
        aws_creds.base_credentials("p", run=run)
        self.assertEqual(seen["timeout"], 60)
        aws_creds.base_credentials("p", run=run, timeout=1.5)
        self.assertEqual(seen["timeout"], 1.5)

    def test_a_cli_that_runs_past_its_timeout_is_a_network_error(self):
        def run(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        with self.assertRaises(aws_creds.CredentialError) as caught:
            aws_creds.base_credentials("p", run=run, timeout=0.5)
        self.assertEqual(caught.exception.kind, "network")

    def test_assume_role_passes_its_timeout_to_the_opener(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(timeout)
            return Reply(ASSUMED)
        aws_creds.assume_role(BASE, ROLE, "lab-dev", region="ap-northeast-1", opener=opener)
        aws_creds.assume_role(BASE, ROLE, "lab-dev", region="ap-northeast-1", opener=opener, timeout=0.7)
        self.assertEqual(seen, [15, 0.7])

    def test_an_unreachable_sts_is_a_network_error(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError("timed out")
        with self.assertRaises(aws_creds.CredentialError) as caught:
            aws_creds.assume_role(BASE, ROLE, "lab-dev", region="ap-northeast-1", opener=opener, timeout=0.1)
        self.assertEqual(caught.exception.kind, "network")


class RoleSessionTimeoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name) / "state" / "creds" / "controller.json"
        self.calls = []

    def session(self):
        def base(profile, **kwargs):
            self.calls.append(("base", kwargs))
            return BASE

        def assume(base_credentials, role, name, region, **kwargs):
            self.calls.append(("assume", kwargs))
            return aws_creds.Session(sigv4.Credentials("role-key", "s", "t"), EXPIRES)
        return aws_creds.RoleSession("p", ROLE, "lab-dev", region="ap-northeast-1", cache_path=self.cache,
                                     base=base, assume=assume, now=lambda: EXPIRES - 3000)

    def test_a_refresh_is_bounded_by_the_callers_timeout(self):
        self.session().credentials(timeout=1.25)
        self.assertEqual(self.calls, [("base", {"timeout": 1.25}), ("assume", {"timeout": 1.25})])

    def test_without_a_timeout_the_callables_keep_their_own_defaults(self):
        self.session().credentials()
        self.assertEqual(self.calls, [("base", {}), ("assume", {})])

    def test_refresh_takes_a_new_session_even_when_the_cache_is_fresh(self):
        self.session().credentials(timeout=1)
        self.calls.clear()
        self.session().refresh(timeout=2.5)
        self.assertEqual(self.calls, [("base", {"timeout": 2.5}), ("assume", {"timeout": 2.5})])
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)

    def test_a_cached_session_needs_no_call_and_stays_private(self):
        first = self.session().credentials(timeout=1)
        self.calls.clear()
        self.assertEqual(self.session().credentials(timeout=1), first)
        self.assertEqual(self.calls, [])
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertNotIn(b"base-secret", self.cache.read_bytes())


if __name__ == "__main__":
    unittest.main()

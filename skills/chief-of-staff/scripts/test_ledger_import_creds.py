"""ledger_import credentials: base credentials from the AWS CLI, AssumeRole over the STS query API, and the 0600 cache."""

import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ledger_import as creds  # noqa: E402  (its credential section)
import sigv4  # noqa: E402

ROLE = "arn:aws:iam::123456789012:role/cos-ledger-controller"
BASE = sigv4.Credentials("base-access-key-1", "base-secret")
ASSUMED = """<AssumeRoleResponse xmlns="https://sts.sample.example/doc/2011-06-15/"><AssumeRoleResult>
<Credentials><AccessKeyId>role-access-key-1</AccessKeyId><SecretAccessKey>role-secret</SecretAccessKey>
<SessionToken>role-token</SessionToken><Expiration>2026-12-10T03:00:00Z</Expiration></Credentials>
</AssumeRoleResult></AssumeRoleResponse>"""
DENIED = """<ErrorResponse xmlns="https://sts.sample.example/doc/2011-06-15/"><Error><Type>Sender</Type>
<Code>AccessDenied</Code><Message>not authorized</Message></Error></ErrorResponse>"""
EXPIRES = 1796871600.0  # 2026-12-10T03:00:00Z


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class Sts:
    def __init__(self, status=200, body=ASSUMED):
        self.status, self.body, self.requests = status, body, []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "x", {}, io.BytesIO(self.body.encode()))
        return Reply(self.body.encode())


class AssumeRoleTests(unittest.TestCase):
    def test_assume_role_sends_a_signed_request_and_returns_the_session(self):
        sts = Sts()
        session = creds.assume_role(BASE, ROLE, "lab-dev", region="ap-northeast-1", opener=sts)
        self.assertEqual(session.credentials, sigv4.Credentials("role-access-key-1", "role-secret", "role-token"))
        self.assertEqual(session.expires, EXPIRES)
        request = sts.requests[0]
        self.assertEqual(request.full_url, "https:" "//sts.ap-northeast-1.amazonaws.com/")
        form = parse_qs(request.data.decode())
        self.assertEqual((form["Action"], form["RoleArn"], form["RoleSessionName"], form["DurationSeconds"]),
                         (["AssumeRole"], [ROLE], ["lab-dev"], ["3600"]))
        self.assertIn("Credential=base-access-key-1/", request.get_header("Authorization"))
        self.assertIn("/sts/aws4_request", request.get_header("Authorization"))

    def test_a_refused_session_name_is_denied_and_the_error_names_no_secret(self):
        with self.assertRaises(creds.CredentialError) as caught:
            creds.assume_role(BASE, ROLE, "import.lab-dev", region="ap-northeast-1", opener=Sts(403, DENIED))
        self.assertEqual(caught.exception.kind, "denied")
        self.assertIn("AccessDenied", str(caught.exception))
        self.assertNotIn("base-secret", str(caught.exception))

    def test_an_expired_base_credential_is_credentials_expired(self):
        expired = DENIED.replace("AccessDenied", "ExpiredToken")
        with self.assertRaises(creds.CredentialError) as caught:
            creds.assume_role(BASE, ROLE, "lab-dev", region="ap-northeast-1", opener=Sts(403, expired))
        self.assertEqual(caught.exception.kind, "credentials_expired")


class BaseCredentialTests(unittest.TestCase):
    def run_with(self, returncode, stdout="", stderr=""):
        calls = []

        def run(argv, **_kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)
        return run, calls

    def test_the_cli_export_is_parsed(self):
        run, calls = self.run_with(0, json.dumps({"Version": 1, "AccessKeyId": "AKIDX", "SecretAccessKey": "s"}))
        self.assertEqual(creds.base_credentials("pve-bootstrap-ssm", run=run), sigv4.Credentials("AKIDX", "s"))
        self.assertEqual(calls[0], ["aws", "configure", "export-credentials", "--profile", "pve-bootstrap-ssm",
                                    "--format", "process"])

    def test_an_expired_login_session_says_so_without_echoing_the_cli(self):
        run, _calls = self.run_with(255, stderr="Your session has expired. Please run aws login. secret-ish")
        with self.assertRaises(creds.CredentialError) as caught:
            creds.base_credentials("default", run=run)
        self.assertEqual(caught.exception.kind, "credentials_expired")
        self.assertNotIn("secret-ish", str(caught.exception))


class RoleSessionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name) / "state" / "creds" / "import.json"
        self.now = EXPIRES - 3000
        self.assumed = 0

    def session(self):
        def assume(base, role, name, region):
            self.assumed += 1
            return creds.Session(sigv4.Credentials(f"role-key-{self.assumed}", "s", "t"), EXPIRES)
        return creds.RoleSession("p", ROLE, "lab-dev", region="ap-northeast-1", cache_path=self.cache,
                                     base=lambda profile: BASE, assume=assume, now=lambda: self.now)

    def test_the_cache_is_private_and_reused_by_a_new_process_until_five_minutes_before_expiry(self):
        first = self.session().credentials()
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.cache.parent.stat().st_mode), 0o700)
        self.assertEqual(self.session().credentials(), first)
        self.assertEqual(self.assumed, 1)
        self.now = EXPIRES - 299
        self.assertEqual(self.session().credentials().access_key, "role-key-2")

    def test_a_cache_for_another_role_is_not_used(self):
        self.session().credentials()
        other = creds.RoleSession("p", ROLE.replace("controller", "reader"), "lab-dev", region="ap-northeast-1",
                                      cache_path=self.cache, base=lambda profile: BASE,
                                      assume=lambda *a, **k: creds.Session(sigv4.Credentials("reader-key", "s"), EXPIRES),
                                      now=lambda: self.now)
        self.assertEqual(other.credentials().access_key, "reader-key")


if __name__ == "__main__":
    unittest.main()

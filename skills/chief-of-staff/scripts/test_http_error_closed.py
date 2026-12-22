"""What the ledger clients open, they close: the body of an HTTP error, and the store of an in-process service.

Python 3.14 reports an HTTPError that is collected with its body open ("Implicitly cleaning up"), Python 3.13 a SQLite
connection. The report is a ResourceWarning on stderr at whatever line the collector runs, so it ends up in the output
of an unrelated command. Each case drives one client into the error or drops the client, and asserts that the resource
is closed and that its collection reports nothing. ControlTests shows that the observation sees one left open.
"""

import contextlib
import gc
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import warnings

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_creds  # noqa: E402
import item_store  # noqa: E402
import ledger_client  # noqa: E402
import ledger_import  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store  # noqa: E402
import sigv4  # noqa: E402

_LOADER = importlib.machinery.SourceFileLoader("cosl", str(HERE / "cosl"))
cosl = importlib.util.module_from_spec(importlib.util.spec_from_loader("cosl", _LOADER))
_LOADER.exec_module(cosl)

KEYS = sigv4.Credentials("AKIDTEST", "test-secret", "test-token")
URLS = {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::123456789012:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
CONFIG = {"schema": 1, "boundary": "personal", "backend": "dual", "region": "ap-northeast-1", "urls": URLS,
          "roles": ROLES, "source_profile": "test", "session_name": "lab-dev"}
TASK = "0123456789abcdef"


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class FixedCredentials:
    def credentials(self, timeout=None):
        return KEYS


class Refusing:
    """An opener that answers every request with an HTTP error and keeps the errors it raised."""

    def __init__(self, status, body=b"{}"):
        self.status, self.body, self.raised = status, body, []

    def __call__(self, request, timeout=None):
        self.raised.append(urllib.error.HTTPError(request.full_url, self.status, "x", {}, io.BytesIO(self.body)))
        raise self.raised[-1]


@contextlib.contextmanager
def reported():
    """The ResourceWarnings of the block and of a full collection after it, as errors. One raised in a finalizer
    cannot propagate: Python hands it to sys.unraisablehook."""
    found = []
    gc.collect()   # what an earlier case left is not this block's
    with warnings.catch_warnings(), mock.patch.object(sys, "unraisablehook", lambda info: found.append(info.exc_value)):
        warnings.simplefilter("error", ResourceWarning)
        yield found
        gc.collect()
    found[:] = [str(error) for error in found if isinstance(error, ResourceWarning)]


class HTTPErrorTests(unittest.TestCase):
    def check(self, opener, expected, call, requests=1):
        """call() ends in expected, every error body the opener gave is closed, and no collection reports one."""
        with reported() as found:
            with self.assertRaises(expected):
                call()
            self.assertEqual([error.fp.closed for error in opener.raised], [True] * requests)
            opener.raised.clear()
        self.assertEqual(found, [])

    def test_a_ledger_call(self):
        for status, body, expected in ((409, b'{"error": "conflict"}', model.Conflict),
                                       (422, b'{"error": "rejected"}', model.Rejected),
                                       (503, b'{"error": "unavailable", "kind": "network"}', model.Unavailable),
                                       (502, b"<html>not JSON</html>", model.Unavailable)):
            with self.subTest(status=status):
                opener = Refusing(status, body)
                remote = ledger_client.RemoteLedger(CONFIG, FixedCredentials(), opener=opener)
                self.check(opener, expected, lambda: remote.call("read", "head", task_id=TASK))

    def test_a_blob_transfer(self):
        for method, status, expected in (("GET", 404, ledger_store.BlobMissing), ("PUT", 400, ledger_store.BlobError),
                                         ("GET", 503, model.Unavailable)):
            with self.subTest(method=method, status=status):
                opener = Refusing(status)
                blobs = ledger_client.RemoteBlobStore(None, None, transfer=opener, limit=1024)
                request = urllib.request.Request("https://bucket.example/key", method=method)
                self.check(opener, expected, lambda: blobs._send(request))

    def test_a_dynamodb_call(self):
        for kind, expected in (("ConditionalCheckFailedException", item_store.Cancelled),
                               ("ThrottlingException", model.Unavailable), ("ValidationException", model.Rejected)):
            with self.subTest(kind=kind):
                opener = Refusing(400, json.dumps({"__type": "com.amazonaws.dynamodb#" + kind}).encode())
                table = item_store.DynamoItemStore("ledger", endpoint="http://127.0.0.1:1", region="ap-northeast-1")
                with mock.patch.object(urllib.request, "urlopen", opener):
                    self.check(opener, expected, lambda: table.get("T#1", "HEAD"))

    def test_an_import_request_and_its_retries(self):
        for status, body, expected, requests in ((403, b"{}", ledger_import.Forbidden, 1),
                                                 (422, b"not JSON", model.Rejected, 1),
                                                 (503, b"{}", model.Unavailable, ledger_import.RETRIES + 1)):
            with self.subTest(status=status):
                opener = Refusing(status, body)
                sink = ledger_import.RemoteSink(URLS["control"], FixedCredentials(), region="ap-northeast-1",
                                                opener=opener, sleep=lambda _seconds: None)
                self.check(opener, expected, lambda: sink._post({"type": "import", "items": []}), requests)

    def test_assuming_a_role(self):
        for code in (b"ExpiredToken", b"AccessDenied"):
            with self.subTest(code=code):
                opener = Refusing(403, b"<R><Error><Code>" + code + b"</Code></Error></R>")
                self.check(opener, aws_creds.CredentialError, lambda: aws_creds.assume_role(
                    KEYS, ROLES["controller"], "lab-dev", region="ap-northeast-1", opener=opener))


class InprocStoreTests(unittest.TestCase):
    """The in-process service is the client's own: its store closes with the client, not when the collector finds it."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.base.chmod(0o700)
        self.config = {**CONFIG, "transport": "inproc", "inproc_store": str(self.base / "service.sqlite3")}
        patch = mock.patch.dict(os.environ, {ledger_client.CONFIG_ENV: str(self.base / "config.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def check(self, remote, call):
        """remote: a list of the only reference to the client, so that this method can drop it."""
        with reported() as found:
            connection = remote[0].store.connection
            call(remote[0])   # the store is open while the client is there
            self.assertEqual(connection.execute("SELECT 1").fetchone(), (1,))
            remote.clear()
            gc.collect()
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            del connection
        self.assertEqual(found, [])

    def test_the_controllers_client(self):
        def call(remote):
            with self.assertRaises(model.Rejected):
                remote.call("read", "no-such-op")
        self.check([ledger_client.open_inproc(self.config)], call)

    def test_a_workers_client(self):
        path = self.base / "creds.json"
        path.write_text(json.dumps({"access_key": KEYS.access_key, "secret_key": KEYS.secret_key,
                                    "session_token": KEYS.session_token, "session": f"w.{TASK}.1",
                                    "expires": time.time() + 3600}))
        credentials = FixedCredentials()
        credentials.path = path

        def call(remote):
            with self.assertRaises(model.Rejected):
                remote.call("work", "no-such-op")
        self.check([cosl.open_inproc_work(self.config, credentials)], call)


class ControlTests(unittest.TestCase):
    """The observation of the other cases sees a resource that is left open."""

    @unittest.skipIf(sys.version_info < (3, 14), "Python 3.14 is the first to report an open HTTPError")
    def test_an_http_error_left_open_is_reported(self):
        with reported() as found:
            with contextlib.suppress(urllib.error.HTTPError):
                Refusing(500)(urllib.request.Request("https://ledger.example/"))
        self.assertEqual(found, ["Implicitly cleaning up <HTTPError 500: 'x'>"])

    @unittest.skipIf(sys.version_info < (3, 13), "Python 3.13 is the first to report an open connection")
    def test_a_connection_left_open_is_reported(self):
        with reported() as found:
            sqlite3.connect(":memory:")
        self.assertEqual([text.split(" <")[0] for text in found], ["unclosed database in"])


if __name__ == "__main__":
    unittest.main()

"""SqliteItemStore specifics (BEGIN IMMEDIATE, file modes, busy) and the stdlib SigV4 signer."""

from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sigv4  # noqa: E402
from item_store import (Absent, All, Cancelled, DynamoItemStore, Eq, In, Lt, Present, Put,  # noqa: E402
                        SqliteItemStore, Update, evaluate)
from ledger_model import Unavailable  # noqa: E402


class SqliteWriterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state" / "ledger.sqlite3"

    def test_two_writers_checking_the_same_condition_cannot_both_commit(self):
        """BEGIN IMMEDIATE: a second writer waits for the first commit and then sees its row."""
        first = SqliteItemStore(self.path, busy_timeout_ms=5000)
        second = SqliteItemStore(self.path, busy_timeout_ms=5000)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        outcome = {}

        def rival():
            try:
                second.transact([Put({"pk": "K", "sk": "x", "by": "second"}, Absent())])
                outcome["second"] = "committed"
            except Cancelled:
                outcome["second"] = "cancelled"
            except Unavailable as error:
                outcome["second"] = "unavailable:" + error.kind

        thread = threading.Thread(target=rival)

        def start_rival_while_holding_the_lock():
            thread.start()
            time.sleep(0.5)

        first.after_conditions = start_rival_while_holding_the_lock
        first.transact([Put({"pk": "K", "sk": "x", "by": "first"}, Absent())])
        thread.join(10)
        self.assertEqual(outcome, {"second": "cancelled"})
        self.assertEqual(first.get("K", "x")["by"], "first")

    def test_busy_beyond_the_timeout_is_unavailable_busy(self):
        first = SqliteItemStore(self.path)
        second = SqliteItemStore(self.path, busy_timeout_ms=100)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        caught = []

        def hold():
            try:
                second.transact([Put({"pk": "K", "sk": "y"}, Absent())])
            except Unavailable as error:
                caught.append(error.kind)

        def run_blocked_writer():
            thread = threading.Thread(target=hold)
            thread.start()
            thread.join(5)

        first.after_conditions = run_blocked_writer
        first.transact([Put({"pk": "K", "sk": "x"}, Absent())])
        self.assertEqual(caught, ["busy"])

    def test_database_is_owner_only_and_refuses_open_parents(self):
        store = SqliteItemStore(self.path)
        store.close()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        shared = Path(self.directory.name) / "shared"
        shared.mkdir(mode=0o755)
        os.chmod(shared, 0o755)
        if Path.home() in shared.parents:
            with self.assertRaises(Unavailable):
                SqliteItemStore(shared / "ledger.sqlite3")

    def test_update_applies_set_and_remove_under_condition(self):
        store = SqliteItemStore(self.path)
        self.addCleanup(store.close)
        store.transact([Put({"pk": "K", "sk": "h", "seq": 1, "live": 1}, Absent())])
        store.transact([Update(("K", "h"), {"seq": 2}, ("live",), Eq("seq", 1))])
        self.assertEqual(store.get("K", "h"), {"pk": "K", "sk": "h", "seq": 2})
        with self.assertRaises(Cancelled):
            store.transact([Update(("K", "h"), {"seq": 3}, (), Eq("seq", 1))])


class PagedTable(DynamoItemStore):
    """DynamoItemStore over canned rows of one partition: answers Query as DynamoDB does, at most Limit rows
    evaluated per page with LastEvaluatedKey when more follow, and keeps every request it receives."""

    def __init__(self, rows, now=1000):
        super().__init__("t", endpoint="http://127.0.0.1:1", clock=lambda: now)
        self.rows, self.requests = rows, []

    def call(self, target, request):
        assert target == "Query", target
        self.requests.append(dict(request))
        after = (request.get("ExclusiveStartKey") or {"sk": {"S": ""}})["sk"]["S"]
        rest = [row for row in self.rows if row["sk"]["S"] > after]
        page = rest[:request.get("Limit", len(rest))]
        answer = {"Items": page}
        if len(page) < len(rest):
            answer["LastEvaluatedKey"] = {"pk": page[-1]["pk"], "sk": page[-1]["sk"]}
        return answer


def rows(count, expired=()):
    return [{"pk": {"S": "P"}, "sk": {"S": f"{n:02d}"}, **({"ttl": {"N": "1"}} if n in expired else {})}
            for n in range(1, count + 1)]


class DynamoQueryTests(unittest.TestCase):
    def test_query_sends_limit_and_pages_past_filtered_rows(self):
        table = PagedTable(rows(40))
        self.assertEqual([item["sk"] for item in table.query("P", limit=2)], ["01", "02"])
        self.assertEqual([request.get("Limit") for request in table.requests], [3])   # one page, n + 1 rows
        table = PagedTable(rows(40, expired=range(2, 9)))
        self.assertEqual([item["sk"] for item in table.query("P", limit=2)], ["01", "09"])
        self.assertEqual([request.get("Limit") for request in table.requests], [3, 3, 3])

    def test_a_query_without_a_limit_reads_every_row_and_sends_none(self):
        table = PagedTable(rows(40))
        self.assertEqual(len(table.query("P")), 40)
        self.assertEqual([("Limit" in request) for request in table.requests], [False])


class ConditionTests(unittest.TestCase):
    def test_condition_language(self):
        item = {"pk": "p", "sk": "s", "v": 2, "state": "a"}
        self.assertTrue(evaluate(Absent(), None))
        self.assertFalse(evaluate(Absent(), item))
        self.assertTrue(evaluate(Absent("x"), item))
        self.assertTrue(evaluate(Present("v"), item))
        self.assertFalse(evaluate(Eq("v", 3), item))
        self.assertTrue(evaluate(In("state", ("a", "b")), item))
        self.assertTrue(evaluate(Lt("v", 3), item))
        self.assertFalse(evaluate(Lt("v", 2), item))
        self.assertTrue(evaluate(Lt("v", 1), None))
        self.assertFalse(evaluate(All((Eq("v", 2), Eq("state", "b"))), item))


class SigV4Tests(unittest.TestCase):
    def test_aws_published_example(self):
        """IAM user guide, "Signature Version 4 signing process" example (GET ListUsers, 2015-08-30)."""
        headers = sigv4.sign(
            "GET", "https:" "//iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
            {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}, b"",
            region="us-east-1", service="iam",
            credentials=sigv4.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"),
            now=datetime(2015, 8, 30, 12, 36, tzinfo=timezone.utc))
        self.assertEqual(headers["Authorization"],
                         "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
                         "SignedHeaders=content-type;host;x-amz-date, "
                         "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")

    def test_session_token_is_signed_and_secret_never_shown(self):
        credentials = sigv4.Credentials("AKIDEXAMPLE", "secret-value", "token-value")
        headers = sigv4.sign("POST", "https://ledger.sample.example/", {}, b"{}",
                             region="ap-northeast-1", service="dynamodb", credentials=credentials)
        self.assertEqual(headers["X-Amz-Security-Token"], "token-value")
        self.assertIn("x-amz-security-token", headers["Authorization"])
        self.assertNotIn("secret-value", repr(credentials))


if __name__ == "__main__":
    unittest.main()

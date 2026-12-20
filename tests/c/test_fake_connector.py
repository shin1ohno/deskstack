"""C1, gate GT10: the fake connector serves fixtures like a live store and hides the answer key."""

import json
import os
import subprocess
import sys
import unittest
from datetime import datetime
from unittest import mock

from tests import REPO_ROOT
from deskstack import connectors
from deskstack.connectors import Query
from deskstack.connectors.fake import FakeConnector

AT_10 = "2027-01-12T10:00:00+09:00"
AT_11 = "2027-01-12T11:00:00+09:00"
AT_13 = "2027-01-12T13:00:00+09:00"


def listed(store, now=AT_10, query=Query(limit=10_000)):
    with mock.patch.dict(os.environ, {"DESKSTACK_NOW": now}):
        os.environ.pop("DESKSTACK_SOURCES", None)
        return connectors.open_connector(store, {"connector": "fake"}).list(query)


class FakeConnectorTest(unittest.TestCase):
    def test_no_record_carries_the_fixture_key(self):
        for store in connectors.STORES:
            rows = listed(store, now="2027-02-01T00:00:00+09:00")
            self.assertTrue(rows, store)
            self.assertFalse([r["id"] for r in rows if "fixture" in r], store)

    def test_get_also_strips_the_fixture_key(self):
        with mock.patch.dict(os.environ, {"DESKSTACK_NOW": AT_10}):
            record = FakeConnector("calendar", {}).get("calendar:release-0113")
        self.assertIsNotNone(record)
        self.assertNotIn("fixture", record)

    def test_the_eleven_oclock_mail_appears_only_at_eleven(self):
        before = [r["id"] for r in listed("mail", now=AT_10)]
        after = [r["id"] for r in listed("mail", now=AT_11)]
        self.assertNotIn("mail:req-aoki-0112", before)
        self.assertIn("mail:req-aoki-0112", after)

    def test_the_thirteen_oclock_meeting_appears_only_at_thirteen(self):
        self.assertNotIn("calendar:incident-0112", [r["id"] for r in listed("calendar", now=AT_10)])
        self.assertIn("calendar:incident-0112", [r["id"] for r in listed("calendar", now=AT_13)])
        with mock.patch.dict(os.environ, {"DESKSTACK_NOW": AT_10}):
            self.assertIsNone(FakeConnector("calendar", {}).get("calendar:incident-0112"))

    def test_output_is_byte_identical_for_the_same_clock(self):
        first = json.dumps(listed("mail", now=AT_13), ensure_ascii=False)
        second = json.dumps(listed("mail", now=AT_13), ensure_ascii=False)
        self.assertEqual(first, second)

    def test_records_come_sorted_by_time_then_id(self):
        rows = listed("chat", now=AT_13)
        keys = [(datetime.fromisoformat(r["at"]), r["id"]) for r in rows]
        self.assertEqual(keys, sorted(keys))

    def test_a_store_removed_by_sources_is_unavailable(self):
        with mock.patch.dict(os.environ, {"DESKSTACK_SOURCES": "mail,linear,docs", "DESKSTACK_NOW": AT_10}):
            with self.assertRaises(connectors.ConnectorUnavailable) as caught:
                FakeConnector("calendar", {})
            self.assertEqual(caught.exception.store, "calendar")
            self.assertTrue(FakeConnector("mail", {}).list(Query()))

    def test_query_filters(self):
        thread = [r["id"] for r in listed("mail", now=AT_13, query=Query(thread_id="t-estimate"))]
        self.assertEqual(thread, ["mail:estimate-0108", "mail:estimate-reply-0108", "mail:price-0112"])
        series = listed("calendar", query=Query(series_id="s-1on1-mori"))
        self.assertEqual({r["data"]["series_id"] for r in series}, {"s-1on1-mori"})
        self.assertEqual(len(series), 3)
        people = listed("calendar", query=Query(person_ids=("p-mori-mayu",)))
        self.assertEqual([r["id"] for r in people], ["calendar:allhands-0113"])
        text = listed("docs", query=Query(text="KITE 仕様"))
        self.assertEqual([r["id"] for r in text], ["docs:kite-spec"])
        until = listed("calendar", query=Query(until=datetime.fromisoformat("2027-01-01T00:00:00+09:00")))
        self.assertTrue(until)
        self.assertTrue(all(r["at"] < "2027-01-01" for r in until))
        since = listed("linear", query=Query(since=datetime.fromisoformat("2027-01-12T00:00:00+09:00")))
        self.assertEqual({r["id"] for r in since}, {"linear:smp-102", "linear:smp-105", "linear:smp-108"})
        self.assertEqual(len(listed("chat", query=Query(limit=3))), 3)

    def test_only_list_and_get_are_public(self):
        public = {n for n in dir(FakeConnector) if not n.startswith("_") and callable(getattr(FakeConnector, n))}
        self.assertEqual(public, {"list", "get"})

    def test_show_command_follows_the_clock(self):
        script = str(REPO_ROOT / "bin" / "deskstack")
        env = {k: v for k, v in os.environ.items() if k not in ("DESKSTACK_SOURCES", "DESKSTACK_FIXTURES")}
        at_13 = subprocess.run([sys.executable, script, "fixtures", "show", "calendar"], capture_output=True,
                               text=True, env={**env, "DESKSTACK_NOW": AT_13})
        at_10 = subprocess.run([sys.executable, script, "fixtures", "show", "calendar", "--now", AT_10],
                               capture_output=True, text=True, env=env)
        self.assertEqual(at_13.returncode, 0, at_13.stderr)
        self.assertIn("calendar:incident-0112", [r["id"] for r in json.loads(at_13.stdout)])
        self.assertNotIn("calendar:incident-0112", [r["id"] for r in json.loads(at_10.stdout)])

    def test_show_refuses_a_time_without_offset(self):
        done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), "fixtures", "show",
                               "calendar", "--now", "2027-01-12T13:00:00"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()

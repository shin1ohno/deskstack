"""GT05: connectors are read-only (store, list, get only). Ingest and the harness connector.

The source answers below are fictional (Sample Co.) and have the shape the
real Calendar, Gmail and Linear connectors returned on 2026-12-23.
"""

import contextlib
import io
import json
import multiprocessing
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT, begin_loop, run_hook
from deskstack import clock, connectors, contracts, digest, notices
from deskstack.commands import ingest
from deskstack.loops import lease
from deskstack.commands import l1 as l1_cmd
from deskstack.connectors import harness
from deskstack.connectors.base import PUBLIC_METHODS, ReadOnlyConnector


class ConnectorGateTest(unittest.TestCase):
    def test_a_write_method_is_refused_at_class_creation(self):
        with self.assertRaises(TypeError):
            class Leaky(ReadOnlyConnector):  # noqa: F841
                def send(self, record):
                    return record

    def test_a_read_only_connector_is_accepted(self):
        class Reader(ReadOnlyConnector):
            store = "mail"

            def list(self, query):
                return []

            def get(self, record_id):
                return None

        self.assertEqual(Reader().list(connectors.Query()), [])

    def test_registered_connectors_expose_only_list_and_get(self):
        for kind in connectors.REGISTRY:
            try:
                cls = connectors.load_class(kind)
            except ImportError:
                continue  # stream C has not merged the fake connector yet
            public = {n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))}
            self.assertEqual(public, set(PUBLIC_METHODS), kind)

    def test_unconfigured_store_is_unavailable_not_empty(self):
        with self.assertRaises(connectors.ConnectorUnavailable) as caught:
            connectors.open_connector("calendar", {"sources": ["mail", "linear", "docs"]})
        self.assertEqual(caught.exception.store, "calendar")

    def test_live_connector_is_not_available_in_v1(self):
        with self.assertRaises(connectors.ConnectorUnavailable):
            connectors.open_connector("mail", {"connector": "live"})

    def test_no_connector_is_opened_unless_the_config_names_one(self):
        for config in ({}, {"connector": None}, {"connector": ""}, {"sources": list(connectors.STORES)}):
            for store in connectors.STORES:
                with self.subTest(config=config, store=store), self.assertRaises(connectors.ConnectorUnavailable):
                    connectors.open_connector(store, config)


CALENDAR = "mcp__claude_ai_Google_Calendar__list_events"
SEARCH = "mcp__claude_ai_Gmail__search_threads"
THREAD = "mcp__claude_ai_Gmail__get_thread"
ISSUES = "mcp__claude_ai_Linear__ListIssues"
NOW = "2027-01-12T10:00:00+09:00"
SELF = "self@sample.example"


def calendar_answer(*events, **extra):
    """An empty calendar answers without the `events` key."""
    answer = {"accessRole": "owner", "summary": "Sample", "timeZone": "Asia/Tokyo",
              "updated": "2027-01-12T00:00:00Z", **extra}
    return {**answer, "events": list(events)} if events else answer


def event(local="kite1", day="2027-01-13", **changes):
    row = {
        "attendees": [
            {"displayName": "青木", "email": "Aoki@sample.example", "organizer": True, "responseStatus": "accepted"},
            {"email": "ogawa@sample.example", "optionalAttendee": True, "responseStatus": "needsAction"},
            {"email": SELF, "responseStatus": "tentative", "self": True}],
        "conferenceData": {"phoneEntryPoints": [{"codes": [{"codeType": "PIN", "value": "PIN-VALUE"}]}]},
        "created": "2027-01-04T01:00:00Z", "creator": {"email": "aoki@sample.example"},
        "description": "Kite の公開日を決める",
        "end": {"dateTime": f"{day}T11:00:00+09:00", "timeZone": "Asia/Tokyo"}, "eventType": "DEFAULT",
        "htmlLink": f"https://calendar.sample.example/event?eid={local}&ctz=Asia/Tokyo", "id": local,
        "organizer": {"displayName": "青木", "email": "aoki@sample.example"},
        "start": {"dateTime": f"{day}T10:00:00+09:00", "timeZone": "Asia/Tokyo"},
        "status": "confirmed", "summary": "Kite 公開判断", "updated": "2027-01-11T00:00:00Z",
        "useDefaultReminders": True}
    row.update(changes)
    return {k: v for k, v in row.items() if v is not None}


def message(local="m1", thread="t1", **changes):
    row = {
        "addressDisplayNames": [{"displayName": "青木", "emailAddress": "aoki@sample.example"}],
        "date": "2027-01-11T23:00:00Z", "historyId": "1", "id": local, "internalDate": "1",
        "labelIds": ["INBOX", "UNREAD"], "sender": "aoki@sample.example", "sizeEstimate": 10,
        "snippet": "木曜までに", "subject": "Kite の確認", "threadId": thread, "toRecipients": [SELF],
        "viewUrl": f"https://mail.sample.example/mail/?authuser={SELF}#all/{local}"}
    row.update(changes)
    return {k: v for k, v in row.items() if v is not None}


def search_answer(*threads, **extra):
    """`threads`: (thread id, message count, messages)."""
    return {"resultCountEstimate": str(len(threads)), "threads": [
        {"id": tid, "messageCount": count, "messages": rows,
         "viewUrl": f"https://mail.sample.example/mail/?authuser={SELF}#all/{tid}"}
        for tid, count, rows in threads], **extra}


def thread_answer(thread="t1", *rows):
    return {"id": thread, "messageCount": len(rows), "messages": list(rows),
            "viewUrl": f"https://mail.sample.example/mail/?authuser={SELF}#all/{thread}"}


def issue(number=1, **changes):
    row = {"id": f"00000000-0000-4000-8000-{number:012d}", "identifier": f"AB1-{number}", "title": f"Kite {number}",
           "status": "In Progress", "updatedAt": "2027-01-11T01:02:03.456Z", "trashed": False, "labels": [],
           "creator": {"id": "u-aoki", "name": "aoki"}, "assignee": {"id": "u-self", "name": "self"}}
    row.update(changes)
    return {k: v for k, v in row.items() if v is not None}


class IngestCase(unittest.TestCase):
    """Drives `deskstack ingest` the way the hook does and reads back through the connector."""

    CONFIG = {"connector": "harness"}

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.home = self.root / "home"
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": str(self.home), "DESKSTACK_NOW": NOW})
        env.start()
        self.addCleanup(env.stop)
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES", "DESKSTACK_FIXTURES"):
            os.environ.pop(name, None)

    def cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = ingest.main(list(argv))
        self.said = out.getvalue() + err.getvalue()
        return code, json.loads(out.getvalue()) if out.getvalue().strip() else None

    def begin(self, run=1, minutes=10, *more):
        expires = datetime.fromisoformat(os.environ["DESKSTACK_NOW"]) + timedelta(minutes=minutes)
        code, _ = self.cli("begin", "--run", str(run), "--expires-at", expires.isoformat(), *more)
        self.assertEqual(code, 0, self.said)

    def save(self, tool, answer, args=None, run=1, **event_keys):
        """Post one hook event; a dict answer is sent as the JSON string the real connectors return."""
        response = json.dumps(answer, ensure_ascii=False) if isinstance(answer, dict) else answer
        hook = {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": args or {},
                "tool_response": response, **event_keys}
        return self.cli("save", "--run", str(run), *(("--hook",) if event_keys else ()),
                        stdin=json.dumps(hook, ensure_ascii=False))

    def batch(self, store, run=1):
        code, out = self.cli("status", "--run", str(run))
        self.assertEqual(code, 0, self.said)
        found = [b for b in out["batches"] if b["store"] == store]
        for batch in found:
            self.assertEqual(contracts.validate(batch, contracts.load_schema("batch")), [])
        return found[0] if found else None

    def open(self, store):
        return connectors.open_connector(store, self.CONFIG)

    def records(self, store, query=None):
        rows = self.open(store).list(query or connectors.Query())
        for row in rows:
            self.assertEqual(contracts.validate(row, contracts.load_schema("record")), [])
        return rows

    def stage_text(self):
        return "".join(p.read_text(encoding="utf-8") for p in self.home.rglob("*") if p.is_file())

    def later(self, **delta):
        os.environ["DESKSTACK_NOW"] = (datetime.fromisoformat(os.environ["DESKSTACK_NOW"])
                                       + timedelta(**delta)).isoformat()


class ReadStatusTest(IngestCase):
    """How far a read got: an incomplete read is never an empty source."""

    def setUp(self):
        super().setUp()
        self.begin()

    def assert_failed(self, store, reason):
        batch = self.batch(store)
        self.assertEqual((batch["status"], batch["reason"], batch["count"]), ("failed", reason, 0))
        with self.assertRaises(connectors.ConnectorUnavailable) as caught:
            self.open(store)
        self.assertNotIsInstance(caught.exception, connectors.ConnectorIncomplete)

    def test_an_empty_answer_is_a_complete_read_of_nothing(self):
        for store, tool, answer in (("mail", SEARCH, {}), ("calendar", CALENDAR, calendar_answer())):
            with self.subTest(store=store):
                code, _ = self.save(tool, answer)
                self.assertEqual(code, 0)
                batch = self.batch(store)
                self.assertEqual((batch["status"], batch["count"]), ("complete", 0))
                self.assertEqual(self.records(store), [])

    def test_error_text_is_a_failed_read_and_is_not_kept(self):
        code, _ = self.save(SEARCH, "Error: quota exceeded for SECRET-SUBJECT")
        self.assertEqual(code, 1)
        self.assert_failed("mail", "unreadable")
        self.assertNotIn("SECRET-SUBJECT", self.stage_text() + self.said)

    def test_an_answer_of_another_shape_is_a_failed_read(self):
        for answer in ({"error": {"code": 500}}, {"unknown": 1}, "[]", "null", {"threads": "x"},
                       {"threads": [{"id": "t1", "messageCount": 1, "messages": [{"id": 7, "date": "soon"}]}]}):
            with self.subTest(answer=answer):
                self.save(SEARCH, answer)
                self.assert_failed("mail", "unreadable")

    def test_a_failed_tool_call_is_a_failed_read(self):
        hook = {"hook_event_name": "PostToolUseFailure", "tool_name": SEARCH, "tool_input": {}, "error": "SECRET"}
        code, _ = self.cli("save", "--run", "1", stdin=json.dumps(hook))
        self.assertEqual(code, 1)
        self.assert_failed("mail", "tool_error")
        self.assertNotIn("SECRET", self.stage_text() + self.said)

    def test_a_source_that_is_not_connected_is_unavailable(self):
        self.assertEqual(self.cli("fail", "--run", "1", "--store", "mail", "--reason", "not_connected")[0], 0)
        self.assert_failed("mail", "not_connected")

    def test_a_source_nobody_read_is_unavailable(self):
        self.save(SEARCH, {})
        with self.assertRaises(connectors.ConnectorUnavailable):
            self.open("calendar")

    def test_a_remaining_page_makes_the_read_incomplete(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"), {"query": "in:inbox"})
        batch = self.batch("mail")
        self.assertEqual((batch["status"], batch["reason"], batch["count"]), ("truncated", "more_pages", 1))
        with self.assertRaises(connectors.ConnectorIncomplete) as caught:
            self.open("mail").list(connectors.Query())
        self.assertIsInstance(caught.exception, connectors.ConnectorUnavailable)
        self.assertEqual([r["title"] for r in caught.exception.records], ["Kite の確認"])

    def test_the_last_page_completes_the_read(self):
        query = {"query": "newer_than:2d", "pageSize": 1}
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"), query)
        self.save(SEARCH, search_answer(("t2", 1, [message("m2", "t2")])), {**query, "pageToken": "2"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("complete", 2))
        self.assertEqual(len(self.records("mail")), 2)

    def test_a_page_of_another_query_does_not_complete_the_read(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"), {"query": "in:inbox"})
        self.save(SEARCH, search_answer(("t2", 1, [message("m2", "t2")])), {"query": "in:sent", "pageToken": "2"})
        self.assertEqual(self.batch("mail")["status"], "truncated")

    def test_a_failed_next_page_keeps_the_read_incomplete(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"), {"query": "in:inbox"})
        self.save(SEARCH, "Error", {"query": "in:inbox", "pageToken": "2"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("truncated", 1))

    def test_a_retry_repairs_a_failed_read(self):
        self.save(SEARCH, "Error", {"query": "newer_than:2d"})
        self.save(SEARCH, {}, {"query": "newer_than:2d"})
        self.assertEqual(self.batch("mail")["status"], "complete")

    def test_one_failed_read_beside_a_good_one_is_incomplete(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()])))
        self.save(SEARCH, "Error", {"query": "in:sent"})
        self.assertEqual(self.batch("mail")["status"], "truncated")

    def test_messages_the_search_left_out_make_it_incomplete_until_the_thread_is_read(self):
        self.save(SEARCH, search_answer(("t1", 7, [message()])))
        self.assertEqual(self.batch("mail")["status"], "truncated")
        self.save(THREAD, thread_answer("t1", *[message(f"m{n}") for n in range(1, 8)]), {"threadId": "t1"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("complete", 7))

    def test_one_thread_alone_does_not_cover_the_mailbox(self):
        self.save(THREAD, thread_answer("t1", message()), {"threadId": "t1"})
        self.assertEqual(self.batch("mail")["status"], "truncated")

    def test_get_does_not_deny_a_record_an_incomplete_read_may_have_missed(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"))
        connector = self.open("mail")
        with self.assertRaises(connectors.ConnectorIncomplete):
            connector.get("mail:none")
        self.save(SEARCH, search_answer(("t1", 1, [message()])))
        with self.assertRaises(connectors.ConnectorIncomplete) as caught:  # read in full, but its time is unknown
            self.open("mail").get("mail:none")
        self.assertEqual((caught.exception.reason, caught.exception.records), ("not_covered", []))
        known = self.records("mail")[0]
        self.assertEqual(self.open("mail").get(known["id"]), known)

    def test_linear_pages(self):
        view = {"view": {"type": "All"}, "limit": 1}
        self.save(ISSUES, {"issues": [issue(1)], "page": {"offset": 0, "count": 1, "hasMore": True}}, view)
        self.assertEqual(self.batch("linear")["status"], "truncated")
        self.save(ISSUES, {"issues": [issue(2)], "page": {"offset": 1, "count": 1, "hasMore": False}},
                  {**view, "skip": 1})
        self.assertEqual((self.batch("linear")["status"], self.batch("linear")["count"]), ("complete", 2))
        # An older answer has a total instead of hasMore.
        self.save(ISSUES, {"issues": [issue(3)], "page": {"offset": 0, "count": 1}, "totalCount": 9},
                  {"view": {"type": "All"}, "orderBy": "updatedAt"})
        self.assertEqual(self.batch("linear")["status"], "truncated")

    def test_a_time_with_any_number_of_fraction_digits_is_read(self):
        rows = [issue(1, updatedAt="2027-01-11T01:02:03.5Z"), issue(2, updatedAt="2027-01-11T01:02:04.1234567Z")]
        self.save(ISSUES, {"issues": rows, "page": {"offset": 0, "count": 2, "hasMore": False}},
                  {"view": {"type": "All"}})
        self.assertEqual((self.batch("linear")["status"], self.batch("linear")["count"]), ("complete", 2))
        self.assertEqual([row["updated_at"] for row in self.records("linear")],
                         ["2027-01-11T10:02:03+09:00", "2027-01-11T10:02:04+09:00"])

    def test_the_batch_names_the_period_that_was_asked_for(self):
        self.save(CALENDAR, calendar_answer(), {"startTime": "2027-01-12T00:00:00", "endTime": "2027-01-14T00:00:00"})
        self.assertEqual(self.batch("calendar")["range"],
                         {"since": "2027-01-12T00:00:00+09:00", "until": "2027-01-14T00:00:00+09:00"})
        self.save(SEARCH, {}, {"query": "newer_than:2d"})
        self.assertEqual(self.batch("mail")["range"], {"since": "2027-01-10T10:00:00+09:00", "until": NOW})

    def test_a_tool_that_is_not_a_known_read_saves_nothing(self):
        for tool in ("mcp__claude_ai_Gmail__send_message", "mcp__other__list_events", "Bash", "", [], None):
            with self.subTest(tool=tool):
                self.assertEqual(self.save(tool, {})[0], 2)
        self.assertEqual(self.cli("status", "--run", "1")[1]["batches"], [])

    def test_input_that_is_not_an_event_is_a_usage_error(self):
        for text in ("", "SECRET {", "[]"):
            with self.subTest(text=text):
                self.assertEqual(self.cli("save", "--run", "1", stdin=text)[0], 2)
                self.assertNotIn("SECRET", self.said)


class CoverageTest(IngestCase):
    """A read is complete for the period it covered in full, and for nothing else."""

    FULL = connectors.Query()

    def setUp(self):
        super().setUp()
        self.begin(1, 120)

    def days(self, first, last):
        """Read the calendar from the start of day `first` to the start of day `last` of January 2027."""
        self.save(CALENDAR, calendar_answer(), {"startTime": f"2027-01-{first}T00:00:00",
                                                "endTime": f"2027-01-{last}T00:00:00"})

    def until(self, day):
        return connectors.Query(until=datetime.fromisoformat(f"2027-01-{day}T00:00:00+09:00"))

    def assert_incomplete(self, store, query=FULL):
        with self.assertRaises(connectors.ConnectorIncomplete) as caught:
            self.open(store).list(query)
        return caught.exception.records

    def assert_truncated(self, store):
        self.assertEqual((self.batch(store)["status"], self.batch(store)["reason"]), ("truncated", "more_pages"))
        self.assert_incomplete(store)

    # B1: Gmail says that it left something out.
    def test_a_search_that_left_content_out_is_incomplete(self):
        self.save(SEARCH, {"omittedContent": {"count": 3}, "resultCountEstimate": "3"})
        self.assert_truncated("mail")
        self.save(SEARCH, {})
        self.assertEqual(self.batch("mail")["status"], "complete")

    def test_a_thread_that_left_content_out_is_incomplete(self):
        self.save(SEARCH, search_answer(("t1", 2, [message()])))
        self.save(THREAD, {**thread_answer("t1", message(), message("m2")), "omittedContent": {"count": 1}},
                  {"threadId": "t1"})
        self.assert_truncated("mail")
        self.save(THREAD, {**thread_answer("t1", message()), "messageCount": 2}, {"threadId": "t1"})
        self.assert_truncated("mail")
        self.save(THREAD, thread_answer("t1", message(), message("m2")), {"threadId": "t1"})
        self.assertEqual(self.batch("mail")["status"], "complete")

    # B2: a query outside the covered period.
    def test_a_day_after_the_read_is_not_an_empty_day(self):
        self.days(12, 13)
        self.assertEqual(self.batch("calendar")["status"], "complete")
        self.assertEqual(self.records("calendar", self.until(13)), [])
        self.assert_incomplete("calendar", self.until(14))

    def test_a_day_before_the_read_is_not_an_empty_day(self):
        self.days(12, 13)
        self.assert_incomplete("calendar", self.until(12))
        self.assert_incomplete("calendar", self.until(11))

    def test_a_gap_between_two_reads_is_not_empty(self):
        self.days(12, 13)
        self.days(14, 15)
        self.assert_incomplete("calendar", self.until(15))
        self.assert_incomplete("calendar", self.until(14))
        self.assert_incomplete("calendar")
        self.assertEqual(self.records("calendar", self.until(13)), [])
        self.days(13, 14)
        self.assertEqual(self.records("calendar", self.until(15)), [])
        self.assertEqual(self.records("calendar"), [])

    # The calendar alone: which days a run read, whatever became of its other calls.
    def missing(self, first=10, last=15):
        zone = datetime.fromisoformat(NOW).tzinfo
        days = [date(2027, 1, day) for day in range(first, last)]
        return [day.day for day in harness.calendar_read().missing_days(days, zone)]

    def test_a_day_that_nobody_read_is_missing(self):
        self.assertEqual(self.missing(), [10, 11, 12, 13, 14])
        self.days(12, 14)
        self.days(10, 11)
        self.assertEqual(self.missing(), [11, 14])

    def test_a_failed_read_of_one_day_leaves_the_other_days_covered(self):
        self.days(12, 15)
        failed = {"startTime": "2027-01-11T00:00:00", "endTime": "2027-01-12T00:00:00"}
        self.save(CALENDAR, "blocked", failed, hook_event_name="PostToolUseFailure")
        self.assert_truncated("calendar")  # the store as a whole stays incomplete
        self.assertEqual(self.missing(), [10, 11])
        self.assertTrue(harness.calendar_read().covers(*(datetime.fromisoformat(f"2027-01-{day}T00:00:00+09:00")
                                                         for day in (12, 15))))

    def test_a_day_is_missing_until_the_last_page_of_its_read(self):
        day = {"startTime": "2027-01-10T00:00:00", "endTime": "2027-01-11T00:00:00"}
        self.save(CALENDAR, calendar_answer(nextPageToken="p2"), day)
        self.assertEqual(self.missing(10, 11), [10])
        self.save(CALENDAR, calendar_answer(), {**day, "pageToken": "p2"})
        self.assertEqual(self.missing(10, 11), [])

    def test_a_read_of_a_part_of_a_day_or_with_a_filter_covers_no_day(self):
        self.save(CALENDAR, calendar_answer(), {"startTime": "2027-01-10T08:00:00", "endTime": "2027-01-11T00:00:00"})
        self.save(CALENDAR, calendar_answer(), {"startTime": "2027-01-11T00:00:00", "endTime": "2027-01-12T00:00:00",
                                                "fullText": "Kite"})
        self.assertEqual(self.missing(10, 12), [10, 11])

    def test_mail_before_the_read_is_not_absent(self):
        self.save(SEARCH, {}, {"query": "newer_than:2d"})
        now = datetime.fromisoformat(NOW)
        self.assertEqual(self.records("mail", connectors.Query(since=now - timedelta(days=2))), [])
        self.assert_incomplete("mail", connectors.Query(since=now - timedelta(days=3)))

    def test_mail_after_the_read_is_not_absent(self):
        self.save(SEARCH, {}, {"query": "before:2027/01/10"})
        self.assert_incomplete("mail")
        self.assert_incomplete("mail", connectors.Query(until=datetime.fromisoformat(NOW)))
        self.assertEqual(self.records("mail", self.until(10)), [])

    def test_a_later_minute_does_not_make_a_mail_read_incomplete(self):
        self.save(SEARCH, {}, {"query": "newer_than:2d"})
        self.later(minutes=1)
        now = datetime.fromisoformat(os.environ["DESKSTACK_NOW"])
        self.assertEqual(self.records("mail", connectors.Query(since=now - timedelta(days=1), until=now)), [])

    def test_earlier_runs_add_to_the_mail_period(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()])), {"query": "newer_than:5d"})
        self.cli("end", "--run", "1")
        self.later(days=1)
        self.begin(2)
        self.save(SEARCH, {}, {"query": "newer_than:2d"}, run=2)
        since = datetime.fromisoformat(NOW) - timedelta(days=5)
        self.assertEqual([r["source_id"] for r in self.records("mail", connectors.Query(since=since))], ["m1"])
        self.assert_incomplete("mail", connectors.Query(since=since - timedelta(days=1)))
        self.later(days=4)  # the last two days before run 3 leave a gap after run 2
        self.begin(3)
        self.save(SEARCH, {}, {"query": "newer_than:2d"}, run=3)
        self.assert_incomplete("mail", connectors.Query(since=since))

    # B3: a filtered read covers nothing.
    def test_a_filtered_read_covers_no_period(self):
        cases = [
            ("calendar", CALENDAR, calendar_answer(), {"fullText": "Kite"}),
            ("calendar", CALENDAR, calendar_answer(), {"eventType": ["FOCUS_TIME"]}),
            ("calendar", CALENDAR, calendar_answer(), {"calendarId": "team@sample.example"}),
            ("calendar", CALENDAR, calendar_answer(), {"someNewFilter": True}),
            ("mail", SEARCH, {}, {"query": "newer_than:2d", "someNewFilter": True}),
            *(("mail", SEARCH, {}, {"query": q}) for q in (
                "in:inbox", "from:aoki@sample.example newer_than:2d", "newer_than:2d -category:promotions",
                "newer_than:2d OR subject:Kite", "-newer_than:2d", "Kite", "after:2027/01/10 before:2027/01/05")),
            *(("linear", ISSUES, {"issues": [], "page": {"offset": 0, "count": 0}}, a) for a in (
                {"view": {"type": "All"}, "filter": {"state": {"name": {"eq": "Todo"}}}},
                {"view": {"type": "Team", "teamId": "x", "facet": "all"}}, {"view": {"type": "MyActivity"}},
                {"view": {"type": "User", "userId": "u-self", "facet": "created"}},
                {"view": {"type": "All"}, "archiveMode": "archived"}, {}))]
        for run, (store, tool, answer, args) in enumerate(cases, 2):
            with self.subTest(args=args):
                self.begin(run)
                self.assertEqual(self.save(tool, answer, args, run=run)[0], 0)
                batch = self.batch(store, run)
                self.assertEqual((batch["status"], batch["reason"]), ("truncated", "more_pages"))
                self.assert_incomplete(store)

    def test_an_unfiltered_read_covers_its_period(self):
        cases = [
            ("calendar", CALENDAR, calendar_answer(), {"calendarId": "primary", "orderBy": "startTime",
                                                      "timeZone": "Asia/Tokyo", "pageSize": 50}),
            *(("mail", SEARCH, {}, {"query": q, "view": "THREAD_VIEW_MINIMAL"}) for q in (
                "", "newer_than:2d", "after:2027/01/01 before:2027/02/01", "after:1767193200",
                "in:anywhere -in:spam -in:trash newer:2027/1/5")),
            *(("linear", ISSUES, {"issues": [], "page": {"offset": 0, "count": 0}}, a) for a in (
                {"view": {"type": "All"}, "orderBy": "updatedAt", "select": {"title": True}},
                {"view": {"type": "User", "userId": "u-self", "facet": "assigned"}}))]
        for run, (store, tool, answer, args) in enumerate(cases, 2):
            with self.subTest(args=args):
                self.begin(run)
                self.save(tool, answer, args, run=run)
                self.assertEqual(self.batch(store, run)["status"], "complete")
                self.assertEqual(self.records(store), [])

    def test_a_filtered_read_adds_records_to_a_full_one(self):
        self.save(SEARCH, {}, {"query": "newer_than:1d"})
        self.save(SEARCH, search_answer(("t1", 1, [message()])), {"query": "subject:Kite"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("complete", 1))

    def test_the_list_of_another_person_is_not_the_owners(self):
        (self.home / "config.json").write_text(json.dumps({"self_ids": ["U-Self"]}))
        answer = {"issues": [issue(1, assignee={"id": "u-other", "name": "other"})], "page": {"offset": 0, "count": 1}}
        self.save(ISSUES, answer, {"view": {"type": "User", "userId": "u-other", "facet": "assigned"}})
        self.assertIs(self.assert_incomplete("linear")[0]["data"]["assignee_is_self"], False)
        self.save(ISSUES, {"issues": [issue(2)], "page": {"offset": 0, "count": 1}},
                  {"view": {"type": "User", "userId": "u-self", "facet": "assigned"}})
        self.assertEqual({r["source_id"][-1]: r["data"]["assignee_is_self"] for r in self.records("linear")},
                         {"1": False, "2": True})

    # B4: a read that worked once and then failed.
    def test_a_failed_read_again_keeps_the_records_and_says_so_until_a_retry_works(self):
        found, query = search_answer(("t1", 1, [message()])), {"query": "newer_than:2d"}
        self.save(SEARCH, found, query)
        self.later(minutes=30)
        self.assertEqual(self.save(SEARCH, "Error", query)[0], 1)
        batch = self.batch("mail")
        self.assertEqual((batch["status"], batch["count"], batch["read_at"]), ("truncated", 1, NOW))
        self.assertEqual(batch["range"]["until"], NOW)
        self.assertEqual(len(self.assert_incomplete("mail")), 1)
        self.later(minutes=1)
        self.save(SEARCH, found, query)
        batch = self.batch("mail")
        self.assertEqual((batch["status"], batch["read_at"]), ("complete", "2027-01-12T10:31:00+09:00"))

    def test_a_failed_page_is_repaired_by_the_same_page(self):
        query = {"query": "newer_than:2d"}
        self.save(SEARCH, search_answer(("t1", 1, [message()]), nextPageToken="2"), query)
        last = search_answer(("t2", 1, [message("m2", "t2")]))
        self.save(SEARCH, last, {**query, "pageToken": "2"})
        self.save(SEARCH, "Error", {**query, "pageToken": "2"})
        self.assert_truncated("mail")
        self.save(SEARCH, last, {**query, "pageToken": "2"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("complete", 2))

    def test_a_later_page_twice_does_not_stand_in_for_the_first(self):
        for _ in range(2):
            self.save(SEARCH, {}, {"query": "newer_than:2d", "pageToken": "2"})
        self.assert_truncated("mail")

    # N1: a thread read before a search that lists more messages of it.
    def test_a_thread_read_before_it_grew_is_read_again(self):
        rows = [message(f"m{n}") for n in range(9)]
        self.save(THREAD, thread_answer("t1", *rows[:7]), {"threadId": "t1"})
        self.save(SEARCH, search_answer(("t1", 9, rows[:5])))
        self.assert_truncated("mail")
        self.save(THREAD, thread_answer("t1", *rows), {"threadId": "t1"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["count"]), ("complete", 9))

    def test_a_thread_read_before_the_search_counts_when_it_did_not_grow(self):
        rows = [message(f"m{n}") for n in range(7)]
        self.save(THREAD, thread_answer("t1", *rows), {"threadId": "t1"})
        self.save(SEARCH, search_answer(("t1", 7, rows[:5])))
        self.assertEqual(self.batch("mail")["status"], "complete")

    def test_a_search_that_names_only_ids_needs_every_thread(self):
        self.save(THREAD, thread_answer("t1", message()), {"threadId": "t1"})
        self.save(SEARCH, {"threads": [{"id": "t1"}]})
        self.assert_truncated("mail")
        self.save(THREAD, thread_answer("t1", message()), {"threadId": "t1"})
        self.assertEqual(self.batch("mail")["status"], "complete")

    # N2: more records than a limit.
    def test_no_record_is_dropped_without_a_word(self):
        rows = [(f"t{n}", 1, [message(f"m{n:03d}", f"t{n}", date=f"2027-01-{1 + n // 30:02d}T{n % 24:02d}:00:00Z")])
                for n in range(250)]
        self.save(SEARCH, search_answer(*rows))
        everything = self.records("mail", connectors.Query(limit=250))
        self.assertEqual(len(everything), 250)
        self.assertEqual(self.assert_incomplete("mail", connectors.Query(limit=200)), everything[50:])


class HeldNoticeTest(IngestCase):
    """A notice held for the next session is dropped only when the source shows that its subject is gone."""

    def hold(self, store, tool, answer, args, kind):
        """Run 1 reads one record and holds a notice about it. Run 2 is open afterwards."""
        self.begin(1)
        self.save(tool, answer, args)
        ref = self.records(store)[0]["id"]
        notices.enqueue("L1", ref, "0" * 16, "on_open", "Kite", {"kind": kind, "ref": ref})
        self.cli("end", "--run", "1")
        self.begin(2)

    def verdict(self, store):
        entry = notices.pending()[0]
        return digest.recheck(entry, clock.now(), {store: self.open(store)}, {})

    def hold_meeting(self):
        self.hold("calendar", CALENDAR, calendar_answer(event()), {}, "event_upcoming")  # 13 January, 10:00

    def read_days(self, since, until, *events):
        self.save(CALENDAR, calendar_answer(*events), {"startTime": since, "endTime": until}, run=2)

    def test_a_meeting_on_a_day_nobody_read_is_not_resolved(self):
        self.hold_meeting()
        for since, until in (("2027-01-12T00:00:00", "2027-01-13T00:00:00"),
                             ("2027-01-12T00:00:00", "2027-01-13T10:00:00"),
                             ("2027-01-13T10:00:01", "2027-01-14T00:00:00")):
            with self.subTest(since=since, until=until):
                self.cli("end", "--run", "2")
                run = max(int(p.name) for p in (self.home / "stage" / "runs").iterdir()) + 1
                self.begin(run)
                self.save(CALENDAR, calendar_answer(), {"startTime": since, "endTime": until}, run=run)
                self.assertEqual(self.verdict("calendar"), "unknown")

    def test_flush_shows_a_notice_it_could_not_check(self):
        self.hold_meeting()
        self.read_days("2027-01-12T00:00:00", "2027-01-13T00:00:00")
        result = digest.flush(clock.now(), {"calendar": self.open("calendar")}, {})
        self.assertEqual((len(result["shown"]), len(result["unchecked"]), result["dropped"]), (1, 1, []))

    def test_a_meeting_gone_from_a_day_that_was_read_is_resolved(self):
        self.hold_meeting()
        self.read_days("2027-01-13T10:00:00", "2027-01-14T00:00:00")
        self.assertEqual(self.verdict("calendar"), "resolved")

    def test_a_meeting_gone_between_two_reads_of_one_run_is_resolved(self):
        self.hold_meeting()
        day = "2027-01-13T00:00:00", "2027-01-14T00:00:00"
        self.read_days(*day, event())
        self.assertEqual(self.verdict("calendar"), "show")
        self.read_days(*day)
        self.assertEqual(self.verdict("calendar"), "resolved")

    def test_the_newest_known_time_of_a_meeting_decides(self):
        self.hold_meeting()
        self.save(CALENDAR, calendar_answer(event(day="2027-01-15")), run=2)
        self.cli("end", "--run", "2")
        self.begin(3)
        self.save(CALENDAR, calendar_answer(), {"startTime": "2027-01-13T00:00:00",
                                                "endTime": "2027-01-14T00:00:00"}, run=3)
        self.assertEqual(self.verdict("calendar"), "unknown")

    def test_a_meeting_no_run_knows_is_not_resolved(self):
        self.begin(2)
        self.read_days("2027-01-12T00:00:00", "2027-01-19T00:00:00")
        notices.enqueue("L1", "x", "0" * 16, "on_open", "Kite", {"kind": "event_upcoming", "ref": "calendar:none"})
        self.assertEqual(self.verdict("calendar"), "unknown")

    def test_an_issue_outside_the_owners_list_is_not_resolved(self):
        (self.home / "config.json").parent.mkdir(exist_ok=True)
        (self.home / "config.json").write_text(json.dumps({"self_ids": ["u-self"]}))
        none = {"issues": [], "page": {"offset": 0, "count": 0}}
        mine = {"view": {"type": "User", "userId": "u-self", "facet": "assigned"}}
        for assignee, expected in (("u-other", "unknown"), ("u-self", "resolved")):
            with self.subTest(assignee=assignee):
                found = {"issues": [issue(1, assignee={"id": assignee, "name": "x"})],
                         "page": {"offset": 0, "count": 1}}
                run = 1 + max([int(p.name) for p in (self.home / "stage" / "runs").glob("*")], default=0)
                self.begin(run)
                self.save(ISSUES, found, {"view": {"type": "All"}}, run=run)
                entry = {"recheck": {"kind": "record_unchanged", "ref": self.records("linear")[0]["id"]}, "at": NOW}
                self.cli("end", "--run", str(run))
                self.begin(run + 1)
                self.save(ISSUES, none, mine, run=run + 1)
                self.assertEqual(digest.recheck(entry, clock.now(), {"linear": self.open("linear")}, {}), expected)
                self.cli("end", "--run", str(run + 1))


class AnswerFormTest(IngestCase):
    """The hook sees a string, text parts, or a note that names a saved file."""

    def setUp(self):
        super().setUp()
        self.begin()
        self.text = json.dumps(search_answer(("t1", 1, [message()])), ensure_ascii=False)
        self.session = self.root / "projects" / "s1"
        self.transcript = str(self.session) + ".jsonl"

    def note(self, path):
        return f"Error: result (120,000 characters) exceeds the limit. Output has been saved to {path}.\nRead it."

    def saved_file(self, folder):
        folder.mkdir(parents=True)
        path = folder / "answer.txt"
        path.write_text(self.text, encoding="utf-8")
        return path

    def test_text_parts_are_joined(self):
        self.save(SEARCH, [{"type": "text", "text": self.text[:50]}, {"type": "text", "text": self.text[50:]}])
        self.assertEqual(len(self.records("mail")), 1)

    def test_a_large_answer_is_read_from_the_session_folder(self):
        path = self.saved_file(self.session / "tool-results")
        self.save(SEARCH, self.note(path), transcript_path=self.transcript)
        self.assertEqual(len(self.records("mail")), 1)

    def test_a_file_outside_the_session_folder_is_never_read(self):
        outside = self.saved_file(self.root / "elsewhere")
        (self.session / "tool-results").mkdir(parents=True)
        link = self.session / "tool-results" / "link.txt"
        link.symlink_to(outside)
        neighbour = self.saved_file(self.root / "projects" / "s2" / "tool-results")  # another session's own folder
        dotted = self.session / "tool-results" / ".." / ".." / ".." / "elsewhere" / "answer.txt"
        for path in (outside, neighbour, link, dotted):
            with self.subTest(path=str(path)):
                self.save(SEARCH, self.note(path), transcript_path=self.transcript)
                self.assertEqual(self.batch("mail")["reason"], "unreadable")

    def test_an_event_that_no_hook_sent_cannot_name_a_file(self):
        path = self.saved_file(self.session / "tool-results")
        hook = {"tool_name": SEARCH, "tool_input": {}, "tool_response": self.note(path),
                "transcript_path": self.transcript}
        self.cli("save", "--run", "1", stdin=json.dumps(hook))
        self.assertEqual(self.batch("mail")["reason"], "unreadable")
        self.cli("save", "--run", "1", stdin=json.dumps({**hook, "tool_response": self.text}))
        self.assertEqual(len(self.records("mail")), 1)

    def test_an_event_is_not_accepted_as_an_argument(self):
        hook = {"tool_name": SEARCH, "tool_input": {}, "tool_response": self.text}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cli("save", "--run", "1", "--event", json.dumps(hook))[0], 2)
        self.assertIsNone(self.batch("mail"))


class NormalizeTest(IngestCase):
    """One real-shaped answer in, contract records out."""

    def setUp(self):
        super().setUp()
        self.begin()

    def one(self, store, tool, answer, args=None):
        self.save(tool, answer, args)
        rows = self.records(store)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_meeting(self):
        row = self.one("calendar", CALENDAR, calendar_answer(event("kite_20270113T010000Z")))
        self.assertRegex(row["id"], r"^calendar:[0-9a-f]{32}$")
        self.assertEqual(row["source_id"], "kite_20270113T010000Z")
        self.assertEqual((row["title"], row["at"]), ("Kite 公開判断", "2027-01-13T10:00:00+09:00"))
        self.assertEqual(row["data"]["end"], "2027-01-13T11:00:00+09:00")
        self.assertEqual((row["data"]["self_response"], row["data"]["self_only"]), ("tentative", False))
        self.assertNotIn("all_day", row["data"])
        people = {a["person"]["address"]: a for a in row["people"]["attendees"]}
        self.assertEqual(set(people), {"aoki@sample.example", "ogawa@sample.example", SELF})
        self.assertTrue(people["aoki@sample.example"]["organizer"])
        self.assertEqual(people[SELF]["person"]["person_id"], "p-self")
        self.assertEqual(people["ogawa@sample.example"]["response"], "needs_action")
        self.assertNotIn("PIN-VALUE", self.stage_text())

    def test_all_day_event(self):
        row = self.one("calendar", CALENDAR, calendar_answer(event(
            attendees=None, start={"date": "2027-01-13"}, end={"date": "2027-01-14"},
            organizer={"email": SELF, "self": True})))
        self.assertIs(row["data"]["all_day"], True)
        self.assertEqual((row["data"]["start"], row["data"]["end"]),
                         ("2027-01-13T00:00:00+09:00", "2027-01-14T00:00:00+09:00"))
        self.assertIs(row["data"]["self_only"], True)

    def test_a_meeting_with_left_out_guests_is_not_the_owners_alone(self):
        me = {"email": SELF, "responseStatus": "accepted", "self": True}
        row = self.one("calendar", CALENDAR, calendar_answer(event(
            attendees=[me], attendeesOmitted=True, organizer={"email": SELF, "self": True})))
        self.assertIs(row["data"]["self_only"], False)

    def test_meetings_of_one_series_share_a_series_even_after_a_split(self):
        self.save(CALENDAR, calendar_answer(
            event("a1", "2027-01-06", recurringEventId="weekly"),
            event("a2", "2027-01-13", recurringEventId="weekly_R20270110T010000"),
            event("b1", "2027-01-13", recurringEventId="other"), event("c1")))
        series = {r["source_id"]: r["data"].get("series_id") for r in self.records("calendar")}
        self.assertEqual(series["a1"], series["a2"])
        self.assertNotEqual(series["a1"], series["b1"])
        self.assertIsNone(series["c1"])

    def test_a_room_is_not_a_person(self):
        room = {"email": "room1@" + "resource.calendar.google.com", "responseStatus": "accepted"}
        me = {"email": SELF, "responseStatus": "accepted", "self": True}
        row = self.one("calendar", CALENDAR, calendar_answer(event(
            attendees=[me, room], organizer={"email": SELF, "self": True})))
        self.assertIs(row["data"]["self_only"], True)

    def test_a_large_meeting_keeps_every_attendee(self):
        guests = [{"email": f"g{n}@sample.example", "responseStatus": "accepted"} for n in range(60)]
        row = self.one("calendar", CALENDAR, calendar_answer(event(attendees=guests)))
        self.assertEqual(len(row["people"]["attendees"]), 61)  # and the organizer

    def test_mail_body_and_flags(self):
        row = self.one("mail", SEARCH, search_answer(("t1", 1, [message()])))
        self.assertEqual(row["at"], "2027-01-12T08:00:00+09:00")
        self.assertEqual(row["body"], {"role": "data", "text": "木曜までに", "truncated": True})
        self.assertEqual({k: row["data"][k] for k in ("sent_by_self", "direct_to_self", "automated")},
                         {"sent_by_self": False, "direct_to_self": True, "automated": False})
        self.assertEqual(row["people"]["from"]["display"], "青木")
        self.save(THREAD, thread_answer("t1", message(plaintextBody="木曜までに確認してください")), {"threadId": "t1"})
        self.assertEqual(self.records("mail")[0]["body"], {"role": "data", "text": "木曜までに確認してください"})
        # A later search brings the short text again. The full body stays.
        self.save(SEARCH, search_answer(("t1", 1, [message()])), {"query": "in:inbox"})
        self.assertEqual(self.records("mail")[0]["body"]["text"], "木曜までに確認してください")

    def test_mail_variants(self):
        cases = {
            "sent": (message(sender=SELF, toRecipients=["aoki@sample.example"], labelIds=["SENT"]),
                     {"sent_by_self": True, "direct_to_self": False}),
            "cc": (message(toRecipients=["aoki@sample.example"], ccRecipients=[SELF]), {"direct_to_self": False}),
            "newsletter": (message(labelIds=["CATEGORY_PROMOTIONS"]), {"automated": True}),
            "machine": (message(sender="Build <no-reply@sample.example>"), {"automated": True})}
        for name, (row, expected) in cases.items():
            with self.subTest(name):
                self.save(SEARCH, search_answer(("t1", 1, [row])))
                data = self.records("mail")[0]["data"]
                self.assertEqual({k: data[k] for k in expected}, expected)

    def test_a_body_over_the_limit_is_marked_and_the_read_is_incomplete(self):
        self.save(SEARCH, {})
        self.save(THREAD, thread_answer("t1", message(plaintextBody="長" * 200000)), {"threadId": "t1"})
        self.assertEqual((self.batch("mail")["status"], self.batch("mail")["reason"]), ("truncated", "body_cut"))
        with self.assertRaises(connectors.ConnectorIncomplete) as caught:
            self.open("mail").list(connectors.Query())
        self.assertIs(caught.exception.records[0]["body"]["truncated"], True)

    def test_issue(self):
        row = self.one("linear", ISSUES, {"issues": [issue(160)], "page": {"offset": 0, "count": 1}},
                       {"view": {"type": "User", "userId": "u-self", "facet": "assigned"}})
        self.assertEqual((row["data"]["key"], row["data"]["state"]), ("AB1-160", "in_progress"))
        self.assertIs(row["data"]["assignee_is_self"], True)
        self.assertEqual(row["updated_at"], "2027-01-11T10:02:03+09:00")

    def test_issue_states(self):
        expected = {"Backlog": "open", "Todo": "open", "In Review": "in_progress", "Done": "done",
                    "Canceled": "cancelled", "Duplicate": "cancelled"}
        rows = [issue(n, status=name) for n, name in enumerate(expected, 1)]
        self.save(ISSUES, {"issues": rows, "page": {"offset": 0, "count": len(rows)}}, {"view": {"type": "All"}})
        states = {r["source_id"]: r["data"]["state"] for r in self.records("linear")}
        self.assertEqual([states[r["id"]] for r in rows], list(expected.values()))

    def test_a_closing_time_decides_a_state_with_a_name_of_the_teams_own(self):
        closed = "2027-01-10T00:00:00Z"
        rows = [issue(1, status="Shipped", completedAt=closed), issue(2, status="Dropped", canceledAt=closed),
                issue(3, status="Waiting"), issue(4, status="In Progress", completedAt=closed)]
        self.save(ISSUES, {"issues": rows, "page": {"offset": 0, "count": 4}}, {"view": {"type": "All"}})
        states = {r["source_id"]: r["data"]["state"] for r in self.records("linear")}
        self.assertEqual([states[r["id"]] for r in rows], ["done", "cancelled", "open", "in_progress"])

    def test_a_part_of_an_issue_text_is_marked(self):
        for wanted, cut in (({"limit": 5}, True), ({"grep": "Kite"}, True), (True, False)):
            with self.subTest(wanted=wanted):
                self.save(ISSUES, {"issues": [issue(1, description="Kite")], "page": {"offset": 0, "count": 1}},
                          {"view": {"type": "All"}, "select": {"description": wanted}})
                body = next(r["body"] for r in self.records("linear"))
                self.assertIs(body.get("truncated", False), cut)

    def test_a_sender_who_poses_as_the_owner_did_not_send_as_the_owner(self):
        for labels, sent in ((["INBOX"], False), (["SENT"], True), (None, True)):
            with self.subTest(labels=labels):
                row = self.one("mail", SEARCH, search_answer(("t1", 1, [message(sender=SELF, labelIds=labels)])))
                self.assertIs(row["data"]["sent_by_self"], sent)

    def test_people_of_the_map_keep_their_ids_and_others_get_a_stable_one(self):
        folder = self.home / "map"
        folder.mkdir()
        (folder / "people.json").write_text(json.dumps(
            [{"person_id": "p-aoki", "display": "青木 葵", "role": "peer", "address": "aoki@sample.example"}]))
        for name in ("meetings", "aliases"):
            (folder / f"{name}.json").write_text("[]")
        self.save(CALENDAR, calendar_answer(event()))
        self.save(SEARCH, search_answer(
            ("t1", 1, [message()]), ("t2", 1, [message("m2", "t2", sender="ogawa@sample.example")])))
        meeting = {a["person"]["address"]: a["person"]["person_id"]
                   for a in self.records("calendar")[0]["people"]["attendees"]}
        self.assertEqual(meeting["aoki@sample.example"], "p-aoki")
        found = self.records("mail", connectors.Query(person_ids=(meeting["ogawa@sample.example"],)))
        self.assertEqual([r["source_id"] for r in found], ["m2"])

    def test_query_filters(self):
        self.save(CALENDAR, calendar_answer(event("a", "2027-01-13"), event("b", "2027-01-14")))
        until = datetime.fromisoformat("2027-01-14T00:00:00+09:00")
        self.assertEqual([r["source_id"] for r in self.records("calendar", connectors.Query(until=until))], ["a"])
        self.assertEqual(self.records("calendar", connectors.Query(text="なし")), [])


class StageTest(IngestCase):
    """Bodies live for one run, subjects and people for 14 days, all readable by the owner only."""

    def fill(self, run=1, local="m1", body="本文BODY"):
        self.save(SEARCH, {}, run=run)
        self.save(THREAD, thread_answer("t1", message(local, plaintextBody=body)), {"threadId": "t1"}, run=run)

    def test_modes_do_not_depend_on_the_umask(self):
        for umask in (0o022, 0o000):
            with self.subTest(umask=oct(umask)):
                previous = os.umask(umask)
                self.addCleanup(os.umask, previous)
                self.begin(run=umask + 1)
                self.fill(run=umask + 1)
        paths = [p for p in (self.home / "stage").rglob("*")] + [self.home / "stage"]
        self.assertTrue(any(p.is_file() for p in paths))
        for path in paths:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600, path.name)

    def test_the_end_of_a_run_deletes_bodies_and_keeps_the_index(self):
        self.begin()
        self.fill()
        self.save(CALENDAR, calendar_answer(event()))
        self.assertIn("本文BODY", json.dumps(self.records("mail"), ensure_ascii=False))
        self.assertEqual(self.cli("end", "--run", "1")[0], 0)
        self.assertEqual(self.cli("end", "--run", "1")[0], 0)  # twice is the same as once
        kept = "".join(json.dumps(json.loads(p.read_text()), ensure_ascii=False)
                       for p in self.home.rglob("*.json"))
        self.assertNotIn("本文BODY", kept)
        self.assertNotIn("公開日を決める", kept)
        self.assertIn("Kite の確認", kept)
        self.assertEqual(self.batch("mail")["status"], "complete")

    def test_a_body_left_by_a_killed_run_is_gone_after_the_next_start(self):
        holder = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        self.addCleanup(holder.stdin.close)
        self.begin(1, 10, "--pid", str(holder.pid))
        self.fill()
        self.begin(2)
        self.assertTrue(list(self.home.rglob("bodies")), "a run that is alive keeps its bodies")
        holder.kill()
        holder.wait()
        self.begin(3)
        self.assertEqual([p for p in self.home.rglob("bodies/*") if "1" in p.parts], [])

    def test_a_body_left_past_the_deadline_is_gone_after_the_next_start(self):
        self.begin(1, 10)
        self.fill()
        self.later(minutes=11)
        self.begin(2)
        self.assertEqual(list(self.home.rglob("bodies/*")), [])

    def test_the_index_is_deleted_after_14_days(self):
        self.begin()
        self.fill()
        self.cli("end", "--run", "1")
        self.later(days=13)
        self.begin(2)
        self.save(SEARCH, {}, run=2)
        self.assertEqual([r["title"] for r in self.records("mail")], ["Kite の確認"])
        self.later(days=1, minutes=1)
        self.begin(3)
        self.save(SEARCH, {}, run=3)
        self.assertEqual(self.records("mail"), [])
        self.assertFalse((self.home / "stage" / "runs" / "1").exists())

    def test_earlier_messages_carry_no_body_and_say_so(self):
        self.begin()
        self.fill()
        self.cli("end", "--run", "1")
        self.begin(2)
        self.save(SEARCH, {}, run=2)
        self.assertEqual(self.records("mail")[0]["body"], {"role": "data", "text": "", "truncated": True})

    def test_a_meeting_that_was_removed_since_the_last_run_is_gone(self):
        self.begin()
        self.save(CALENDAR, calendar_answer(event()))
        self.cli("end", "--run", "1")
        self.begin(2)
        self.save(CALENDAR, calendar_answer(), run=2)
        self.assertEqual(self.records("calendar"), [])

    def test_a_run_that_is_not_open_takes_no_data(self):
        self.assertEqual(self.save(SEARCH, {})[0], 3)
        self.begin()
        self.cli("end", "--run", "1")
        self.assertEqual(self.save(SEARCH, search_answer(("t1", 1, [message()])))[0], 3)
        self.assertEqual(self.cli("begin", "--run", "1", "--expires-at", "2027-01-12T11:00:00+09:00")[0], 3)
        self.begin(2)
        self.later(minutes=11)
        self.assertEqual(self.save(SEARCH, {}, run=2)[0], 3)

    def test_a_long_run_moves_its_deadline(self):
        self.begin()
        self.fill()
        self.later(minutes=9)
        self.begin()
        self.later(minutes=9)
        self.assertEqual(self.save(SEARCH, {})[0], 0)
        self.assertEqual(self.records("mail")[0]["body"]["text"], "本文BODY")

    def test_data_of_a_run_that_is_over_is_not_served_as_current(self):
        self.begin()
        self.save(CALENDAR, calendar_answer(event()))
        self.assertEqual(len(self.records("calendar")), 1)
        self.later(minutes=11)
        with self.assertRaises(connectors.ConnectorUnavailable):
            self.open("calendar")

    def test_a_run_uses_a_read_of_another_open_run_unless_one_is_named(self):
        self.begin(1)
        self.save(CALENDAR, calendar_answer(event()))
        self.begin(2)
        self.save(SEARCH, {}, run=2)
        self.assertEqual(len(self.records("calendar")), 1)
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": "2"}):
            with self.assertRaises(connectors.ConnectorUnavailable):
                self.open("calendar")

    def test_parallel_hooks_lose_nothing(self):
        self.begin()
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(8)
        procs = [context.Process(target=save_many, args=(barrier, n)) for n in range(8)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=60)
        self.assertEqual([p.exitcode for p in procs], [0] * 8)
        self.assertEqual(len(self.records("mail")), 80)


def save_many(barrier, worker):
    """Ten hook events of one process, started together with the other processes."""
    barrier.wait(timeout=30)
    for n in range(10):
        local = f"m{worker}-{n}"
        hook = {"tool_name": SEARCH, "tool_input": {"query": f"newer_than:{worker * 10 + n + 1}d"},
                "tool_response": json.dumps(search_answer((local, 1, [message(local, local)])))}
        with contextlib.redirect_stdout(io.StringIO()), mock.patch("sys.stdin", io.StringIO(json.dumps(hook))):
            if ingest.main(["save", "--run", "1"]):
                sys.exit(1)


class RunNumberTest(IngestCase):
    """A command that carries a run number keeps nothing once that run lost its turn (gate GT27)."""

    EXPIRES = "2027-01-12T10:15:00+09:00"

    def begin_loop_run(self):
        number = lease.acquire("L1", 15)["run"]
        self.begin(number)
        return number

    def writes(self, number=None):
        """Every ingest command that writes, for the run `number` or else the one DESKSTACK_RUN names."""
        run = ("--run", str(number)) if number else ()
        event = json.dumps({"hook_event_name": "PostToolUse", "tool_name": SEARCH, "tool_input": {},
                            "tool_response": json.dumps(search_answer(("t1", 1, [message()])))})
        yield ("begin", *run, "--expires-at", self.EXPIRES), ""
        yield ("save", *run), event
        yield ("fail", *run, "--store", "calendar", "--reason", "not_connected"), ""
        yield ("end", *run), ""

    def stage(self):
        return {p: p.read_bytes() for p in (self.home / "stage").rglob("*") if p.is_file()}

    def assert_every_write_is_refused(self, number=None):
        before = self.stage()
        for argv, stdin in self.writes(number):
            with self.subTest(argv=argv):
                code, out = self.cli(*argv, stdin=stdin)
                self.assertEqual((code, out["gate"]), (3, "GT27"))
        self.assertEqual(self.stage(), before)

    def test_a_run_that_was_replaced_keeps_nothing(self):
        old = self.begin_loop_run()
        lease.switch("L1", off=True)  # ends the run before the deadline that the stage knows
        lease.acquire("L1", 15)
        os.environ["DESKSTACK_RUN"] = str(old)
        self.assert_every_write_is_refused()
        self.assertEqual(self.cli("status")[0], 0)

    def test_the_current_run_writes(self):
        os.environ["DESKSTACK_RUN"] = str(self.begin_loop_run())
        for argv, stdin in self.writes():
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv, stdin=stdin)[0], 0, self.said)
        self.assertEqual([b["store"] for b in self.cli("status")[1]["batches"]], ["calendar", "mail"])

    def test_a_run_does_not_write_for_another_one(self):
        other = self.begin_loop_run()
        os.environ["DESKSTACK_RUN"] = str(lease.acquire("L4", 15)["run"])
        self.assert_every_write_is_refused(other)

    def test_a_save_that_waits_for_its_input_holds_up_no_loop(self):
        number = self.begin_loop_run()
        os.environ["DESKSTACK_RUN"] = str(number)

        class Input(io.StringIO):
            def read(self, *args):
                lease.finish("L1", number, "failed")  # needs the lock of the loop
                return super().read(*args)

        (argv, event) = list(self.writes())[1]
        out = io.StringIO()
        with mock.patch("sys.stdin", Input(event)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(ingest.main(list(argv)), 3)


class HarnessL1Test(IngestCase):
    """Loop L1 over ingested data."""

    def tick(self):
        (self.home / "config.json").write_text(json.dumps({"connector": "harness"}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = l1_cmd.main(["tick", "--date", "2027-01-13"])
        return code, json.loads(out.getvalue())

    def test_harness_never_falls_back_to_fake(self):
        self.home.mkdir()
        code, out = self.tick()
        self.assertEqual((code, out["missing_sources"]), (1, ["calendar"]))
        for store in connectors.STORES:
            with self.subTest(store=store), self.assertRaises(connectors.ConnectorUnavailable):
                self.open(store)

    def test_an_ingested_meeting_reaches_the_triage(self):
        self.begin()
        self.save(CALENDAR, calendar_answer(event()), {"startTime": "2027-01-12T00:00:00", "endTime": "2027-01-14T00:00:00"})
        self.save(SEARCH, search_answer(("t1", 1, [message()])))
        code, out = self.tick()
        self.assertEqual(code, 0, out)
        self.assertEqual([r["title"] for r in out["triage"]], ["Kite 公開判断"])
        self.assertEqual(out["missing_sources"], ["chat", "docs", "linear"])


class HookTest(IngestCase):
    """The plugin's PostToolUse hook: only the session that holds the turn of a loop keeps what it reads."""

    def setUp(self):
        super().setUp()
        self.home.mkdir(mode=0o700)
        (self.home / "config.json").write_text(json.dumps(self.CONFIG))
        self.run_ = begin_loop("owner")

    def read(self, session="owner", run=None, **changes):
        event = {"hook_event_name": "PostToolUse", "session_id": session, "tool_name": CALENDAR, "tool_input": {},
                 "tool_response": json.dumps(calendar_answer()), **changes}
        return run_hook(event, DESKSTACK_RUN=run and str(run))

    def kept(self, run=None):
        return self.batch("calendar", run or self.run_)

    def test_only_the_session_that_began_the_run_keeps_its_reads(self):
        self.assertEqual(self.read("other"), ([0], [], ""))
        self.assertIsNone(self.kept())
        self.assertEqual(self.read("owner"), ([0], [], ""))
        self.assertEqual(self.kept()["status"], "complete")

    def test_an_unattended_run_keeps_the_reads_of_its_own_session_only(self):
        lease.finish("L1", self.run_, "succeeded")
        run = lease.acquire("L1", 15)["run"]
        self.begin(run, 15)
        self.read("owner")
        self.assertIsNone(self.kept(run))
        self.assertEqual(self.read("timer", run=run), ([0], [], ""))
        self.assertEqual(self.kept(run)["status"], "complete")

    def test_what_a_session_prints_gives_it_no_turn(self):
        shown = {"loop": "L1", "run": self.run_, "expires_at": "2099-01-01T00:00:00+09:00"}
        run_hook({"hook_event_name": "PostToolUse", "session_id": "other", "tool_name": "Bash",
                  "tool_input": {"command": "deskstack loops begin L1"},
                  "tool_response": {"stdout": json.dumps(shown, indent=2), "stderr": "", "interrupted": False}})
        self.read("other")
        self.assertIsNone(self.kept())

    def test_a_run_that_ended_or_was_replaced_keeps_nothing_more(self):
        old = self.run_
        lease.finish("L1", old, "succeeded")
        for replaced in (False, True):
            if replaced:
                begin_loop("next")
            with self.subTest(replaced=replaced):
                codes, _, said = self.read(run=old)
                self.assertEqual((codes, "GT27" in said), ([1], True))
                self.assertEqual(self.read("owner"), ([0], [], ""))
                self.assertIsNone(self.kept(old))

    def test_a_failed_call_is_a_failed_read(self):
        event = {"hook_event_name": "PostToolUseFailure", "error": "SECRET"}
        codes, _, said = self.read(**event)
        self.assertEqual((codes, self.kept()["reason"]), ([1], "tool_error"))
        self.assertNotIn("SECRET", said)

    def test_the_hook_is_registered_for_every_tool_that_ingest_knows(self):
        groups = json.loads((REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        for event in ("PostToolUse", "PostToolUseFailure"):
            for tool in harness.TOOLS:
                self.assertTrue(any(re.fullmatch(group["matcher"], tool) for group in groups[event]), (event, tool))


if __name__ == "__main__":
    unittest.main()

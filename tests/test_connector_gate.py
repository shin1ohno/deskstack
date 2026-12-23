"""GT05: connectors are read-only (store, list, get only). Ingest and the harness connector.

The source answers below are fictional (Sample Co.) and have the shape the
real Calendar, Gmail and Linear connectors returned on 2026-12-23.
"""

import contextlib
import io
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from deskstack import connectors, contracts
from deskstack.commands import ingest
from deskstack.commands import l1 as l1_cmd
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
        return self.cli("save", "--run", str(run), stdin=json.dumps(hook, ensure_ascii=False))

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
        query = {"query": "in:inbox", "pageSize": 1}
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
        self.save(SEARCH, "Error", {"query": "in:inbox"})
        self.save(SEARCH, {}, {"query": "in:inbox"})
        self.assertEqual(self.batch("mail")["status"], "complete")

    def test_one_failed_read_beside_a_good_one_is_incomplete(self):
        self.save(SEARCH, search_answer(("t1", 1, [message()])), {"query": "in:inbox"})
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
        self.assertIsNone(self.open("mail").get("mail:none"))
        known = self.records("mail")[0]
        self.assertEqual(self.open("mail").get(known["id"]), known)

    def test_linear_pages(self):
        view = {"view": {"type": "MyActivity"}, "limit": 1}
        self.save(ISSUES, {"issues": [issue(1)], "page": {"offset": 0, "count": 1, "hasMore": True}}, view)
        self.assertEqual(self.batch("linear")["status"], "truncated")
        self.save(ISSUES, {"issues": [issue(2)], "page": {"offset": 1, "count": 1, "hasMore": False}},
                  {**view, "skip": 1})
        self.assertEqual((self.batch("linear")["status"], self.batch("linear")["count"]), ("complete", 2))
        # An older answer has a total instead of hasMore.
        self.save(ISSUES, {"issues": [issue(3)], "page": {"offset": 0, "count": 1}, "totalCount": 9},
                  {"view": {"type": "All"}})
        self.assertEqual(self.batch("linear")["status"], "truncated")

    def test_the_batch_names_the_period_that_was_asked_for(self):
        self.save(CALENDAR, calendar_answer(), {"startTime": "2027-01-12T00:00:00", "endTime": "2027-01-14T00:00:00"})
        self.assertEqual(self.batch("calendar")["range"],
                         {"since": "2027-01-12T00:00:00+09:00", "until": "2027-01-14T00:00:00+09:00"})
        self.save(SEARCH, {}, {"query": "in:inbox newer_than:2d"})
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
        for path in (outside, link, self.session / "tool-results" / ".." / ".." / ".." / "elsewhere" / "answer.txt"):
            with self.subTest(path=path.name):
                self.save(SEARCH, self.note(path), transcript_path=self.transcript)
                self.assertEqual(self.batch("mail")["reason"], "unreadable")

    def test_an_event_given_as_an_argument_cannot_name_a_file(self):
        path = self.saved_file(self.session / "tool-results")
        hook = {"tool_name": SEARCH, "tool_input": {}, "tool_response": self.note(path),
                "transcript_path": self.transcript}
        self.cli("save", "--run", "1", "--event", json.dumps(hook))
        self.assertEqual(self.batch("mail")["reason"], "unreadable")
        self.cli("save", "--run", "1", "--event", json.dumps({**hook, "tool_response": self.text}))
        self.assertEqual(len(self.records("mail")), 1)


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
        self.save(ISSUES, {"issues": rows, "page": {"offset": 0, "count": len(rows)}})
        states = {r["source_id"]: r["data"]["state"] for r in self.records("linear")}
        self.assertEqual([states[r["id"]] for r in rows], list(expected.values()))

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
        self.assertEqual([r["source_id"] for r in self.records("calendar", connectors.Query(limit=1))], ["a"])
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
        hook = {"tool_name": SEARCH, "tool_input": {"query": local},
                "tool_response": json.dumps(search_answer((local, 1, [message(local, local)])))}
        with contextlib.redirect_stdout(io.StringIO()):
            if ingest.main(["save", "--run", "1", "--event", json.dumps(hook)]):
                sys.exit(1)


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
        self.save(CALENDAR, calendar_answer(event()))
        self.save(SEARCH, search_answer(("t1", 1, [message()])))
        code, out = self.tick()
        self.assertEqual(code, 0, out)
        self.assertEqual([r["title"] for r in out["triage"]], ["Kite 公開判断"])
        self.assertEqual(out["missing_sources"], ["chat", "docs", "linear"])


if __name__ == "__main__":
    unittest.main()

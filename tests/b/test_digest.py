"""GT25: notices held while closed are checked against the current state before they are shown (LC-1)."""

import multiprocessing
import unittest

from tests.b.data import OGAWA, ListConnector, StateDir, event, message
from deskstack import clock, digest, notices, store

OPENED = "2027-01-12T18:00:00+09:00"


def queue_five():
    """Five notices gathered while closed; two are resolved by the time the session opens."""
    rows = [
        ("l1:calendar:launch", "明日 10:00 ローンチ判断: ブリーフあり", {"kind": "event_upcoming", "ref": "calendar:launch"}),
        ("l1:calendar:vendor", "明日 17:00 ベンダー説明会: 読むだけ", {"kind": "event_upcoming", "ref": "calendar:vendor"}),
        ("l3:it-20270112-0001", "小川さんの返事待ち", {"kind": "ledger_item_open", "ref": "it-20270112-0001"}),
        ("l3:it-20270112-0002", "森さんの返事待ち", {"kind": "ledger_item_open", "ref": "it-20270112-0002"}),
        ("l2:mail:m-quote", "見積りの依頼が届きました", {"kind": "record_unchanged", "ref": "mail:m-quote"}),
    ]
    for key, line, recheck in rows:
        notices.enqueue("L1", key, notices.state_hash({"line": line}), "evening", line, recheck)


def connectors():
    calendar = ListConnector("calendar", [
        event("launch", "2027-01-13T10:00:00+09:00", "2027-01-13T11:00:00+09:00", "ローンチ判断", people=(OGAWA,)),
        event("vendor", "2027-01-13T17:00:00+09:00", "2027-01-13T18:00:00+09:00", "ベンダー説明会",
              people=(OGAWA,), status="cancelled"),
    ])
    mail = ListConnector("mail", [message("m-quote", "2027-01-12T10:30:00+09:00", OGAWA, "見積りをお願いします")])
    return {"calendar": calendar, "mail": mail}


LEDGER = {"it-20270112-0001": {"item_id": "it-20270112-0001", "state": "waiting"},
          "it-20270112-0002": {"item_id": "it-20270112-0002", "state": "done"}}


FORK = multiprocessing.get_context("fork")
WAIT = 30  # seconds before a stuck process fails the test


class SlowCalendar(ListConnector):
    """Makes every process read the queue before one of them tells a notice."""

    def __init__(self, records, barrier):
        super().__init__("calendar", records)
        self._barrier = barrier

    def get(self, record_id):
        self._barrier.wait(timeout=WAIT)
        return super().get(record_id)


def open_session(barrier, results):
    """Child process: a session that opens and shows what was queued."""
    calendar = SlowCalendar(connectors()["calendar"].records, barrier)
    results.put(digest.flush(clock.parse(OPENED), {"calendar": calendar}, {})["lines"])


class FlushTest(unittest.TestCase):
    def test_sessions_that_open_together_show_a_notice_once(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            notices.enqueue("L1", "l1:calendar:launch", notices.state_hash({"n": 1}), "evening", "明日の会議",
                            {"kind": "event_upcoming", "ref": "calendar:launch"})
            barrier, results = FORK.Barrier(5), FORK.Queue()
            children = [FORK.Process(target=open_session, args=(barrier, results)) for _ in range(5)]
            for child in children:
                child.start()
            shown = [results.get(timeout=WAIT) for _ in children]
            for child in children:
                child.join(timeout=WAIT)
            self.assertEqual(sorted(len(lines) for lines in shown), [0, 0, 0, 0, 2])  # a heading and the notice
            self.assertEqual(notices.pending(), [])

    def test_resolved_items_are_dropped_and_the_rest_shown_once(self):
        with StateDir("2027-01-12T11:00:00+09:00") as state:
            queue_five()
            state  # noqa: B018
            out = digest.flush(clock.parse(OPENED), connectors(), LEDGER)
            self.assertEqual([e["subject_key"] for e in out["shown"]],
                             ["l1:calendar:launch", "l3:it-20270112-0001", "l2:mail:m-quote"])
            self.assertEqual(sorted((d["entry"]["subject_key"], d["reason"]) for d in out["dropped"]),
                             [("l1:calendar:vendor", "resolved"), ("l3:it-20270112-0002", "resolved")])
            self.assertEqual(len(out["lines"]), 4)
            self.assertIn("3 件", out["lines"][0])
            self.assertEqual(notices.pending(), [])
            self.assertEqual(len(store.read_all("notices")), 3)
            again = digest.flush(clock.parse(OPENED), connectors(), LEDGER)
        self.assertEqual(again["lines"], [])

    def test_a_record_that_changed_after_queueing_is_superseded(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            queue_five()
            changed = connectors()
            changed["mail"].records[0]["updated_at"] = "2027-01-12T12:00:00+09:00"
            out = digest.flush(clock.parse(OPENED), changed, LEDGER)
        self.assertIn(("l2:mail:m-quote", "superseded"),
                      [(d["entry"]["subject_key"], d["reason"]) for d in out["dropped"]])

    def test_an_issue_closed_after_queueing_is_resolved(self):
        from tests.b.data import issue
        closed = issue("i-9", "2027-01-05T10:00:00+09:00", "週報テンプレート")
        closed["updated_at"] = "2027-01-12T09:30:00+09:00"
        closed["data"]["state"] = "done"
        with StateDir("2027-01-12T04:00:00+09:00"):
            notices.enqueue("L4", "l4:linear:i-9", notices.state_hash({"n": 1}), "on_open", "期限が近い",
                            {"kind": "record_unchanged", "ref": "linear:i-9"})
            out = digest.flush(clock.parse(OPENED), {"linear": ListConnector("linear", [closed])}, {})
        self.assertEqual([(d["entry"]["subject_key"], d["reason"]) for d in out["dropped"]],
                         [("l4:linear:i-9", "resolved")])

    def test_a_meeting_that_has_started_is_resolved(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            queue_five()
            out = digest.flush(clock.parse("2027-01-13T10:30:00+09:00"), connectors(), LEDGER)
        self.assertIn(("l1:calendar:launch", "resolved"),
                      [(d["entry"]["subject_key"], d["reason"]) for d in out["dropped"]])

    def test_an_unreadable_store_is_shown_as_unchecked_not_dropped(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            queue_five()
            only_calendar = {"calendar": connectors()["calendar"]}
            out = digest.flush(clock.parse(OPENED), only_calendar, LEDGER)
        self.assertEqual([e["subject_key"] for e in out["unchecked"]], ["l2:mail:m-quote"])
        self.assertTrue(any(line.endswith("（今の状態は未確認）") for line in out["lines"]))

    def test_an_older_notice_about_the_same_subject_is_superseded(self):
        with StateDir("2027-01-12T10:00:00+09:00") as _:
            recheck = {"kind": "always"}
            notices.enqueue("L1", "l1:calendar:launch", notices.state_hash({"n": 1}), "evening", "古い", recheck)
            notices.enqueue("L1", "l1:calendar:launch", notices.state_hash({"n": 2}), "evening", "新しい", recheck)
            out = digest.flush(clock.parse(OPENED), {}, {})
        self.assertEqual(out["lines"][1:], ["新しい"])
        self.assertEqual([d["reason"] for d in out["dropped"]], ["superseded"])

    def test_already_told_in_an_open_session_is_not_shown_again(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            digest_value = notices.state_hash({"n": 1})
            notices.enqueue("L1", "l1:calendar:launch", digest_value, "evening", "明日の会議", {"kind": "always"})
            notices.record("L1", "l1:calendar:launch", digest_value, "evening", "明日の会議")
            out = digest.flush(clock.parse(OPENED), {}, {})
        self.assertEqual((out["lines"], [d["reason"] for d in out["dropped"]]), ([], ["already_notified"]))


if __name__ == "__main__":
    unittest.main()

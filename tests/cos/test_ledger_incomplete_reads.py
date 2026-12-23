"""`ledger.recheck_awaiting` over a mail store that was read only in part (contracts/connector.md rule 5)."""

import os
import tempfile
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import clock, ids, ledger
from deskstack.connectors.base import ConnectorIncomplete, ConnectorUnavailable, ReadOnlyConnector

ASKED = "2027-01-07T10:30:00+09:00"
NOW = "2027-01-12T10:00:00+09:00"


def mail(local_id, sender, at):
    return {"v": 1, "id": f"mail:{local_id}", "store": "mail", "kind": "message", "title": "集計の件", "at": at,
            "updated_at": at, "people": {"from": {"person_id": sender, "display": sender}},
            "links": [{"rel": "self", "url": f"https://mail.sample.example/{local_id}"}],
            "body": {"role": "data", "text": ""},
            "data": {"thread_id": "t-1", "sent_by_self": sender == "p-self", "direct_to_self": True,
                     "automated": False}}


class PartialMail(ReadOnlyConnector):
    """Mail read from `read_from` on. It answers as the harness connector does."""

    store = "mail"

    def __init__(self, records, read_from=None, reason=None):
        self._records, self._read_from, self._reason = records, read_from, reason

    def list(self, query):
        found = [r for r in self._records if query.since is None or clock.parse(r["updated_at"]) >= query.since]
        if self._reason:
            raise ConnectorIncomplete("mail", self._reason, found)
        if self._read_from and query.since and query.since < clock.parse(self._read_from):
            raise ConnectorIncomplete("mail", "not_covered", found)
        return found

    def get(self, record_id):
        for record in self._records:
            if record["id"] == record_id:
                return record
        raise ConnectorIncomplete("mail", "not_covered", [])


class SignedOutMail(ReadOnlyConnector):
    store = "mail"

    def list(self, query):
        raise ConnectorUnavailable("mail", "tool_error")

    def get(self, record_id):
        raise ConnectorUnavailable("mail", "tool_error")


class IncompleteMailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name, "DESKSTACK_NOW": NOW,
                                                "DESKSTACK_SEED": "1"})
        self.env.start()
        ids.reset()
        self.item = self.waiting("mail:ask")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
        ids.reset()

    def waiting(self, ref):
        return ledger.open_item("awaiting_reply", "集計", counterpart="p-mori-ken", since=ASKED,
                                source={"kind": "record", "ref": ref})

    def assert_still_waiting_and_unread(self, checked, reason):
        item = ledger.fold()[self.item]
        self.assertFalse(item["closed"])
        self.assertNotIn("seen_at", item)  # the owner must not see a check that did not happen
        self.assertEqual(checked, [{"item_id": self.item, "reply": None, "seen_at": None, "unread": reason}])

    def test_a_reply_among_the_records_that_were_read_closes_the_item(self):
        store = PartialMail([mail("ask", "p-self", ASKED), mail("ack", "p-mori-ken", "2027-01-12T09:15:00+09:00")],
                            reason="more_pages")
        checked = ledger.recheck_awaiting(store)
        self.assertEqual([c["reply"] for c in checked], ["mail:ack"])
        self.assertEqual(ledger.fold()[self.item]["close_reason"], "reply_received")

    def test_no_reply_in_a_partial_read_is_not_a_checked_item(self):
        store = PartialMail([mail("ask", "p-self", ASKED)], reason="more_pages")
        self.assert_still_waiting_and_unread(ledger.recheck_awaiting(store), "more_pages")

    def test_a_read_that_starts_after_the_question_does_not_show_that_no_reply_came(self):
        store = PartialMail([mail("ask", "p-self", ASKED)], read_from="2027-01-11T00:00:00+09:00")
        self.assert_still_waiting_and_unread(ledger.recheck_awaiting(store), "not_covered")

    def test_a_question_that_was_not_read_leaves_its_item_and_checks_the_next(self):
        other = self.waiting("mail:other")
        store = PartialMail([mail("other", "p-self", ASKED), mail("ack", "p-mori-ken", "2027-01-12T09:15:00+09:00")])
        checked = {c["item_id"]: c for c in ledger.recheck_awaiting(store)}
        self.assertEqual(checked[self.item]["unread"], "not_covered")
        self.assertFalse(ledger.fold()[self.item]["closed"])
        self.assertTrue(ledger.fold()[other]["closed"])

    def test_a_store_that_stopped_answering_leaves_the_item(self):
        self.assert_still_waiting_and_unread(ledger.recheck_awaiting(SignedOutMail()), "tool_error")

    def test_a_complete_read_without_a_reply_marks_the_item_as_checked(self):
        checked = ledger.recheck_awaiting(PartialMail([mail("ask", "p-self", ASKED)], read_from=ASKED))
        self.assertEqual(ledger.fold()[self.item]["seen_at"], NOW)
        self.assertEqual(checked, [{"item_id": self.item, "reply": None, "seen_at": NOW}])


if __name__ == "__main__":
    unittest.main()

"""GT21: only a place where something was decided is a source; the log is append-only."""

from tests.a import HomeTestCase
from deskstack import decisions, store

CONVERSATION = {"kind": "conversation", "ref": "session:2027-01-12T10:05"}


class DecisionsTest(HomeTestCase):
    def test_decision_from_the_conversation_is_recorded(self):
        line = decisions.record("見積りは方針 B", "納期を優先", "p-self", CONVERSATION,
                                review_on="2027-01-19T09:00:00+09:00")
        self.assertEqual(store.read_all("decisions"), [line])

    def test_options_document_is_refused_as_source(self):  # GT21
        with self.assertRaises(decisions.SourceRefused):
            decisions.record("見積りは方針 B", "案の一覧より", "p-self",
                             {"kind": "options_doc", "ref": "docs:d-0007"})
        self.assertEqual(store.read_all("decisions"), [])

    def test_record_source_is_refused(self):  # GT21: a mail or doc only reports
        with self.assertRaises(decisions.SourceRefused):
            decisions.record("方針 B", "メールに書いてあった", "p-self",
                             {"kind": "record", "ref": "mail:m-0001"})

    def test_existing_lines_stay_byte_identical(self):
        decisions.record("一つ目", "理由", "p-self", CONVERSATION)
        before = store.path("decisions").read_bytes()
        decisions.record("二つ目", "理由", "p-self", CONVERSATION)
        self.assertTrue(store.path("decisions").read_bytes().startswith(before))

    def test_correction_needs_a_category(self):
        with self.assertRaises(ValueError):
            decisions.record("呼び方を直す", "訂正", "p-self", CONVERSATION, kind="correction")
        decisions.record("呼び方を直す", "訂正", "p-self", CONVERSATION, kind="correction",
                         category="naming")
        self.assertEqual(len(decisions.entries("correction")), 1)
        self.assertEqual(decisions.entries("decision"), [])

    def test_due_for_review_picks_today(self):
        decisions.record("今日見直す", "r", "p-self", CONVERSATION,
                         review_on="2027-01-12T09:00:00+09:00")
        decisions.record("来週見直す", "r", "p-self", CONVERSATION,
                         review_on="2027-01-19T09:00:00+09:00")
        self.assertEqual([d["decision"] for d in decisions.due_for_review()], ["今日見直す"])

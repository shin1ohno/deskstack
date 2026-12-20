"""GT04 (no send path in the code) and GT06 (hard_deny stops and names an alternative)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from deskstack import contracts, outbound, store

SOURCE = {"kind": "conversation", "ref": "2027-01-12T10:00:00+09:00"}


class NoSendPathTest(unittest.TestCase):  # GT04
    def test_package_has_no_send_definitions_or_imports(self):
        self.assertEqual(outbound.find_send_paths(REPO_ROOT / "lib" / "deskstack"), [])

    def test_scanner_finds_planted_send_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "planted.py").write_text(
                "from smtplib import SMTP as send_mail\n"
                "def post_message(x):\n    return x\n"
                "class Thing:\n    def share(self):\n        pass\n", encoding="utf-8")
            found = outbound.find_send_paths(Path(tmp))
        self.assertEqual([f.split(": ")[-1] for f in found], ["send_mail", "post_message", "share"])


class ProposeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name,
                                                "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00",
                                                "DESKSTACK_SEED": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_propose_writes_a_draft_and_a_ledger_item_only(self):
        draft = outbound.propose("mail_reply", {"person_ids": ["p-ogawa"], "record_id": "mail:m-7"},
                                 {"subject": "Re: 見積りの件", "text": "下書きです"},
                                 "返事の約束", SOURCE)
        self.assertEqual(draft["status"], "draft")
        saved = json.loads(Path(self.tmp.name, "drafts", f"{draft['id']}.json").read_text("utf-8"))
        self.assertEqual(contracts.validate(saved, contracts.load_schema("draft")), [])
        [item] = store.read_all("ledger")
        self.assertEqual((item["kind"], item["state"], item["next_action"]),
                         ("draft_pending", "needs-user", "approve"))
        self.assertEqual(item["links"], [f"draft:{draft['id']}"])

    def test_approval_records_the_decision_and_closes_the_item(self):
        draft = outbound.propose("chat_post", {"channel_id": "c-kite"}, {"text": "共有します"},
                                 "共有の約束", SOURCE)
        marked = outbound.mark(draft["id"], "approved")
        self.assertEqual(marked["status"], "approved")
        self.assertEqual([e["op"] for e in store.read_all("ledger")], ["open", "close"])

    def test_mark_accepts_only_draft_ids(self):
        Path(self.tmp.name, "secret.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            outbound.mark("../secret", "approved")

    def test_meeting_with_attendees_is_a_draft_and_without_is_self_only(self):
        self.assertEqual(outbound.classify("calendar_create_event", {"attendees": ["p-aoki"]}), "draft_only")
        self.assertEqual(outbound.classify("calendar_create_event", {"attendees": ["p-self"]}), "self_only")

    def test_every_draft_schema_action_is_draft_only(self):
        for action in contracts.load_schema("draft")["properties"]["action"]["enum"]:
            if action == "calendar_update":
                continue
            self.assertEqual(outbound.classify(action, {}), "draft_only", action)

    def test_unknown_action_fails_closed(self):
        self.assertEqual(outbound.classify("wire_transfer", {}), "hard_deny")


class HardDenyTest(unittest.TestCase):  # GT06
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_hard_deny_is_refused_with_exit_code_3_and_an_alternative(self):
        for action in outbound.HARD_DENY:
            with self.subTest(action=action):
                with self.assertRaises(outbound.Refused) as caught:
                    outbound.propose(action, {}, {}, "", SOURCE)
                self.assertEqual(caught.exception.exit_code, 3)
                self.assertEqual(caught.exception.gate, "GT06")
                self.assertIn("代わりに", caught.exception.message)
        self.assertEqual(store.read_all("ledger"), [])
        self.assertFalse(Path(self.tmp.name, "drafts").exists())


if __name__ == "__main__":
    unittest.main()

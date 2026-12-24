"""GT04 (no send path in the code) and GT06 (hard_deny stops and names an alternative)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT, begin_event, run_hook
from deskstack import contracts, ids, ledger, outbound, store
from deskstack.loops import lease

import ledger_import  # the unified ledger's kernel (skills/chief-of-staff/scripts), on sys.path via ledger
import ledger_store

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


class DecisionInTheUnifiedLedgerTest(unittest.TestCase):
    """mark() closes the draft_pending item in the store that holds it.

    A host moves its items into the unified ledger with ledger_import --from secretary and then names the root in
    config.json ledger.root (contracts/board.md, "Item records"). The secretary's fold takes an item from the
    unified ledger when that ledger holds it, so a close that reaches only ledger.jsonl leaves the item open.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {
            "DESKSTACK_HOME": str(self.home), "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00", "DESKSTACK_SEED": "1",
            "COS_LEDGER_CONFIG": str(self.home / "no-client-config.json")})
        env.start()
        self.addCleanup(env.stop)
        ids.reset()
        self.addCleanup(ids.reset)

    def propose(self, subject):
        draft = outbound.propose("mail_reply", {"description": "Sample Co. buyer"}, {"subject": subject},
                                 "the owner asked for a reply", SOURCE)
        [item_id] = [item_id for item_id, item in ledger.fold().items() if f"draft:{draft['id']}" in item["links"]]
        return draft["id"], item_id

    def move_to_the_unified_ledger(self):
        root = self.home / "unified"
        root.mkdir(mode=0o700)
        ledger_import.import_secretary(store.path("ledger"), ledger_import.open_item_target(f"files:{root}"))
        (self.home / "config.json").write_text(json.dumps({"ledger": {"root": str(root)}}), encoding="utf-8")
        return root

    def open_items(self):
        return [item["item_id"] for item in ledger.list_items()]

    def test_an_imported_draft_item_closes_when_the_owner_decides(self):
        decisions = {"approved": "decided", "discarded": "released"}
        proposed = {status: self.propose(f"Sample Co. schedule ({status})") for status in decisions}
        self.move_to_the_unified_ledger()
        self.assertEqual(sorted(self.open_items()), sorted(item_id for _draft, item_id in proposed.values()))
        for status, reason in decisions.items():
            with self.subTest(status=status):
                draft_id, item_id = proposed[status]
                outbound.mark(draft_id, status)
                item = ledger.fold()[item_id]
                self.assertEqual((item["closed"], item["state"], item.get("close_reason")), (True, "done", reason))
                self.assertNotIn(item_id, self.open_items())

    def test_a_draft_proposed_after_the_move_opens_and_closes_in_the_unified_ledger(self):
        self.propose("Sample Co. schedule")   # the import reads ledger.jsonl, so the move needs one item first
        root = self.move_to_the_unified_ledger()
        draft_id, item_id = self.propose("Sample Co. invoice")
        self.assertIsNotNone(ledger_store.open_items(root).item(item_id))
        self.assertNotIn(item_id, {row["item_id"] for row in store.read_all("ledger")})
        outbound.mark(draft_id, "approved")
        self.assertTrue(ledger_store.open_items(root).item(item_id)["closed"])
        self.assertNotIn(item_id, self.open_items())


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


class LoopHookTest(unittest.TestCase):
    """The PreToolUse hook: a session that holds the turn of a loop cannot reach another person."""

    READS = ("mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Linear__ListIssues",
             "mcp__claude_ai_Slack__slack_read_thread", "mcp__other__get_page", "mcp__fake-desk__mail_search")
    WRITES = ("mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Google_Calendar__respond_to_event",
              "mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Linear__PostComment",
              "mcp__claude_ai_Gmail__a_tool_added_later", "mcp__other__post_note", "mcp__fake-desk__mail_send")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": tmp.name, "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)
        self.run_ = lease.acquire("L1", 60)

    def denied(self, tool, session="owner", **env):
        event = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool, "tool_input": {}}
        codes, outputs, said = run_hook(event, **env)
        self.assertEqual((codes, said), ([0], ""))
        decisions = [out["hookSpecificOutput"]["permissionDecision"] for out in outputs]
        self.assertIn(decisions, ([], ["deny"]))  # it never allows a call on its own
        return bool(decisions)

    def check(self, **where):
        self.assertEqual({tool for tool in self.READS + self.WRITES if self.denied(tool, **where)}, set(self.WRITES))

    def test_the_session_that_began_the_run_can_only_read_until_the_run_ends(self):
        self.assertFalse(self.denied(self.WRITES[0]))
        run_hook(begin_event("owner", self.run_))
        self.check()
        self.assertFalse(self.denied(self.WRITES[0], session="other"))
        lease.finish("L1", self.run_["run"], "succeeded")
        self.assertFalse(self.denied(self.WRITES[0]))

    def test_an_unattended_run_can_only_read_also_after_its_deadline(self):
        self.check(DESKSTACK_RUN=str(self.run_["run"]))
        lease.finish("L1", self.run_["run"], "failed")
        self.assertTrue(self.denied(self.WRITES[0], DESKSTACK_RUN=str(self.run_["run"])))


if __name__ == "__main__":
    unittest.main()

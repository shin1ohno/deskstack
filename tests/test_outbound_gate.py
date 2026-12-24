"""GT04 (no send path in the code) and GT06 (hard_deny stops and names an alternative)."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT, begin_loop, load_script, run_hook
from deskstack import contracts, ids, ledger, outbound, store
from deskstack.loops import lease

import ledger_import  # the unified ledger's kernel (skills/chief-of-staff/scripts), on sys.path via ledger
import ledger_store

WAIT = 30  # seconds before a stuck check fails the test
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
        self.assertEqual([f.split(": ")[-1] for f in found], ["send_mail", "connects with smtplib", "post_message", "share"])

    def planted(self, text, name="planted.py"):
        """The lines of `text` that the gate reports."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, name).write_text(text, encoding="utf-8")
            return sorted({int(found.split(":")[1]) for found in outbound.find_send_paths(Path(tmp))})

    def test_a_connection_is_found_whatever_the_function_is_called(self):
        for text in ("import urllib.request", "from urllib import request", "import urllib", "import http.client as h",
                     "from http.client import HTTPSConnection", "import socket", "from smtplib import SMTP", "import ssl",
                     "import asyncio", "import requests", "import webbrowser",
                     "import importlib\nimportlib.import_module('smtplib')", "__import__('socket')",
                     "def notify():\n    import urllib.request\n    urllib.request.urlopen('https://sample.example')"):
            with self.subTest(text=text):
                self.assertNotEqual(self.planted(text), [])
        self.assertEqual(self.planted("from urllib.parse import urlsplit\nimport urllib.error\nimport json\n"), [])

    def test_a_started_program_is_found_unless_it_is_listed(self):
        text = ("import os\nimport subprocess\nimport subprocess as sp\nfrom subprocess import run\n"
                "def publish(argv):\n"
                "    subprocess.run(['curl', '-d', 'x', 'https://sample.example'])\n"  # line 6
                "    sp.Popen(argv)\n"
                "    run('curl https://sample.example', shell=True)\n"
                "    subprocess.run(['ruby', 'x.rb'], executable='curl')\n"
                "    os.system('curl https://sample.example')\n"
                "    os.execvp('curl', argv)\n"
                "    start = subprocess.check_output\n"                             # line 12
                "    subprocess.run(args=['ruby', 'x.rb'])\n"
                "    subprocess.run(['ruby', 'x.rb'])\n"
                "def watch(process: subprocess.Popen) -> subprocess.Popen:\n    return process\n")
        self.assertEqual(self.planted(text), list(range(6, 13)))

    def test_every_exception_is_still_needed(self):
        """Without the list of reviewed starts the gate reports exactly the starts on that list."""
        with mock.patch.object(outbound, "REVIEWED_STARTS", {}):
            found = outbound.find_send_paths(REPO_ROOT / "lib" / "deskstack")
        self.assertEqual({(f.split(":")[0], f.split(" in ")[-1]) for f in found}, set(outbound.REVIEWED_STARTS))

    def test_the_hooks_and_the_monitor_have_no_send_path(self):
        for folder in ("hooks", "monitors"):
            with self.subTest(folder=folder):
                found = [f for f in outbound.find_send_paths(REPO_ROOT / folder) if "starts a program" not in f]
                self.assertEqual(found, [])

    def test_the_kernel_connects_only_in_the_modules_of_the_contract(self):
        """The secretary loads the ledger kernel, so its connections count too (contracts/outbound.md)."""
        connecting = outbound.kernel_connections(REPO_ROOT / "lib" / "deskstack", ledger.KERNEL)
        self.assertEqual(connecting, sorted(outbound.KERNEL_CONNECTIONS))
        contract = (REPO_ROOT / "contracts" / "outbound.md").read_text(encoding="utf-8")
        for name in connecting:
            self.assertIn(f"`{name}`", contract)

    def test_a_connection_of_a_kernel_module_is_found_through_its_importers(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, kernel = Path(tmp, "lib"), Path(tmp, "kernel")
            lib.mkdir()
            kernel.mkdir()
            (lib / "a.py").write_text("import ledger_one\n", encoding="utf-8")
            (kernel / "ledger_one.py").write_text("def f():\n    from ledger_two import g\n", encoding="utf-8")
            (kernel / "ledger_two.py").write_text("import urllib.request\n", encoding="utf-8")
            (kernel / "not_loaded.py").write_text("import socket\n", encoding="utf-8")
            self.assertEqual(outbound.kernel_connections(lib, kernel), ["ledger_two.py"])

    def test_the_readme_names_the_one_copy_that_leaves_the_host(self):
        readme = " ".join((REPO_ROOT / "README.md").read_text(encoding="utf-8").split())
        self.assertNotIn("no code path that sends anything", readme)
        self.assertIn("contracts/outbound.md", readme)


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
             "mcp__claude_ai_Slack__slack_read_thread", "mcp__fake-desk__mail_search")
    WRITES = ("mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Google_Calendar__respond_to_event",
              "mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Linear__PostComment",
              "mcp__claude_ai_Gmail__a_tool_added_later", "mcp__other__post_note", "mcp__other__get_or_create_page",
              "mcp__other__get_page", "mcp__fake-desk__mail_send")
    SEND = WRITES[0]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": tmp.name, "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)

    def reasons(self, tool, session="owner", **env):
        """Why the hook denies a call, as a list of one text; empty when it does not."""
        event = {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool, "tool_input": {}}
        codes, outputs, _ = run_hook(event, **env)
        self.assertEqual(codes, [0])
        decisions = [out["hookSpecificOutput"]["permissionDecision"] for out in outputs]
        self.assertIn(decisions, ([], ["deny"]))  # it never allows a call on its own
        return [out["hookSpecificOutput"]["permissionDecisionReason"] for out in outputs]

    def denied(self, tool, session="owner", **env):
        return bool(self.reasons(tool, session, **env))

    def check(self, **where):
        self.assertEqual({tool for tool in self.READS + self.WRITES if self.denied(tool, **where)}, set(self.WRITES))

    def test_the_session_that_began_the_run_can_only_read_until_the_run_ends(self):
        self.assertFalse(self.denied(self.SEND))
        run = begin_loop("owner")
        self.check()
        self.assertFalse(self.denied(self.SEND, session="other"))
        lease.finish("L1", run, "succeeded")
        self.assertFalse(self.denied(self.SEND))

    def test_the_deadline_does_not_open_the_session_but_the_next_run_does(self):
        begin_loop("owner")
        os.environ["DESKSTACK_NOW"] = "2027-01-12T13:00:00+09:00"
        self.assertTrue(self.denied(self.SEND))
        begin_loop("next")
        self.assertEqual((self.denied(self.SEND), self.denied(self.SEND, session="next")), (False, True))

    def test_the_denial_names_the_command_that_opens_the_session_again(self):
        run = begin_loop("owner")
        os.environ["DESKSTACK_NOW"] = "2027-01-12T13:00:00+09:00"
        [reason] = self.reasons(self.SEND)
        [command] = re.findall(r"`deskstack (loops end [^`]*)`", reason)
        self.assertEqual(command, f"loops end L1 --run {run}")
        subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), *command.split(), "--failed"],
                       check=True, capture_output=True)
        self.assertFalse(self.denied(self.SEND))

    def test_an_unattended_run_is_not_told_to_end_its_run(self):
        run = lease.acquire("L1", 15)["run"]
        [reason] = self.reasons(self.SEND, DESKSTACK_RUN=str(run))
        self.assertNotIn("loops end", reason)

    def test_an_unattended_run_can_only_read_and_closes_no_other_session(self):
        run = lease.acquire("L1", 15)["run"]
        self.assertFalse(self.denied(self.SEND))
        self.check(DESKSTACK_RUN=str(run))
        lease.finish("L1", run, "failed")
        self.assertTrue(self.denied(self.SEND, DESKSTACK_RUN=str(run)))

    def test_a_binding_that_cannot_be_read_closes_the_sessions_it_may_name_until_the_deadline(self):
        run = begin_loop("owner")
        for text in ("", "{", "[]", '{"session": 7}'):
            (self.home / "sessions" / f"{run}.json").write_text(text)
            with self.subTest(text=text):
                self.assertTrue(self.denied(self.SEND))
                self.assertFalse(self.denied(self.READS[0]))
        os.environ["DESKSTACK_NOW"] = "2027-01-12T13:00:00+09:00"
        self.assertFalse(self.denied(self.SEND))
        begin_loop("next")  # the broken file does not stop a later binding
        self.assertEqual((self.denied(self.SEND), self.denied(self.SEND, session="next")), (False, True))

    def test_a_run_file_that_cannot_be_read_keeps_its_session_closed(self):
        run = begin_loop("owner")
        (self.home / "runs" / "L1" / f"{run}.json").write_text("")
        self.assertEqual((self.denied(self.SEND), self.denied(self.SEND, session="other")), (True, False))

    def guard(self, session="owner", tool=SEND, **patches):
        """The decision in this process, with parts of the hook replaced."""
        hook = load_script("hooks", "session_hook.py")
        out = io.StringIO()
        with mock.patch.multiple(hook, **patches), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            hook.main(json.dumps({"hook_event_name": "PreToolUse", "session_id": session, "tool_name": tool,
                                  "tool_input": {}}))
        return "deny" in out.getvalue()

    def test_an_error_or_a_slow_check_does_not_let_the_holder_send(self):
        def broken(_tool):
            raise RuntimeError

        def slow(*_args):
            time.sleep(WAIT)

        begin_loop("owner")
        self.assertTrue(self.guard(_is_read=broken))
        self.assertFalse(self.guard("other", _is_read=broken))
        started = time.monotonic()
        self.assertTrue(self.guard(_is_read=slow, GUARD_SECONDS=0.3))
        self.assertTrue(self.guard(_standing=slow, GUARD_SECONDS=0.3))
        self.assertLess(time.monotonic() - started, WAIT)

    def test_a_check_that_always_fails_closes_no_session_when_no_run_is_recent(self):
        def broken(_session):
            raise PermissionError

        self.assertFalse(self.guard(_standing=broken))
        run = begin_loop("next")  # now it may be this session that holds it
        self.assertTrue(self.guard(_standing=broken))
        long_ago = time.time() - 2 * 3600
        os.utime(self.home / "runs" / "L1" / f"{run}.json", (long_ago, long_ago))
        self.assertFalse(self.guard(_standing=broken))

    def test_a_check_that_fails_lets_the_listed_reads_through(self):
        def broken(_session):
            raise PermissionError

        def slow(_session):
            time.sleep(WAIT)

        begin_loop("next")
        for patches in ({"_standing": broken}, {"_standing": slow, "GUARD_SECONDS": 0.3}):
            with self.subTest(patches=sorted(patches)):
                self.assertEqual({tool for tool in self.READS + self.WRITES if self.guard(tool=tool, **patches)},
                                 set(self.WRITES))

    def test_only_a_run_file_counts_as_a_recent_run(self):
        def broken(_session):
            raise PermissionError

        folder = self.home / "runs" / "L1"
        folder.mkdir(parents=True)
        for name in ("tools.json", "timetable.json"):  # `loops run` and `loops on` write them without a run
            (folder / name).write_text("{}")
        self.assertFalse(self.guard(_standing=broken))
        (folder / "7.json").write_text("{}")
        self.assertTrue(self.guard(_standing=broken))

    def test_the_check_ends_well_before_claude_code_gives_up_on_it(self):
        groups = json.loads((REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        limit = groups["PreToolUse"][0]["hooks"][0]["timeout"]
        self.assertLess(load_script("hooks", "session_hook.py").GUARD_SECONDS * 3, limit)


if __name__ == "__main__":
    unittest.main()

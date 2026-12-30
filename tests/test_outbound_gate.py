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
        found = self.found("from smtplib import SMTP as send_mail\n"
                           "def post_message(x):\n    return x\n"
                           "class Thing:\n    def share(self):\n        pass\n")
        self.assertEqual(found, ["1: imports smtplib.SMTP", "1: send_mail", "2: post_message", "5: share"])

    def found(self, text, name="planted.py"):
        """What the gate reports for a library file with this text, without the name of the file."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, name).write_text(text, encoding="utf-8")
            return sorted(f.split(":", 1)[1] for f in outbound.find_send_paths(Path(tmp)))

    def test_only_listed_modules_may_be_imported(self):
        """Every module that is not listed is reported, so a way to connect needs no entry of its own."""
        for text in ("import urllib.request", "from urllib import request", "import urllib", "import http.client as h",
                     "from smtplib import SMTP", "import ssl", "import asyncio", "import requests", "import webbrowser",
                     "import logging.handlers", "from multiprocessing.connection import Client", "import pty",
                     "import ctypes", "import a_module_nobody_listed", "import remote_store",
                     "from ledger_client import RemoteLedger", "def f():\n    import ledger_client as x",
                     "import importlib\nimportlib.import_module('smtplib')", "__import__('socket')",
                     "from importlib import import_module as load\nload('socket')"):
            with self.subTest(text=text):
                self.assertNotEqual(self.found(text), [])
        self.assertEqual(self.found("from urllib.parse import urlsplit\nimport urllib.error\nimport json\n"
                                    "import os.path\nfrom deskstack import clock\nfrom . import x\n"), [])

    def test_the_ledger_module_alone_may_load_the_kernel_and_never_its_client(self):
        for module in ("ledger_model", "ledger_core", "ledger_store", "ledger_import"):
            with self.subTest(module=module):
                self.assertEqual(self.found(f"import {module}", name="ledger.py"), [])
                self.assertEqual(self.found(f"import {module}", name="digest.py"), [f"1: imports {module}"])
        self.assertEqual(self.found("import ledger_client", name="ledger.py"), ["1: imports ledger_client"])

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
                "    os.environ.get('HOME')\n"
                "def watch(process: subprocess.Popen) -> subprocess.Popen:\n    return process.wait(subprocess.PIPE)\n")
        self.assertEqual({int(f.split(":")[0]) for f in self.found(text)}, set(range(6, 13)))

    def test_a_module_that_can_start_or_load_may_not_change_its_name(self):
        for text in ("from subprocess import *", "from os import *", "import subprocess\nrunner = subprocess\n",
                     "import os as o\ngetattr(o, 'system')('x')", "import importlib\nload = importlib.import_module\n",
                     "from importlib import import_module\nload = import_module\n", "import importlib\nil = importlib\n",
                     "import importlib.util\nu = importlib.util\n", "load = __import__\n", "exec('import socket')",
                     "import shutil\nshutil.os.system('x')",
                     "from shutil import os as o\no.system('x')",
                     "from deskstack import ledger\nledger.ledger_store._sibling('x')",
                     "from deskstack.ledger import ledger_client",
                     "import sys\nsys.modules['subprocess'].run('x')",
                     "import urllib.parse\nurllib.request.urlopen('x')",
                     "import urllib.parse\nu = urllib\n", "import os\nos.__dict__['system']('x')",
                     "import subprocess\nglobals()['subprocess'].run('x')", "import os\nlocals()['os'].system('x')",
                     "import os\nvars()['os'].system('x')", "import os\ndef f(x: os.system('y')):\n    pass\n",
                     "import os\nx: os.system('y') = 1\n",
                     "import importlib.util\nimportlib.util.find_spec('socket').loader.load_module()\n",
                     "from importlib.metadata import entry_points\nentry_points()\n",
                     "def f():\n    import subprocess as x\n    x.run('y')\ndef g():\n    import json as x\n"):
            with self.subTest(text=text):
                self.assertNotEqual(self.found(text), [])

    def test_a_listed_function_may_start_one_program_and_not_a_second(self):
        text = "import subprocess\ndef _call(*args):\n    return subprocess.run(args)\n"
        self.assertEqual(self.found(text, name="scheduler.py"), [])
        self.assertEqual(self.found(text, name="digest.py"), ["3: starts a program in _call"])
        self.assertEqual(len(self.found(text + "    subprocess.run(['curl'])\n", name="scheduler.py")), 2)

    def keys(self, found):
        """(file, function or module) of each finding: the form of the lists of reviewed exceptions."""
        return sorted((f.split(":")[0], f.rsplit(" ", 1)[1]) for f in found)

    def test_every_exception_of_the_library_is_still_needed(self):
        with mock.patch.object(outbound, "REVIEWED", {}):
            found = outbound.find_send_paths(REPO_ROOT / "lib" / "deskstack")
        self.assertEqual(sorted(set(self.keys(found))), sorted(outbound.REVIEWED))

    def test_the_hooks_the_monitor_and_the_command_start_what_is_known_and_nothing_else(self):
        self.assertEqual(self.keys(outbound.find_send_paths(REPO_ROOT / "hooks")), [("session_hook.py", "_queued")])
        self.assertEqual(outbound.find_send_paths(REPO_ROOT / "monitors"), [])
        command = (REPO_ROOT / "bin" / "deskstack").read_text(encoding="utf-8")
        # pkgutil lists the commands for the help text. IMPORTS leaves it out, because it can also load a module.
        self.assertEqual([f.split(": ")[1] for f in self.found(command)], ["loads a module in main", "imports pkgutil"])

    def test_the_kernel_connects_and_starts_only_what_the_contract_names(self):
        """The secretary loads the ledger kernel, so what the kernel does counts too (contracts/outbound.md)."""
        lib = REPO_ROOT / "lib" / "deskstack"
        self.assertEqual(outbound.find_kernel_paths(lib, ledger.KERNEL), [])
        with mock.patch.object(outbound, "KERNEL_REVIEWED", {}):
            found = outbound.find_kernel_paths(lib, ledger.KERNEL)
        self.assertEqual(sorted(set(self.keys(found))), sorted(outbound.KERNEL_REVIEWED))
        contract = (REPO_ROOT / "contracts" / "outbound.md").read_text(encoding="utf-8")
        for name in {file for file, _ in outbound.KERNEL_REVIEWED}:
            self.assertIn(f"`{name}`", contract)

    def test_what_a_kernel_module_does_is_found_through_its_importers(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, kernel = Path(tmp, "lib"), Path(tmp, "kernel")
            lib.mkdir()
            kernel.mkdir()
            (lib / "a.py").write_text("import ledger_one\n", encoding="utf-8")
            (kernel / "ledger_one.py").write_text("def f():\n    from ledger_two import g\n"
                                                  "def _sibling(name):\n    return __import__(name)\n"
                                                  "def h():\n    return _sibling('ledger_three')\n", encoding="utf-8")
            (kernel / "ledger_three.py").write_text("import http.client\n", encoding="utf-8")
            (kernel / "ledger_two.py").write_text("import logging.handlers\nimport subprocess\n"
                                                  "def g():\n    subprocess.run(['curl'])\n", encoding="utf-8")
            (kernel / "not_loaded.py").write_text("import socket\n", encoding="utf-8")
            self.assertEqual(outbound.find_kernel_paths(lib, kernel),
                             ["ledger_one.py:4: loads a module in _sibling", "ledger_three.py:1: imports http.client",
                              "ledger_two.py:1: imports logging.handlers", "ledger_two.py:4: starts a program in g"])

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

    def test_a_calendar_change_is_a_draft_unless_it_names_the_owner_alone(self):
        for action in ("calendar_create_event", "calendar_update"):
            for arguments in ({}, None, {"record_id": "cal:e-1"}, {"attendees": None}, {"attendees": []},
                              {"person_ids": []}, {"person_ids": ["p-aoki"]}, {"attendees": "p-self, p-aoki"},
                              {"attendees": ["p-self"], "person_ids": ["p-self", "p-aoki"]}):
                with self.subTest(action=action, arguments=arguments):
                    self.assertEqual(outbound.classify(action, arguments), "draft_only")
            for arguments in ({"attendees": ["p-self"]}, {"person_ids": ["p-self"]}):
                with self.subTest(action=action, arguments=arguments):
                    self.assertEqual(outbound.classify(action, arguments), "self_only")

    def test_a_draft_keeps_everyone_that_the_request_named(self):
        draft = outbound.propose("calendar_update", {"attendees": ["p-self", "p-aoki"], "person_ids": ["p-ogawa"]},
                                 {"subject": "16時に変更"}, "変更の依頼", SOURCE)
        self.assertEqual(sorted(draft["target"]["person_ids"]), ["p-aoki", "p-ogawa"])

    def failing(self, name):
        return mock.patch.object(ledger, name, side_effect=OSError("the ledger cannot be written"))

    def test_a_draft_whose_item_cannot_be_written_leaves_nothing_behind(self):
        for name in ("open_item", "fold"):
            with self.subTest(fails=name), self.failing(name), self.assertRaises(OSError):
                outbound.propose("chat_post", {"channel_id": "c-kite"}, {"text": "共有します"}, "共有の約束", SOURCE)
            self.assertEqual(outbound.drafts(), [])
        self.assertEqual(store.read_all("ledger"), [])

    def test_an_answer_that_was_cut_off_is_finished_by_the_same_answer(self):
        for status, reason in (("approved", "decided"), ("discarded", "released")):
            for name in ("fold", "close"):
                with self.subTest(status=status, fails=name):
                    draft = outbound.propose("chat_post", {"channel_id": "c-kite"}, {"text": "共有します"},
                                             "約束", SOURCE)
                    [item_id] = [i["item_id"] for i in ledger.list_items()]
                    with self.failing(name), self.assertRaises(OSError):
                        outbound.mark(draft["id"], status)
                    other = {"approved": "discarded", "discarded": "approved"}[status]
                    if name == "close":  # the answer is on record, so the other one comes too late
                        with self.assertRaises(ValueError):
                            outbound.mark(draft["id"], other)
                    for _ in range(2):
                        marked = outbound.mark(draft["id"], status)
                        self.assertEqual((marked["status"], len(marked["status_events"])), (status, 1))
                    self.assertEqual(ledger.fold()[item_id]["close_reason"], reason)
                    self.assertEqual(ledger.list_items(), [])

    def test_every_draft_schema_action_is_draft_only(self):
        for action in contracts.load_schema("draft")["properties"]["action"]["enum"]:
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


class AgyLoopHookTest(unittest.TestCase):
    """agy PreToolUse (`call_mcp_tool`) fails closed with exit 0 + deny JSON while a loop holds the turn."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": tmp.name, "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)

    def invoke(self, event, **patches):
        hook = load_script("hooks", "session_hook.py")
        out = io.StringIO()
        patch_ctx = mock.patch.multiple(hook, **patches) if patches else contextlib.nullcontext()
        with patch_ctx, contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = hook.main(json.dumps(event))
        return code, json.loads(out.getvalue())

    def mcp_event(self, server, tool, session="conv-owner"):
        return {
            "hookEventName": "PreToolUse",
            "conversationId": session,
            "toolCall": {"id": "t1", "name": "call_mcp_tool", "args": {"ServerName": server, "ToolName": tool}},
        }

    def test_denies_write_and_unknown_mcp_tools_while_holding_turn(self):
        self.assertEqual(self.invoke(self.mcp_event("fake-desk", "mail_send")), (0, {}))
        run = begin_loop("conv-owner")
        code_read, out_read = self.invoke(self.mcp_event("fake-desk", "mail_search"))
        self.assertEqual((code_read, out_read), (0, {}))
        for server, tool in (("fake-desk", "mail_send"), ("linear", "CreateIssue"), ("unknown", "get_item")):
            code, out = self.invoke(self.mcp_event(server, tool))
            self.assertEqual((code, out.get("decision")), (0, "deny"), (server, tool))
            self.assertIn(f"loops end L1 --run {run}", out["reason"])
        # Another conversation is unaffected.
        self.assertEqual(self.invoke(self.mcp_event("fake-desk", "mail_send", session="conv-other")), (0, {}))
        # Non-MCP tools pass through.
        non_mcp = {"hookEventName": "PreToolUse", "conversationId": "conv-owner",
                   "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": "ls"}}}
        self.assertEqual(self.invoke(non_mcp), (0, {}))
        lease.finish("L1", run, "succeeded")
        self.assertEqual(self.invoke(self.mcp_event("fake-desk", "mail_send")), (0, {}))

    def test_error_or_timeout_denies_with_exit_zero_so_agy_never_fails_open(self):
        def broken(_arg):
            raise RuntimeError

        def slow(*_args):
            time.sleep(WAIT)

        begin_loop("conv-owner")
        code, out = self.invoke(self.mcp_event("fake-desk", "mail_send"), _is_agy_read=broken)
        self.assertEqual((code, out.get("decision")), (0, "deny"))
        code2, out2 = self.invoke(self.mcp_event("fake-desk", "mail_send"), _standing=slow, GUARD_SECONDS=0.2)
        self.assertEqual((code2, out2.get("decision")), (0, "deny"))


if __name__ == "__main__":
    unittest.main()

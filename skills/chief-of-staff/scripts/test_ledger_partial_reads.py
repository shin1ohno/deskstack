"""Reads that leave most of the ledger unparsed give the answer that a full parse gives.

- `linear-state --parent` and the request lineage (attempt budgets) parse only the task files that can name the
  parent or the request: an id in another letter case, behind a JSON escape or in a torn file still counts, and one
  that stands in another field does not.
- `tasks.py list --owner` parses only the owner's records of the read cache. Its output is the files' output for
  every owner, with and without --all, also after a task.json was given to another owner behind the mirror's back.
- While every cached record still has its file's fingerprint, the list answers without a request, and its `changes`
  request follows from a process of its own. When a record has to be fetched, the request goes first, as before.
- `list --brief` prints nine fields of each task; `list` alone prints the whole records.

The expected lists come from a full parse written here (every_task), not from the code under test.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client  # noqa: E402
import ledger_store  # noqa: E402
import quota  # noqa: E402
import tasks  # noqa: E402
from test_ledger_read_limits import Case, task_id  # noqa: E402
from test_ledger_reads import OWNER, Copy, build_ledger, private_tmp  # noqa: E402
import test_linear  # noqa: E402 - the module: its LinearTest must not be collected here again

FOREIGN = "hc:default#t2"
TERMINAL = {"accepted", "cancelled"}


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def every_task(root):
    """Every task of a files ledger, parsed in full, in path order."""
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(Path(root).glob("*/task.json"))]


def escaped(text):
    """text with every character as a JSON escape."""
    return "".join("\\u%04x" % ord(character) for character in text)


class Parsed:
    """Counts the task records json.loads returns while it is active."""

    def __enter__(self):
        self.ids, original = [], json.loads

        def counting(*args, **options):
            value = original(*args, **options)
            record = value.get("task", value) if isinstance(value, dict) else None
            if isinstance(record, dict) and "topic" in record:
                self.ids.append(record["id"])
            return value
        self.patch = mock.patch.object(json, "loads", counting)
        self.patch.start()
        return self

    def __exit__(self, *_exc):
        self.patch.stop()


class FilesCase(unittest.TestCase):
    """A files ledger made by tasks.py (test_linear's fixture), and records written beside it by hand."""

    setUp, run_cli, new, tracked, mutate, state, update = (getattr(test_linear.LinearTest, name) for name in (
        "setUp", "run_cli", "new", "tracked", "mutate", "state", "update"))

    def write(self, number, text=None, **fields):
        """The task.json of a task that tasks.py did not make: fields, or text as it is."""
        record = {"id": task_id(number), "owner": self.owner, "topic": "by hand", "state": "running",
                  "attempts": [], "history": [], **fields}
        folder = self.root / task_id(number)
        folder.mkdir(mode=0o700, exist_ok=True)
        (folder / "task.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) if text is None else text,
                                          encoding="utf-8")
        return record


class ParentTests(FilesCase):
    def linear(self, number, parent, state="In Progress", **fields):
        return self.write(number, linear={"child": f"ABC-{1000 + number}", "parent": parent, "state": state,
                                          "history": []}, **fields)

    def close(self, task):
        return self.state(task, "Done", parent=True)

    def test_an_open_child_keeps_the_parent_open_however_its_file_spells_the_parent(self):
        task = self.tracked(child="ABC-801", parent="ABC-800")
        self.mutate(task, "linear-state", "--state", "Canceled", "--note", "x")
        self.update(task, "cancelled")
        spellings = {"as it is": "ABC-800", "lower case": "abc-800", "mixed case": "Abc-800"}
        for label, spelling in spellings.items():
            with self.subTest(label):
                self.linear(1, spelling)
                with self.assertRaisesRegex(ValueError, "known child is open"):
                    self.close(task)
        for label, spelling in {"escaped": escaped("ABC-800"), "one escape": "ABC\\u002d800"}.items():
            with self.subTest(label):
                record = self.linear(1, "PARENT")
                self.write(1, text=json.dumps(record).replace('"PARENT"', f'"{spelling}"'))
                with self.assertRaisesRegex(ValueError, "known child is open"):
                    self.close(task)
        self.linear(1, "ABC-8000")   # another parent whose name starts with this one
        self.assertEqual(self.close(task)["task"]["id"], task["id"])

    def test_a_parent_named_only_in_another_field_is_no_child(self):
        task = self.tracked(child="ABC-801", parent="ABC-800")
        self.mutate(task, "linear-state", "--state", "Canceled", "--note", "x")
        self.update(task, "cancelled")
        self.write(1, topic="See ABC-800")
        self.linear(2, "ABC-900", topic="ABC-800")
        self.assertEqual(self.close(task)["task"]["id"], task["id"])

    def test_a_torn_task_file_still_stops_the_command(self):
        task = self.tracked(child="ABC-801", parent="ABC-800")
        self.write(1, text='{\n  "id": "0000000000000001",\n  "owner": "x",\n  "top')
        with self.assertRaises(ValueError):
            self.state(task, "In Progress", parent=True)

    def test_a_child_torn_after_any_nested_brace_keeps_the_parent_open(self):
        """The cut that looks most like a whole file: it ends in a brace, and the parent stood after it."""
        task = self.tracked(child="ABC-801", parent="ABC-800")
        self.mutate(task, "linear-state", "--state", "Canceled", "--note", "x")
        self.update(task, "cancelled")
        record = self.write(1, origin={"a": {"b": 1}}, attempts=[{"number": 1}],
                            linear={"child": "ABC-1001", "parent": "ABC-800", "state": "In Progress", "history": []})
        text = json.dumps(record, indent=2) + "\n"
        cuts = [place + 1 for place, character in enumerate(text) if character == "}" and place < text.index("ABC-800")]
        self.assertEqual(len(cuts), 3)
        for cut in cuts:
            for end in ("", "\n"):
                with self.subTest(cut=cut, end=end):
                    self.write(1, text=text[:cut] + end)
                    with self.assertRaises(ValueError):
                        self.close(task)

    def test_files_that_do_not_name_the_parent_are_not_parsed(self):
        task = self.tracked(child="ABC-801", parent="ABC-800")
        for number in range(1, 30):
            self.linear(number, "ABC-900")
        self.linear(30, "ABC-800")
        with Parsed() as parsed:
            self.state(task, "In Progress", parent=True)
        self.assertEqual({name for name in parsed.ids if int(name, 16) < 100}, {task_id(30)})


class LineageTests(FilesCase):
    def member(self, number, task, **fields):
        """A record in task's request lineage, with one attempt."""
        return self.write(number, origin=task["origin"], lineage=task["lineage"], max_attempts=3,
                          attempts=[{"number": 1}], **fields)

    def members(self, task):
        snapshot = tasks.lineage_snapshot(self.root, task)
        return [row["task"] for row in snapshot["members"]], snapshot["spent"]

    def test_every_attempt_of_the_request_counts_however_its_file_spells_the_request(self):
        task = self.new("--linear-waiver", "fixture")
        key, action = task["origin"]["request_key"], task["origin"]["action_id"]
        self.member(1, task)
        record = self.member(2, task)
        text = json.dumps(record)
        self.write(2, text=text.replace(json.dumps(key), f'"{escaped(key)}"'))
        self.assertNotIn(key, (self.root / task_id(2) / "task.json").read_text())
        self.write(3, topic=f"about {key}", notes={"request_key": key, "action_id": action})
        self.write(4, origin={**task["origin"], "action_id": "another"})
        self.assertEqual(self.members(task), (sorted([task["id"], task_id(1), task_id(2)]), 2))

    def test_a_recorded_member_of_another_request_counts(self):
        task = self.new("--linear-waiver", "fixture")
        self.write(5, attempts=[{"number": 1}, {"number": 2}])
        task["lineage"]["members"] = [task_id(5)]
        self.assertEqual(self.members(task), (sorted([task["id"], task_id(5)]), 2))
        shutil.rmtree(self.root / task_id(5))
        with self.assertRaisesRegex(ValueError, "lineage history is missing"):
            self.members(task)

    def test_a_request_key_that_json_writes_with_escapes_is_found(self):
        for key in ('quote " and \\ back', "依頼 1", "a/b"):
            with self.subTest(key):
                task = self.new("--linear-waiver", "fixture")
                task["origin"]["request_key"] = key
                task["lineage"]["index_head"] = tasks.append_lineage_index(
                    self.root, task["origin"], {"kind": "member", "task_id": task["id"],
                                                "origin_receipt_sha256": task["origin"]["receipt_sha256"]}, create=True)
                tasks.save_task(self.root, task)
                record = self.member(1, task)
                self.write(1, text=json.dumps(record).replace("a/b", "a\\/b"))   # ASCII: 依頼 as \u escapes
                self.assertEqual(self.members(task), (sorted([task["id"], task_id(1)]), 1))

    def test_a_member_cut_anywhere_is_an_error_and_never_left_out(self):
        task = self.new("--linear-waiver", "fixture")
        record = self.member(1, task, pr=[{"url": "u"}])
        text = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        for size in range(len(text) - 1):   # the last cut loses only the newline: the record is whole
            self.write(1, text=text[:size])
            with self.assertRaises(ValueError, msg="cut at %d: %r" % (size, text[:size][-20:])):
                self.members(task)
        self.write(1, text=text[:-1])
        self.assertEqual(self.members(task)[1], 1)

    def test_files_outside_the_lineage_are_not_parsed(self):
        task = self.new("--linear-waiver", "fixture")
        for number in range(1, 30):
            self.write(number)
        self.member(30, task)
        with Parsed() as parsed:
            self.members(task)
        self.assertEqual({name for name in parsed.ids if int(name, 16) < 100}, {task_id(30)})


class DispatchHotPathTests(FilesCase):
    def seed_unrelated(self, count=20):
        for number in range(1, count + 1):
            self.write(number, topic=f"unrelated {number}",
                       linear={"child": f"ZZZ-{100 + number}", "parent": "ZZZ-99",
                               "state": "In Progress", "history": []})
        return {task_id(number) for number in range(1, count + 1)}

    def new_auto_task(self, action, *, workspace_mode="no_repository", extra=()):
        source = self.root / f"brief-{action}.txt"
        source.write_text("owner request " + action, encoding="utf-8")
        receipt = self.root / f"request-{action}.json"
        receipt.write_text(json.dumps({
            "schema": "owner-request-v1", "controller_owner": self.owner,
            "request_key": "req-" + action, "action_id": action,
            "source_kind": "controller-brief", "source_path": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "source_locator": "whole-file"}), encoding="utf-8")
        with tasks.locked(self.root):
            return tasks.run(tasks.parser().parse_args([
                "new", "--owner", self.owner, "--topic", "hotpath-" + action,
                "--cwd", str(self.directory), "--scope", "fixture", "--acceptance", "check",
                "--contract", "envelope-v1", "--quota-policy", "auto-v1",
                "--owner-request-ref", str(receipt), "--action-id", action,
                "--workspace-mode", workspace_mode, *extra]), self.root)["task"]

    def make_selection_doc(self, task, allowed=("agy", "claude")):
        directory = self.root / task["id"]
        executable = self.root / "fake-native"
        executable.write_bytes(b"synthetic executable")
        executable.chmod(0o700)
        plans = {}
        cells = {"agy": ("gemini-4-hydrogen-medium", "medium"), "claude": ("haiku", "medium")}
        for name in allowed:
            path = directory / f"plan-{name}.json"
            path.write_text(json.dumps({
                "harness": name, "model": cells[name][0], "effort": cells[name][1],
                "profile": "dev", "route": "hc", "native_executable": str(executable),
                "native_executable_stat": quota.executable_stat(executable)}), encoding="utf-8")
            plans[name] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        doc = {"schema": "quota-selection-request-v1", "task_id": task["id"],
               "owner_epoch": tasks.placement.owner_epoch(task),
               "origin_receipt_sha256": task["origin"]["receipt_sha256"],
               "work_type": "Small edits, extraction", "stage": None, "review_author": None,
               "failed_check": False, "long_work": False, "base_models": None,
               "profile": "dev", "route": "hc", "allowed_harnesses": list(allowed),
               "required_tools": [], "plans": plans}
        return doc, executable

    def make_worktree(self):
        git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@sample.example",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@sample.example"}
        subprocess.run(["git", "-C", str(self.directory), "commit", "-q", "--allow-empty", "-m", "seed"],
                       env=git_env, check=True)
        base = subprocess.run(["git", "-C", str(self.directory), "rev-parse", "HEAD"],
                              env=git_env, check=True, capture_output=True, text=True).stdout.strip()
        worktree = self.directory.parent / "wt-hotpath"
        subprocess.run(["git", "-C", str(self.directory), "worktree", "add", "-q", "-b", "feat/hotpath",
                        str(worktree)], env=git_env, check=True)
        return worktree, base

    def write_workspace_receipt(self, task, worktree, base, branch="feat/hotpath"):
        receipt_path = self.root / task["id"] / "workspace.json"
        receipt_path.write_text(json.dumps({
            "schema": "workspace-ownership-v1", "task": task["id"], "owner": task["owner"],
            "owner_epoch": tasks.placement.owner_epoch(task), "action_id": task["origin"]["action_id"],
            "source_receipt_sha256": task["origin"]["receipt_sha256"],
            "worktree_path": str(worktree.resolve()), "branch": branch,
            "base_commit": base, "authorization": "task_created"}), encoding="utf-8")
        return receipt_path

    def test_dispatch_hot_paths_skip_unrelated_task_files(self):
        unrelated = self.seed_unrelated(20)

        with self.subTest("attach_linear"):
            plain = self.new("--linear-waiver", "fixture")
            with Parsed() as parsed:
                tasks.attach_linear(self.root, dict(plain), "ABC-501", "ABC-500")
            self.assertEqual(set(parsed.ids) & unrelated, set(), "attach_linear parsed unrelated task files")
            self.write(21, linear={"child": "ABC-502", "parent": "ABC-500", "state": "In Progress", "history": []})
            with self.assertRaisesRegex(ValueError, "Linear child already belongs"):
                tasks.attach_linear(self.root, dict(plain), "abc-502", "ABC-500")
            with self.assertRaisesRegex(ValueError, "parent and child roles must not overlap"):
                tasks.attach_linear(self.root, dict(plain), "ABC-503", "ABC-502")
            esc = self.write(21, linear={"child": "PLACEHOLDER", "parent": "ABC-500", "state": "In Progress",
                                         "history": []})
            self.write(21, text=json.dumps(esc, indent=2).replace('"PLACEHOLDER"', '"ABC\\u002d502"'))
            with self.assertRaisesRegex(ValueError, "Linear child already belongs"):
                tasks.attach_linear(self.root, dict(plain), "ABC-502", "ABC-500")
            shutil.rmtree(self.root / task_id(21))

        with self.subTest("lineage_zero_execution"):
            zero_task = self.new_auto_task("zero-1", extra=("--linear-waiver", "fixture"))
            with Parsed() as parsed:
                execution = tasks.lineage_zero_execution(self.root, zero_task)
            self.assertTrue(execution["no_prior_execution"])
            self.assertEqual(set(parsed.ids) & unrelated, set(), "lineage_zero_execution parsed unrelated task files")
            tracked_zero = self.new_auto_task("zero-2",
                                              extra=("--linear-child", "ABC-601", "--linear-parent", "ABC-600"))
            self.write(22, linear={"child": "ABC-601", "parent": "ABC-600", "state": "In Progress", "history": []},
                       attempts=[{"number": 1, "kind": "codex"}])
            with self.assertRaisesRegex(ValueError, "pre-cutover predecessor"):
                tasks.lineage_zero_execution(self.root, tracked_zero)
            shutil.rmtree(self.root / task_id(22))

        sel_task = self.new_auto_task("sel-1", extra=("--linear-waiver", "fixture"))
        with self.subTest("selection_inputs"):
            doc, executable = self.make_selection_doc(sel_task)
            at = int(datetime.now(timezone.utc).timestamp())
            with mock.patch.object(tasks.placement, "verify_claude_plan", return_value=True, create=True), \
                 mock.patch.object(tasks.agy, "verify_frozen_plan", return_value=None), \
                 mock.patch.object(tasks.shutil, "which", return_value=str(executable)):
                with Parsed() as parsed:
                    selected = tasks.selection_inputs(self.root, sel_task, doc, at)
                self.assertEqual(selected["decision"]["outcome"]["selected"], "agy")
                self.assertEqual(set(parsed.ids) & unrelated, set(), "selection_inputs parsed unrelated task files")

                trigger = self.root / task_id(23) / "screen.txt"
                trigger.parent.mkdir(mode=0o700, exist_ok=True)
                trigger.write_text("⚠ Your AI credits balance is too low to continue.\n", encoding="utf-8")
                self.write(23, quota_episode={
                    "state": "question_delivery_pending", "task": task_id(23), "harness": "agy", "generation": 1,
                    "host": socket.gethostname(), "trigger_source": "controller_screen",
                    "trigger_match": "your ai credits balance is too low", "trigger_path": str(trigger),
                    "trigger_sha256": hashlib.sha256(trigger.read_bytes()).hexdigest(),
                    "observed_at": datetime.fromtimestamp(at - 60, timezone.utc).isoformat(),
                    "reset": None, "quota_status": "unknown"})
                with Parsed() as parsed:
                    skipped = tasks.selection_inputs(self.root, sel_task, doc, at)
                self.assertEqual(skipped["decision"]["outcome"]["selected"], "claude")
                self.assertEqual(skipped["decision"]["outcome"]["skipped"], ["agy"])
                self.assertEqual(set(parsed.ids) & unrelated, set(), "selection_inputs with agy skip parsed unrelated")

                self.write(24, origin=sel_task["origin"], lineage=sel_task["lineage"],
                           attempts=[{"number": 1, "native_start": {"state": "intent"}}])
                with self.assertRaisesRegex(ValueError, "native start delivery remains ambiguous"):
                    tasks.selection_inputs(self.root, sel_task, doc, at)
                shutil.rmtree(self.root / task_id(24))
                shutil.rmtree(self.root / task_id(23))

        with self.subTest("validate_claude_session_reservation"):
            session_id = str(uuid.uuid4())
            claude_home = Path(self.tmp.name) / "claude-home"
            claude_home.mkdir(mode=0o700)
            plan = {"native_session_id": session_id, "claude_config_home": str(claude_home)}
            with Parsed() as parsed:
                self.assertEqual(tasks.validate_claude_session_reservation(self.root, sel_task, plan, False, None),
                                 session_id)
            self.assertEqual(set(parsed.ids) & unrelated, set(),
                             "validate_claude_session_reservation parsed unrelated task files")
            self.write(25, attempts=[{"number": 1, "observed_session": session_id}])
            with self.assertRaisesRegex(ValueError, "fresh Claude session UUID was already used"):
                tasks.validate_claude_session_reservation(self.root, sel_task, plan, False, None)
            shutil.rmtree(self.root / task_id(25))

        with self.subTest("cmd_workspace"):
            worktree, base = self.make_worktree()
            ws_task = self.new_auto_task("ws-1", workspace_mode="repository_write", extra=("--linear-waiver", "fixture"))
            receipt_path = self.write_workspace_receipt(ws_task, worktree, base)
            with Parsed() as parsed:
                self.mutate(ws_task, "workspace", "--receipt", str(receipt_path))
            self.assertEqual(set(parsed.ids) & unrelated, set(), "cmd_workspace parsed unrelated task files")
            ws_other = self.new_auto_task("ws-2", workspace_mode="repository_write", extra=("--linear-waiver", "fixture"))
            other_receipt = self.write_workspace_receipt(ws_other, worktree, base)
            with self.assertRaisesRegex(ValueError, "workspace is already owned by another active task"):
                self.mutate(ws_other, "workspace", "--receipt", str(other_receipt))
            ws_esc = self.new_auto_task("ws-3", workspace_mode="repository_write", extra=("--linear-waiver", "fixture"))
            worktree2 = self.directory.parent / "wt-hotpath-2"
            git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            subprocess.run(["git", "-C", str(self.directory), "worktree", "add", "-q", "-b", "feat/hotpath-2",
                            str(worktree2)], env=git_env, check=True)
            esc_receipt = self.write_workspace_receipt(ws_esc, worktree2, base, branch="feat/hotpath-2")
            raw_owner = self.write(26, state="running", workspace_receipt={"facts": {"root": "WT_PATH"}})
            self.write(26, text=json.dumps(raw_owner, indent=2).replace(
                '"WT_PATH"', '"' + str(worktree2.resolve()).replace("/", "\\/") + '"'))
            with self.assertRaisesRegex(ValueError, "workspace is already owned by another active task"):
                self.mutate(ws_esc, "workspace", "--receipt", str(esc_receipt))
            shutil.rmtree(self.root / task_id(26))

        with self.subTest("cmd_bind_fresh_worker"):
            fresh = self.new("--linear-waiver", "fixture", "--fresh-worker")
            self.mutate(fresh, "attempt", "--profile", "dev", "--kind", "codex", "--model", "fixture", "--reason", "test")
            with Parsed() as parsed:
                self.mutate(fresh, "bind", "--pane", "w9:p9")
            self.assertEqual(set(parsed.ids) & unrelated, set(), "cmd_bind(fresh_worker) parsed unrelated task files")
            self.write(27, attempts=[{"number": 1, "pane": "w8:p8"}])
            self.write(28, history=[{"rebind": {"from": "w8:p7", "to": "w8:p6"}}])
            fresh2 = self.new("--linear-waiver", "fixture", "--fresh-worker")
            self.mutate(fresh2, "attempt", "--profile", "dev", "--kind", "codex", "--model", "fixture", "--reason", "test")
            for reused in ("w8:p8", "w8:p7"):
                with self.subTest(reused=reused), self.assertRaisesRegex(ValueError, "previously bound pane"):
                    self.mutate(fresh2, "bind", "--pane", reused)
            shutil.rmtree(self.root / task_id(27))
            shutil.rmtree(self.root / task_id(28))

    def test_dispatch_hot_paths_detect_torn_unrelated_task_files(self):
        self.seed_unrelated(3)
        plain = self.new("--linear-waiver", "fixture")
        sel_task = self.new_auto_task("torn-sel", extra=("--linear-waiver", "fixture"))
        doc, executable = self.make_selection_doc(sel_task)
        at = int(datetime.now(timezone.utc).timestamp())
        claude_home = Path(self.tmp.name) / "claude-torn"
        claude_home.mkdir(mode=0o700)
        plan = {"native_session_id": str(uuid.uuid4()), "claude_config_home": str(claude_home)}
        worktree, base = self.make_worktree()
        ws_task = self.new_auto_task("torn-ws", workspace_mode="repository_write", extra=("--linear-waiver", "fixture"))
        ws_receipt = self.write_workspace_receipt(ws_task, worktree, base)
        fresh = self.new("--linear-waiver", "fixture", "--fresh-worker")
        self.mutate(fresh, "attempt", "--profile", "dev", "--kind", "codex", "--model", "fixture", "--reason", "test")

        self.write(2, text='{\n  "id": "0000000000000002",\n  "owner": "x",\n  "top')
        with self.assertRaises(ValueError):
            tasks.attach_linear(self.root, dict(plain), "ABC-701", "ABC-700")
        with self.assertRaises(ValueError):
            tasks.lineage_zero_execution(self.root, sel_task)
        with mock.patch.object(tasks.placement, "verify_claude_plan", return_value=True, create=True), \
             mock.patch.object(tasks.agy, "verify_frozen_plan", return_value=None), \
             mock.patch.object(tasks.shutil, "which", return_value=str(executable)):
            with self.assertRaises(ValueError):
                tasks.selection_inputs(self.root, sel_task, doc, at)
        with self.assertRaises(ValueError):
            tasks.validate_claude_session_reservation(self.root, sel_task, plan, False, None)
        with self.assertRaises(ValueError):
            self.mutate(ws_task, "workspace", "--receipt", str(ws_receipt))
        with self.assertRaises(ValueError):
            self.mutate(fresh, "bind", "--pane", "w9:p10")


class ListTests(unittest.TestCase):
    """`tasks.py list` as a command, over the in-process service, against the files' answer."""

    OWNERS = [OWNER] + [f"hc:default#t{number}" for number in range(1, 10)]
    NOBODY = "hc:default#nobody"

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.ledger = build_ledger(Path(cls.directory.name) / "ledger")
        template = every_task(cls.ledger.root)[0]
        for number in range(36):
            owner = cls.OWNERS[number % len(cls.OWNERS)]
            task = {**template, "id": task_id(number + 1), "owner": owner, "topic": f"課題 {number} of {OWNER}",
                    "state": ("running", "accepted", "cancelled")[number % 3], "report_pending": number % 2 == 0}
            folder = cls.ledger.root / task["id"]
            folder.mkdir(mode=0o700)
            (folder / "task.json").write_text(json.dumps(task, indent=2, ensure_ascii=False) + "\n")

    def setUp(self):
        self.copy = Copy(self.ledger, private_tmp(self) / "copy", HERE)
        self.copy.run(["list", "--owner", OWNER])   # fills the read cache

    def lists(self):
        for owner in [*self.OWNERS, self.NOBODY]:
            for extra in ([], ["--all"]):
                yield owner, ["list", "--owner", owner, *extra]

    def assert_lists_equal_the_files(self):
        for owner, argv in self.lists():
            with self.subTest(argv=argv):
                want = self.copy.files_answer(argv)
                got = self.copy.run(argv)
                self.assertEqual((got["code"], got["stdout"], got["stderr"]), (0, want["stdout"], want["stderr"]))
                expected = [task["id"] for task in every_task(self.copy.root) if task["owner"] == owner
                            and ("--all" in argv or task["state"] not in TERMINAL or task.get("report_pending", True))]
                self.assertEqual([task["id"] for task in json.loads(got["stdout"])["tasks"]], expected)
                read = self.copy.read()
                self.assertEqual(read["source"], "remote", read)
                owned = sum(task["owner"] == owner for task in every_task(self.copy.root))
                self.assertEqual(read["count"] + read["missing"], owned, "other owners' records were read as well")

    def test_every_owner_gets_the_files_list_and_only_that_owners_records_are_read(self):
        self.assert_lists_equal_the_files()

    def test_a_task_given_to_another_owner_behind_the_mirror_moves_at_once(self):
        paths = [self.copy.root / task_id(number) / "task.json" for number in (2, 12)]   # both t1's
        for path, owner in zip(paths, (OWNER, self.NOBODY)):
            task = json.loads(path.read_text())
            self.assertEqual(task["owner"], "hc:default#t1")
            path.write_text(json.dumps({**task, "owner": owner}, indent=2, ensure_ascii=False) + "\n")
        for owner, argv in self.lists():
            with self.subTest(argv=argv):
                want = self.copy.files_answer(argv)
                got = self.copy.run(argv)
                self.assertEqual((got["code"], got["stdout"]), (0, want["stdout"]))
                self.assertEqual(self.copy.read()["source"], "remote")
        for owner, number in ((OWNER, 2), (self.NOBODY, 12)):
            listed = json.loads(self.copy.run(["list", "--owner", owner, "--all"])["stdout"])["tasks"]
            self.assertIn(task_id(number), [task["id"] for task in listed])

    def test_the_request_follows_the_answer_when_the_files_decide_it(self):
        before = (self.copy.read("reads-feed") or {}).get("at", 0)
        self.copy.run(["list", "--owner", OWNER])
        self.assertEqual((self.copy.read()["calls"], self.copy.read()["feed"]), (0, "later"))
        feed = self.copy.read("reads-feed")
        self.assertGreater(feed["at"], before)
        self.assertEqual((feed["source"], feed["calls"]), ("remote", 1))

    def test_a_silent_service_does_not_hold_the_answer_back(self):
        self.copy.fail_flag.write_text("hang")
        want = self.copy.files_answer(["list", "--owner", OWNER])
        got = self.copy.run(["list", "--owner", OWNER])
        self.assertEqual((got["code"], got["stdout"]), (0, want["stdout"]))
        self.assertEqual(self.copy.read()["calls"], 0)
        self.assertLess(self.copy.read()["ms"], 500)   # the request alone would have waited a second
        self.assertEqual(self.copy.read("reads-feed")["reason"], "unavailable")

    def test_the_request_goes_first_when_a_record_has_to_be_fetched(self):
        path = self.copy.root / task_id(2) / "task.json"   # not the asking owner's: whose it is has to be read
        task = json.loads(path.read_text())
        path.write_text(json.dumps({**task, "topic": "edited"}, indent=2, ensure_ascii=False) + "\n")
        self.copy.run(["list", "--owner", OWNER])
        read = self.copy.read()
        self.assertEqual((read["source"], read["calls"], read.get("feed")), ("remote", 1, None))

    def test_the_ledger_reference_names_brief_and_every_field_it_prints(self):
        reference = (HERE.parent / "references" / "ledger.md").read_text(encoding="utf-8")
        calls = [line for line in reference.splitlines() if "scripts/tasks.py list " in line and "--brief" in line]
        self.assertEqual(len(calls), 1)
        paragraph = next(part for part in reference.split("\n\n") if part.startswith("`list --brief`"))
        self.assertEqual([field for field in tasks.BRIEF_FIELDS if "`%s`" % field not in paragraph], [])

    def test_brief_prints_nine_fields_and_the_plain_list_whole_records(self):
        whole = json.loads(self.copy.run(["list", "--owner", OWNER])["stdout"])
        brief = json.loads(self.copy.run(["list", "--owner", OWNER, "--brief"])["stdout"])
        fields = ["id", "topic", "state", "owner", "linear", "updated_at", "report_pending", "waiting_on",
                  "max_attempts"]
        self.assertEqual(brief, {"waivers": whole["waivers"],
                                 "tasks": [{field: task.get(field) for field in fields} for task in whole["tasks"]]})
        self.assertIn("attempts", whole["tasks"][0])


class OwnerReadTests(Case):
    """RemoteReads.only over test_ledger_read_limits' fake service: what is asked, and what is kept."""

    def setUp(self):
        super().setUp()
        for number in (1, 3):   # one the service knows and one it does not
            self.give(number, FOREIGN)
        self.mine = [self.ids[0], self.ids[2], self.ids[4]]
        self.read()   # fills the cache

    def give(self, number, owner, **fields):
        name = self.ids[number]
        self.tasks[name] = {**self.tasks[name], "owner": owner, **fields}
        (self.root / name / "task.json").write_text(json.dumps(self.tasks[name]))
        if name in self.known:
            self.service.known[name] = self.tasks[name]

    def listed(self, owner="hc:default#t1"):
        """(the tasks of one read for owner, what was asked, whether the feed is left for later)."""
        reads, stats = self.reads(), {}

        def scan():
            stats.update(ledger_store.task_dir_stats(self.root))
            return stats
        with reads.only(owner):
            found = reads.tasks(None, scan=scan)
        self.assertEqual({**found, **reads.local_records}, {name: self.tasks[name] for name in stats})
        return sorted(stats), self.service.take(), reads.later

    def feed(self):
        reads = self.reads()
        reads.feed()
        return self.service.take()

    def cached(self):
        data = (self.state / "read-cache" / ledger_client.CACHE_FILE).read_bytes()
        return ledger_client.CacheFile.load(data)

    def test_a_settled_cache_answers_without_a_request(self):
        self.assertEqual(self.listed(), (self.mine, [], True))
        self.assertEqual(self.listed(FOREIGN), ([self.ids[1], self.ids[3]], [], True))
        self.assertEqual(self.listed("nobody"), ([], [], True))

    def test_a_read_for_everyone_still_asks_first(self):
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))

    def test_a_changed_file_is_fetched_after_the_feed(self):
        self.give(1, "hc:default#t1")
        self.assertEqual(self.listed(), (sorted([*self.mine, self.ids[1]]), ["changes", self.ids[1]], False))
        self.assertEqual(self.listed(), (sorted([*self.mine, self.ids[1]]), [], True))

    def test_a_new_task_is_fetched_after_the_feed(self):
        name = task_id(9)
        self.tasks[name] = {"id": name, "owner": "hc:default#t1", "topic": "new"}
        (self.root / name).mkdir()
        (self.root / name / "task.json").write_text(json.dumps(self.tasks[name]))
        self.service.known[name] = self.tasks[name]
        self.assertEqual(self.listed(), ([*self.mine, name], ["changes", name], False))

    def test_another_owners_record_that_tasks_py_would_refuse_is_not_left_out(self):
        self.give(1, FOREIGN, linear={"child": "not an identifier", "parent": "ABC-1"})
        self.read()
        self.assertEqual(self.listed(), (sorted([*self.mine, self.ids[1]]), [], True))
        self.give(1, FOREIGN, linear={"child": "ABC-2", "parent": "ABC-1"})
        self.read()
        self.assertEqual(self.listed(), (self.mine, [], True))

    def test_an_owner_named_inside_another_record_does_not_claim_it(self):
        self.give(1, FOREIGN, history=[{"owner": "hc:default#t1"}], topic='"owner": "hc:default#t1"')
        self.read()
        self.assertEqual(self.listed(), (self.mine, [], True))

    def test_an_owner_json_writes_with_escapes_is_found(self):
        for owner in ('a "quoted" \\ owner', "担当 1"):
            with self.subTest(owner):
                self.give(1, owner)
                self.read()
                self.assertEqual(self.listed(owner), ([self.ids[1]], [], True))

    def test_an_open_breaker_leaves_the_answer_to_the_files(self):
        ledger_client.Breaker(self.state / "breaker.json", now=lambda: self.time).trip("network")
        with self.assertRaises(ledger_client.ReadFallback):
            self.listed()
        self.assertEqual(self.service.take(), [])

    def test_the_later_request_fetches_what_the_feed_names_and_nothing_else(self):
        self.service.named = [self.ids[1]]
        self.assertEqual(self.feed(), ["changes", self.ids[1]])
        self.assertEqual(sorted(self.cached().raw), self.ids)
        self.assertEqual(self.feed(), ["changes"])

    def test_the_later_request_keeps_the_cache_to_the_files(self):
        self.give(0, FOREIGN)
        shutil.rmtree(self.root / self.ids[4])
        self.assertEqual(self.feed(), ["changes", self.ids[0]])
        self.assertEqual(sorted(self.cached().raw), self.ids[:4])
        self.assertEqual(self.cached().entry(self.ids[0])["task"]["owner"], FOREIGN)

    def test_the_later_request_asks_an_old_unknown_answer_again(self):
        self.time += 2 * 86400
        self.assertEqual(self.feed(), ["changes", self.ids[2]])   # one per read, as in every other read

    def test_feed_later_starts_one_process_and_only_after_a_read_that_left_the_request(self):
        started = []
        with mock.patch.object(ledger_client.subprocess, "Popen", lambda argv, **options: started.append(
                (argv[2:], options["stdout"], options["start_new_session"]))):
            reads = self.reads()
            reads.tasks(self.ids)
            reads.feed_later()
            self.assertEqual(started, [])
            with reads.only("hc:default#t1"):
                reads.tasks(None, scan=lambda: ledger_store.task_dir_stats(self.root))
            self.assertEqual(started, [])
            reads.feed_later()
            reads.feed_later()
        self.assertEqual(started, [(["reads", "feed", "--root", str(self.root.resolve())],
                                    ledger_client.subprocess.DEVNULL, True)])


if __name__ == "__main__":
    unittest.main()

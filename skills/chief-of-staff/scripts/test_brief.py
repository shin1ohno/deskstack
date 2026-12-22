"""Tests for brief.py: it writes an attempt's brief with the Skills: line and index of the current pstack version.

The pstack root and home come from this checkout (test_skill_triggers.build_fixture), so no test depends on
what is deployed on the host.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import brief
import skill_triggers as st
from test_skill_triggers import OWNER_REFRAME, REFERENCES, build_fixture

SCRIPT = Path(__file__).with_name("brief.py")
NONCE = "0123456789abcdef"
FIELDS = {"user_request": "Fix the parser; keep <n> and <id> as they are.", "outcome": "A pushed branch.",
          "sources": "src/parser.py", "authorized": "Edit the worktree.", "ownership": "src/**",
          "test_budget": "this session only"}
DRAFT = "You are the execution worker.\nTest budget: none\nAcceptance criteria:\n- x\n"


class BriefTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cos-brief-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root, self.home = build_fixture(self.tmp)
        self.dir = self.tmp / "state" / "0123456789abcdef"
        self.dir.mkdir(parents=True)

    def task(self, kind="build", attempts=1, **attempt):
        self.criteria = ["The parser keeps `<n>`.", "A test fails on main; 2 counts are saved."]
        (self.dir / "task.json").write_text(json.dumps({
            "id": "0123456789abcdef", "owner": "hc:default#t1", "cwd": "/work/repo", "task_kind": kind,
            "acceptance": self.criteria,
            "attempts": [{"number": n, "nonce": NONCE, "execution_context": {"work_root": "/work/root/%d" % n},
                          **attempt} for n in range(1, attempts + 1)]}), encoding="utf-8")

    def fields(self, **changes):
        path = self.tmp / "fields.json"
        path.write_text(json.dumps({**FIELDS, **changes}), encoding="utf-8")
        return str(path)

    def run_brief(self, *args, code=0):
        done = subprocess.run([sys.executable, str(SCRIPT), "--task-dir", str(self.dir), "--pstack-root",
                               str(self.root), "--home", str(self.home), *args], capture_output=True, text=True)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done

    def check(self, name="brief-1.md"):
        """The failed gates of the written brief, judged by skill_triggers.py itself."""
        return st.check_brief(self.dir / name, st.Overlay(str(self.root), str(self.home),
                                                          str(REFERENCES / "skills.md")))

    def lines(self, name="brief-1.md"):
        return (self.dir / name).read_text(encoding="utf-8").split("\n")

    def test_draft_gets_the_line_and_the_index(self):
        (self.dir / "brief-1.md").write_text(DRAFT, encoding="utf-8")
        done = self.run_brief("--events", "bug-fix,test-change")
        self.assertEqual(self.check(), [])
        lines = self.lines()
        at = [i for i, line in enumerate(lines) if line.startswith("Skills: events=before-done,bug-fix,test-change ")]
        self.assertEqual(len(at), 1, lines)
        self.assertEqual(lines[:at[0]] + lines[at[0] + 1:], DRAFT.split("\n"))
        self.assertTrue(lines[at[0] + 1].startswith("Acceptance criteria:"))
        self.assertIn("- *bug-fix: ", (self.dir / "skills-1.md").read_text(encoding="utf-8"))
        self.assertTrue(done.stdout.startswith("ok: %s (pstack " % (self.dir / "brief-1.md")), done.stdout)

    def test_version_is_the_one_current_names(self):
        """A pstack bump reaches the next brief; a line written for the old version is replaced."""
        (self.dir / "brief-1.md").write_text(DRAFT, encoding="utf-8")
        self.run_brief("--events", "bug-fix")
        old = (self.root / "CURRENT").read_text(encoding="utf-8").strip()
        new = "0123456789ab-r42"
        shutil.copytree(self.root / old, self.root / new)
        (self.root / "CURRENT").write_text(new + "\n", encoding="utf-8")
        self.assertEqual([f.split(":")[0] for f in self.check()], ["recompute", "index"])
        done = self.run_brief("--events", "bug-fix")
        self.assertIn("(pstack %s)" % new, done.stdout)
        self.assertEqual(self.check(), [])
        for name in ("brief-1.md", "skills-1.md"):
            text = "\n".join(self.lines(name))
            self.assertIn("/%s/skills" % new, text)
            self.assertNotIn(old, text)

    def test_a_brief_that_fails_a_gate_exits_1_and_names_it(self):
        (self.dir / "brief-1.md").write_text(st.RETIRED_LINES[0] + " read x/SKILL.md\n" + DRAFT, encoding="utf-8")
        self.assertTrue(self.run_brief("--events", "bug-fix", code=1).stdout.startswith("retired-forms: "))

    def test_refusals_leave_the_draft_alone(self):
        cases = {
            "unknown event nope": (DRAFT, ["--events", "nope"]),
            "has 2 Skills: lines": ("Skills: a\nSkills: b\n" + DRAFT, ["--events", "bug-fix"]),
            "no single 'Acceptance criteria:' line": ("You are the worker.\n", ["--events", "bug-fix"]),
        }
        for message, (draft, args) in cases.items():
            with self.subTest(message=message):
                (self.dir / "brief-1.md").write_text(draft, encoding="utf-8")
                self.assertIn(message, self.run_brief(*args, code=2).stderr)
                self.assertEqual((self.dir / "brief-1.md").read_text(encoding="utf-8"), draft)
                self.assertFalse((self.dir / "skills-1.md").exists())

    def test_a_skill_the_owner_names_must_be_placed(self):
        source = self.dir / "owner.md"
        source.write_text(OWNER_REFRAME, encoding="utf-8")
        (self.dir / "owner-request.json").write_text(json.dumps(
            {"schema": "owner-request-v1", "source_path": str(source)}), encoding="utf-8")
        (self.dir / "brief-1.md").write_text(DRAFT, encoding="utf-8")
        self.assertIn("the owner named reframe", self.run_brief("--events", "bug-fix", code=2).stderr)
        self.run_brief("--events", "bug-fix", "--owner", "reframe")
        self.assertEqual(self.check(), [])
        self.assertIn(" owner=reframe ", "\n".join(self.lines()))

    def test_fields_fill_the_worker_template(self):
        self.task()
        self.run_brief("--events", "bug-fix,before-commit", "--fields", self.fields())
        self.assertEqual(self.check(), [])
        text = "\n".join(self.lines())
        self.assertTrue(text.startswith("You are the execution worker for task 0123456789abcdef, attempt 1.\n"))
        for want in ("User request: Fix the parser; keep <n> and <id> as they are.",
                     "Working directory/repository: /work/repo", "Grants: none", "Test budget: this session only",
                     "Existing work / previous attempt: none (attempt 1)", "Controller pane: hc:default#t1",
                     "Task directory: %s" % self.dir, "Work root: /work/root/1", "Attempt nonce: " + NONCE,
                     "Inbox helper: %s" % SCRIPT.with_name("inbox.py"),
                     "  --nonce %s --kind done|failed|blocked|question|wait|step|note \\" % NONCE,
                     "`%s/envelope-1.json` (at most 16 KiB) and return only that." % self.dir):
            self.assertIn("\n%s\n" % want, text)
        self.assertIn("\nAlready given (past context in this brief): none. Recall only for what", text)
        self.assertIn("`--step <i>/<n>`", text)
        self.assertIn("%s/skills-report-1.json" % self.dir, text)
        block = text.split("\nAcceptance criteria:\n", 1)[1].split("\nExisting work", 1)[0].split("\n")
        self.assertEqual(block[1:], ["- " + c for c in self.criteria])
        self.assertIn("copy each one exactly, without the leading dash.", block[0])
        header = text.split("\n\n")[1]
        self.assertEqual(re.findall(r"<[^>]*>", header.replace(FIELDS["user_request"], "").replace(
            self.criteria[0], "")), [])

    def test_fields_default_to_the_latest_attempt(self):
        self.task(attempts=2)
        self.assertIn("missing fields: existing", self.run_brief(
            "--events", "bug-fix", "--fields", self.fields(), code=2).stderr)
        self.run_brief("--events", "bug-fix", "--fields", self.fields(existing="attempt 1 failed criterion 2"))
        self.assertEqual(self.check("brief-2.md"), [])
        text = "\n".join(self.lines("brief-2.md"))
        self.assertIn("attempt 2.\n", text)
        self.assertIn("envelope-2.json", text)
        self.assertIn("\nWork root: /work/root/2\n", text)
        self.assertFalse((self.dir / "brief-1.md").exists())

    def test_fields_refusals(self):
        self.task()
        cases = {"unknown fields: pstack": {"fields": self.fields(pstack="r5"), "args": []},
                 "attempt 3 is not reserved": {"fields": None, "args": ["--attempt", "3"]}}
        for message, case in cases.items():
            with self.subTest(message=message):
                fields = case["fields"] or self.fields()
                done = self.run_brief("--events", "bug-fix", "--fields", fields, *case["args"], code=2)
                self.assertIn(message, done.stderr)
                self.assertEqual(list(self.dir.glob("brief-*.md")), [])
        self.run_brief("--events", "bug-fix", "--fields", self.fields())
        before = self.lines()
        again = self.fields(outcome="Another outcome.")
        self.assertIn("pass --replace", self.run_brief("--events", "bug-fix", "--fields", again, code=2).stderr)
        self.assertEqual(self.lines(), before)
        self.run_brief("--events", "bug-fix", "--fields", again, "--replace")
        self.assertIn("Desired outcome: Another outcome.", self.lines())

    def test_a_template_line_without_a_field_is_refused(self):
        """A header line added to references/brief.md must not reach a worker as a raw placeholder."""
        self.task()
        changed = self.tmp / "brief.md"
        text = brief.TEMPLATE.read_text(encoding="utf-8")
        changed.write_text(text.replace("\nTest budget: <", "\nDeadline: <when>\nTest budget: <", 1), encoding="utf-8")
        task = json.loads((self.dir / "task.json").read_text(encoding="utf-8"))
        with mock.patch.object(brief, "TEMPLATE", changed), self.assertRaisesRegex(st.Refusal, "'Deadline'"):
            brief.from_template(self.dir, task, task["attempts"][0], dict(FIELDS))

    def test_review_without_a_diff_passes_for_a_review_task(self):
        """An audit declares review-no-diff alone, so its brief names no diff-review skill."""
        self.task(kind="review")
        self.run_brief("--events", "review-no-diff", "--fields", self.fields())
        self.assertEqual(self.check(), [])
        line = next(line for line in self.lines() if line.startswith("Skills: "))
        self.assertNotIn("blast-radius", line)

    def test_remote_store_reads_latest_attempt_despite_stale_export(self):
        import os
        import test_remote_store as trs
        host = trs.Host(self.tmp, "remote")
        tid = "0123456789abcdef"
        work1 = str(self.tmp / "w1")
        work2 = str(self.tmp / "w2")
        cwd = str(self.tmp / "repo")
        Path(work2).mkdir()
        Path(cwd).mkdir()
        task1 = {
            **trs.new_task(tid, owner="hc:default#t1"),
            "cwd": cwd,
            "acceptance": ["Criterion one."],
            "attempts": [{"number": 1, "nonce": NONCE, "execution_context": {"work_root": work1}}],
        }
        task2 = {
            **task1,
            "attempts": [
                task1["attempts"][0],
                {"number": 2, "nonce": "fedcba9876543210",
                 "execution_context": {"work_root": work2, "execution_cwd": cwd}},
            ],
        }
        import item_store
        import ledger_import
        seed = self.tmp / "seed"
        (seed / tid).mkdir(parents=True)
        (seed / tid / "task.json").write_text(json.dumps(task2), encoding="utf-8")
        service = item_store.SqliteItemStore(host.service)
        try:
            ledger_import.import_ledger(seed, service)
        finally:
            service.close()
        # Corrupt/revert the local task.json export back to attempt 1.
        (host.root / tid).mkdir(parents=True, exist_ok=True)
        (host.root / tid / "task.json").write_text(json.dumps(task1), encoding="utf-8")
        task_dir = host.root / tid
        env = {**os.environ, "COS_LEDGER_CONFIG": str(host.config), "COS_LEDGER_STATE": str(host.state)}
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--task-dir", str(task_dir), "--pstack-root", str(self.root),
             "--home", str(self.home), "--events", "bug-fix", "--fields", self.fields(existing="attempt 1 failed")],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue((task_dir / "brief-2.md").is_file(), list(task_dir.iterdir()))
        self.assertIn("fedcba9876543210", (task_dir / "brief-2.md").read_text(encoding="utf-8"))
        roots_file = task_dir / "evidence-roots-2.json"
        self.assertTrue(roots_file.is_file(), "brief.py must write attempt-scoped evidence-roots-2.json")
        roots_doc = json.loads(roots_file.read_text(encoding="utf-8"))
        self.assertEqual((roots_doc["task_id"], roots_doc["attempt"], roots_doc["nonce"]),
                         (tid, 2, "fedcba9876543210"))
        self.assertIn(str(Path(work2).resolve()), roots_doc["roots"])
        self.assertIn(str(Path(cwd).resolve()), roots_doc["roots"])
        self.assertIn(str(task_dir.resolve()), roots_doc["roots"])


if __name__ == "__main__":
    unittest.main()

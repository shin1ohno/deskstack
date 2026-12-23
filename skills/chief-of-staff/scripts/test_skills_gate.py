"""The Skills gate of tasks.py: launch-command and bind refuse a brief without a valid Skills: line, receive
refuses an attempt without its skills record, a waiver is recorded, and older tasks keep the old contract.

Every command is a real `tasks.py` process. HOME is a fixture with the checkout's pstack and owner skills.
"""
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import ledger_store
import skill_triggers as st
from test_quota import fixture_agent_plan, fixture_caller, legacy_new_args
from test_skill_triggers import REFERENCES, build_fixture

SCRIPTS = Path(__file__).resolve().parent
SINCE = datetime.fromisoformat("2026-12-12T09:10:00+00:00")
DRAFT = "You are the execution worker.\nAcceptance criteria:\n- fixture check\n"


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class SkillsGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cos-skills-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        root, self.home = build_fixture(self.tmp)
        self.pstack = self.home / ".agents" / "pstack"
        shutil.move(root, self.pstack)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        # A Claude plan on a terminal route must carry the worker floor.
        for floor in (self.home / ".claude/worker-floor",
                      self.home / "Projects/setup/cookbooks/claude-code/files/worker-floor"):
            floor.mkdir(parents=True)
            (floor / "impl.json").write_text("{}\n", encoding="utf-8")
            (floor / "impl.json").chmod(0o644)
        self.owner = "/fixture#controller"
        self.env = dict(os.environ, HOME=str(self.home), COS_STATE_DIR=str(self.tmp / "state"),
                        COS_CALLER_CONTEXT=fixture_caller(self.tmp, self.owner))
        created = self.call("new", "--owner", self.owner, "--topic", "Fixture", "--cwd", str(self.repo),
                            "--scope", "fixture only", "--acceptance", "fixture check", "--linear-waiver",
                            "Owner waived Linear for synthetic fixture",
                            *legacy_new_args(self.env["COS_STATE_DIR"], self.owner))
        self.task, self.dir = created["task"]["id"], Path(created["directory"])
        self.created_at(SINCE)

    def call(self, *args, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPTS / "tasks.py"), *args], env=self.env, text=True,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0 if ok else 1, done.stdout + done.stderr)
        return json.loads(done.stdout if ok else done.stderr)

    def mutate(self, command, *args, ok=True):
        return self.call(command, self.task, "--owner", self.owner, *args, ok=ok)

    def ledger(self):
        return json.loads((self.dir / "task.json").read_text(encoding="utf-8"))

    def edit(self, change):
        task = self.ledger()
        change(task)
        (self.dir / "task.json").write_text(json.dumps(task), encoding="utf-8")

    def created_at(self, moment):
        self.edit(lambda task: task.update(created_at=moment.isoformat(timespec="seconds")))

    def attempt(self, route):
        plan = fixture_agent_plan(self.tmp) if route == "agent" else fixture_agent_plan(
            self.tmp, route=route, env_set={}, env_unset=[], argv=["claude", "--model", "sonnet"],
            worker_floor=["--settings", str(self.home / ".claude/worker-floor/impl.json"),
                          "--tools", "Bash,Read,Edit,Write,Skill,ToolSearch"])
        self.mutate("attempt", "--profile", "dev", "--kind", "claude", "--model", "sonnet", "--effort", "low",
                    "--reason", "fixture", "--route", route, "--plan", plan)

    def draft(self, text=DRAFT):
        (self.dir / "brief-1.md").write_text(text, encoding="utf-8")

    def brief(self):
        """A brief written by the shipped generator, as a controller runs it."""
        self.draft()
        subprocess.run([sys.executable, str(SCRIPTS / "brief.py"), "--task-dir", str(self.dir), "--events", "bug-fix"],
                       env=self.env, check=True, capture_output=True)

    def launch(self, *args, ok=True):
        return self.mutate("launch-command", "--prompt", "read the brief", *args, ok=ok)

    def bind(self, *args, ok=True):
        return self.mutate("bind", "--session", "a0123456789abcdef", *args, ok=ok)

    def run_attempt(self, *bind_args):
        self.attempt("agent")
        self.bind(*bind_args)
        self.mutate("update", "--state", "running", "--note", "fixture", "--evidence", "observed")

    def record(self):
        line = next(l for l in (self.dir / "brief-1.md").read_text(encoding="utf-8").split("\n")
                    if l.startswith("Skills: "))
        roles = st.line_roles(line, st.record_overlay(line, str(self.pstack), str(self.home)))
        (self.dir / "skills-report-1.json").write_text(json.dumps({
            "schema": "skills-report-v1", "attempt": 1, "line_sha": hashlib.sha256(line.encode()).hexdigest(),
            "entries": [{"skill": name, "path": path, "named": how, "event": None, "fired": "start",
                         "status": "used"} for path, (how, name) in roles.items()]}), encoding="utf-8")
        return len(roles)

    def receive(self, *args, ok=True):
        evidence = self.dir / "evidence.txt"
        evidence.write_text("synthetic evidence", encoding="utf-8")
        envelope = self.dir / "envelope-1.json"
        envelope.write_text(json.dumps({
            "task_id": self.task, "attempt": 1, "status": "done", "summary": "fixture", "artifacts": [str(evidence)],
            "open_questions": [], "criteria": [{"criterion": "fixture check", "status": "pass",
                                                "evidence": str(evidence)}]}), encoding="utf-8")
        return self.mutate("receive", "--file", str(envelope), *args, ok=ok)

    # --- launch-command -------------------------------------------------------

    def test_launch_command_refuses_a_brief_without_the_line(self):
        self.attempt("herdr1")
        self.assertIn("no brief at ", self.launch(ok=False)["error"])
        self.draft()
        before = self.ledger()
        error = self.launch(ok=False)["error"]
        self.assertIn("one-line: the brief has 0 column-0 Skills: lines", error)
        self.assertIn("brief.py --task-dir %s --attempt 1" % self.dir, error)
        self.assertEqual(self.ledger(), before)

    def test_launch_command_refuses_a_retired_or_stale_line(self):
        self.attempt("herdr1")
        self.draft(st.RETIRED_LINES[0] + " read x/SKILL.md\n" + DRAFT)
        self.assertIn("retired-forms: ", self.launch(ok=False)["error"])
        self.brief()
        path = self.dir / "brief-1.md"
        current = (self.pstack / "CURRENT").read_text(encoding="utf-8").strip()
        path.write_text(path.read_text(encoding="utf-8").replace(current, current.split("-")[0] + "-r1"),
                        encoding="utf-8")
        self.assertIn("recompute: ", self.launch(ok=False)["error"])

    def test_launch_command_accepts_a_generated_brief_and_bind_reuses_the_verdict(self):
        self.attempt("herdr1")
        self.brief()
        self.assertEqual(self.launch()["argv"][0], "claude")
        self.assertEqual(self.ledger()["attempts"][0]["skills_gate"]["state"], "passed")
        # The pstack version may change between the launch and the bind; the launched brief was judged already.
        (self.pstack / "CURRENT").write_text("0123456789ab-r42\n", encoding="utf-8")
        self.mutate("bind", "--pane", "w1:p2")
        self.assertEqual(self.ledger()["attempts"][0]["pane"], "w1:p2")

    # --- bind (Agent route) -----------------------------------------------------

    def test_bind_refuses_an_agent_worker_whose_brief_has_no_line(self):
        self.attempt("agent")
        self.draft()
        self.assertIn("Skills line refused: one-line: ", self.bind(ok=False)["error"])
        self.assertIsNone(self.ledger()["attempts"][0]["session"])
        self.brief()
        self.bind()
        self.assertEqual(self.ledger()["attempts"][0]["session"], "a0123456789abcdef")

    def test_bind_judges_a_brief_changed_after_the_launch_again(self):
        self.attempt("herdr1")
        self.brief()
        self.launch()
        self.draft()
        self.assertIn("one-line: ", self.mutate("bind", "--pane", "w1:p2", ok=False)["error"])

    # --- waiver -------------------------------------------------------------------

    def test_a_waiver_is_recorded_and_covers_the_attempt(self):
        self.draft()
        self.run_attempt("--skills-waiver", "fixture: no skill fits")
        task = self.ledger()
        waiver = task["attempts"][0]["skills_gate"]["waivers"][0]
        self.assertEqual((waiver["reason"], waiver["command"], waiver["owner"]),
                         ("fixture: no skill fits", "bind", self.owner))
        self.assertEqual([r.split(":")[0] for r in waiver["refused"]], ["one-line"])
        self.assertEqual([h["skills_waiver"] for h in task["history"] if "skills_waiver" in h], [waiver])
        self.assertEqual(self.receive()["state"], "reviewing")
        self.assertEqual(st.stats(self.dir.parent, st.Overlay(str(self.pstack), str(self.home)))["waivers"], [
            {"task": self.task, "attempt": 1, "command": "bind", "reason": "fixture: no skill fits"}])

    def test_a_waiver_on_a_passing_brief_records_nothing(self):
        self.attempt("agent")
        self.brief()
        self.bind("--skills-waiver", "habit")
        gate = self.ledger()["attempts"][0]["skills_gate"]
        self.assertEqual((gate["state"], gate.get("waivers")), ("passed", None))

    # --- receive ------------------------------------------------------------------

    def test_receive_requires_the_record(self):
        self.brief()
        self.run_attempt()
        self.assertIn("skills record refused: ", self.receive(ok=False)["error"])
        task = self.ledger()
        self.assertEqual((task["state"], task.get("envelope")), ("running", None))
        count = self.record()
        report = self.dir / "skills-report-1.json"
        good = report.read_text(encoding="utf-8")
        report.write_text(json.dumps({**json.loads(good), "entries": []}), encoding="utf-8")
        self.assertIn("has 0 entries, not 1", self.receive(ok=False)["error"])
        report.write_text(good, encoding="utf-8")
        received = self.receive()
        self.assertEqual((received["state"], received["skills"]["used"]), ("reviewing", count))

    def test_receive_reads_the_version_the_line_names(self):
        """A pstack version applied while the worker ran does not refuse its record."""
        self.brief()
        self.run_attempt()
        self.record()
        old = (self.pstack / "CURRENT").read_text(encoding="utf-8").strip()
        shutil.copytree(self.pstack / old, self.pstack / "0123456789ab-r42")
        (self.pstack / "CURRENT").write_text("0123456789ab-r42\n", encoding="utf-8")
        self.assertEqual(self.receive()["state"], "reviewing")

    def test_receive_waiver_is_recorded(self):
        self.brief()
        self.run_attempt()
        self.assertEqual(self.receive("--skills-waiver", "the worker cannot write files")["state"], "reviewing")
        waiver = self.ledger()["attempts"][0]["skills_gate"]["waivers"][0]
        self.assertEqual((waiver["command"], waiver["reason"]), ("receive", "the worker cannot write files"))

    def test_a_waived_stale_line_still_needs_the_record(self):
        """A waiver at bind excuses the failed gate, not the record of the files the line names."""
        self.brief()
        (self.dir / "skills-1.md").write_text("# stale\n", encoding="utf-8")
        self.run_attempt("--skills-waiver", "index edited by hand")
        self.assertIn("skills record refused: ", self.receive(ok=False)["error"])

    # --- receive on the SQLite ledger -------------------------------------------------

    def move_to_sqlite(self):
        """Import the fixture ledger into SQLite and select that backend in the root's config.json."""
        db, root, frozen = self.tmp / "ledger.sqlite3", self.dir.parent, self.tmp / "frozen"
        root.rename(frozen)
        subprocess.run([sys.executable, str(SCRIPTS / "ledger_import.py"), "--from", str(frozen),
                        "--to", "sqlite:" + str(db), "--blobs", str(self.tmp / "import-blobs")],
                       check=True, capture_output=True, timeout=60)
        # The worker's files stay under the ledger root; the task record is only in the database.
        shutil.copytree(frozen, root, ignore=shutil.ignore_patterns("task.json"))
        (root / "config.json").write_text(json.dumps(
            {"schema": 1, "boundary": "work", "backend": "sqlite", "path": str(db)}), encoding="utf-8")
        # Only the blobs option comes from here: ledger_client.py refuses a client config with backend sqlite.
        client = self.tmp / "client.json"
        client.write_text(json.dumps({
            "schema": 1, "boundary": "work", "backend": "files", "ledger_root": str(root),
            "blobs": {"store": "local", "dir": str(self.tmp / "blobs")}}), encoding="utf-8")
        self.env["COS_LEDGER_CONFIG"] = str(client)

    def stored(self):
        store = ledger_store.open(self.dir.parent, client_config=self.env["COS_LEDGER_CONFIG"])
        try:
            return store.read_task(self.task)
        finally:
            store.close()

    def test_receive_works_on_the_sqlite_ledger(self):
        self.brief()
        self.run_attempt()
        count = self.record()
        self.move_to_sqlite()
        received = self.receive()
        self.assertEqual((received["state"], received["skills"]["used"]), ("reviewing", count))
        self.assertNotIn("errors", received["blobs"])
        self.assertIn(str(self.dir / "brief-1.md"), received["blobs"]["evidence"])
        task = self.stored()
        self.assertEqual((task["state"], task["envelope"]), ("reviewing", received["envelope"]))
        # An envelope that cites the stored copy instead of the file is received too.
        evidence, envelope = str(self.dir / "evidence.txt"), self.dir / "envelope-1.json"
        reference = "blob:sha256:" + received["blobs"]["evidence"][evidence]
        envelope.write_text(envelope.read_text(encoding="utf-8").replace(evidence, reference), encoding="utf-8")
        again = self.mutate("receive", "--file", str(envelope))
        self.assertEqual((again["state"], again["envelope"]["artifacts"]), ("reviewing", [reference]))

    def test_receive_on_the_sqlite_ledger_still_refuses_what_the_files_ledger_does(self):
        self.brief()
        self.run_attempt()
        self.move_to_sqlite()
        self.assertIn("skills record refused: ", self.receive(ok=False)["error"])
        outside = self.tmp / "envelope-1.json"
        shutil.copyfile(self.dir / "envelope-1.json", outside)
        self.assertIn("inside the task", self.mutate("receive", "--file", str(outside), ok=False)["error"])
        task = self.stored()
        self.assertEqual((task["state"], task.get("envelope")), ("running", None))
        self.assertEqual([h["note"].split(":")[0] for h in task["history"][-2:]], ["Receive refused"] * 2)

    # --- migration ------------------------------------------------------------------

    def test_the_documented_cutoff_is_the_first_gated_second(self):
        text = " ".join((REFERENCES / "skills.md").read_text(encoding="utf-8").split())
        self.assertIn("covers tasks whose `created_at` is %s or later" % SINCE.isoformat(), text)
        self.attempt("agent")
        self.assertIn("no brief at ", self.bind(ok=False)["error"])

    def test_a_task_created_before_the_cutoff_is_not_blocked(self):
        self.created_at(SINCE - timedelta(seconds=1))
        self.run_attempt()
        self.assertEqual(self.receive()["state"], "reviewing")
        self.assertNotIn("skills_gate", self.ledger()["attempts"][0])

    def test_an_old_task_launches_without_a_brief(self):
        self.created_at(SINCE - timedelta(seconds=1))
        self.attempt("herdr1")
        self.assertEqual(self.launch()["argv"][0], "claude")

    def test_an_attempt_reserved_before_the_gate_was_applied_is_not_blocked(self):
        self.attempt("agent")
        self.edit(lambda task: task["attempts"][0].pop("skills_gate"))
        self.bind()
        self.mutate("update", "--state", "running", "--note", "fixture", "--evidence", "observed")
        self.assertEqual(self.receive()["state"], "reviewing")


if __name__ == "__main__":
    unittest.main()

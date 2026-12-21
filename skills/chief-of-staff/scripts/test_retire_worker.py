"""retire-worker.sh against a stub `hc` and a stub tasks.py in a temporary directory.

The script under test is the sibling retire-worker.sh, or the file named by
RETIRE_WORKER_SCRIPT (used to show that a copy without the prune check fails
these tests). It is copied next to a stub tasks.py, and a stub `hc` comes first
on PATH, so neither the real hc nor the real ledger is ever reached.
"""
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = Path(os.environ.get("RETIRE_WORKER_SCRIPT") or HERE / "retire-worker.sh")
TASK = "0123456789abcdef"
TASK8 = TASK[:8]
OWNER = "hc:fixture#t1"
SESSION = "fixture"
ADDRESS = "t9"

STUB_HC = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    root = os.environ["STUB_ROOT"]
    path = os.path.join(root, "terminal.json")
    with open(os.path.join(root, "calls.log"), "a") as log:
        log.write(json.dumps(["hc", os.environ.get("HC_SESSION")] + sys.argv[1:]) + "\\n")
    term = json.load(open(path))
    args = sys.argv[1:]
    address = args[-1]
    def save():
        json.dump(term, open(path, "w"))
    if term.get("removed") or address != term["address"]:
        print(json.dumps({"error": {"kind": "not_found", "message": "no terminal"}}))
        sys.exit(0)
    if args[0] == "get":
        out = {"address": term["address"], "state": term["state"], "name": term["name"],
               "created_ms": term.get("created_ms", 1796664726510), "parent": term.get("parent", "t1"),
               "labels": term.get("labels", {}), "keep": False}
        if term["state"] == "live":
            out["status"] = {"state": term["status"]}
        print(json.dumps(out))
    elif args[0] == "kill":
        if not term.get("ignore_kill"):
            term["state"] = "finished"
            save()
    elif args[0] == "rm":
        if not term.get("ignore_rm"):
            term["removed"] = True
            save()
    else:
        sys.exit(64)
''')

STUB_TASKS = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    root = os.environ["STUB_ROOT"]
    with open(os.path.join(root, "calls.log"), "a") as log:
        log.write(json.dumps(["tasks.py"] + sys.argv[1:]) + "\\n")
    if sys.argv[1] == "retirable":
        # Answers for the terminal in terminal.json; retirable-mode (JSON) can lie about the class,
        # name another task, fail, or change the terminal right after answering (a race).
        path = os.path.join(root, "terminal.json")
        term = json.load(open(path))
        spec_path = os.path.join(root, "retirable-mode")
        spec = json.load(open(spec_path)) if os.path.exists(spec_path) else {}
        if spec.get("exit"):
            print(json.dumps({"error": "hc unreachable"}), file=sys.stderr)
            sys.exit(1)
        labels = term.get("labels", {})
        kind = ("retire-outside" if labels.get("cos.ledger") == "outside"
                else "retire-finished" if term["state"] == "finished" else "retire-now")
        row = {"address": term["address"], "name": term["name"], "class": spec.get("class", kind),
               "task_id": spec.get("task_id", os.environ["STUB_TASK"]),
               "created_ms": term.get("created_ms", 1796664726510), "root": spec.get("root", os.environ["COS_STATE_DIR"])}
        term.update(spec.get("after", {}))
        json.dump(term, open(path, "w"))
        print(json.dumps({"terminals": [row]}))
        sys.exit(0)
    mode = open(os.path.join(root, "prune-mode")).read().strip()
    if mode == "ok":
        print(json.dumps({"publication": {"applied": True}, "retained_anchor": "t2", "receipt": {"pane": "t9"}}))
    elif mode == "refused":
        print(json.dumps({"error": "individual pruning requires completion/settlement evidence"}), file=sys.stderr)
        sys.exit(1)
    elif mode == "error-key":
        print(json.dumps({"error": "prune target differs from original allocation"}))
    elif mode == "exit-nonzero":
        print(json.dumps({"publication": {"applied": False}}))
        sys.exit(1)
    elif mode == "not-json":
        print("Traceback (most recent call last): ...")
''')


class RetireWorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="retire-worker-")
        self.root = Path(self.tmp.name)
        skill = self.root / "skill" / "scripts"
        skill.mkdir(parents=True)
        bindir = self.root / "bin"
        bindir.mkdir()
        shutil.copyfile(SCRIPT, skill / "retire-worker.sh")
        (skill / "tasks.py").write_text(STUB_TASKS)
        (bindir / "hc").write_text(STUB_HC)
        (bindir / "hc").chmod(0o755)
        self.script = skill / "retire-worker.sh"

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, state="live", status="done", name=f"cos-{TASK}-1",
                   prune="ok", ignore_kill=False, ignore_rm=False, args=None, terminal=None, retirable=None):
        (self.root / "terminal.json").write_text(json.dumps(dict(
            address=ADDRESS, state=state, status=status, name=name,
            ignore_kill=ignore_kill, ignore_rm=ignore_rm, **(terminal or {}))))
        (self.root / "prune-mode").write_text(prune)
        mode = self.root / "retirable-mode"
        if retirable is None:
            mode.unlink(missing_ok=True)
        else:
            mode.write_text(json.dumps(retirable))
        env = dict(os.environ, STUB_ROOT=str(self.root), RETIRE_WORKER_WAIT_S="2", STUB_TASK=TASK,
                   COS_STATE_DIR=str(self.root / "state"),
                   PATH=str(self.root / "bin") + os.pathsep + os.environ.get("PATH", ""))
        env.pop("HC_SOCKET", None)
        argv = ["bash", str(self.script)] + (args if args is not None else [TASK, OWNER, SESSION, ADDRESS])
        result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
        log = self.root / "calls.log"
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, calls

    @staticmethod
    def verbs(calls):
        return [c[2] if c[0] == "hc" else c[1] for c in calls]

    def assert_not_removed(self, calls):
        self.assertNotIn("rm", [c[2] for c in calls if c[0] == "hc"])
        self.assertFalse(json.loads((self.root / "terminal.json").read_text()).get("removed"))

    def test_successful_prune_runs_hc_rm_after_it_and_confirms_not_found(self):
        result, calls = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        verbs = self.verbs(calls)
        self.assertEqual(verbs[0], "get")
        self.assertIn("kill", verbs)
        prune = verbs.index("placement-prune")
        self.assertLess(verbs.index("kill"), prune)
        self.assertEqual(verbs[prune + 1:], ["rm", "get"])
        self.assertEqual(calls[prune], ["tasks.py", "placement-prune", TASK, "--owner", OWNER, "--hc-session", SESSION])
        self.assertTrue(all(c[1] == SESSION for c in calls if c[0] == "hc"))
        self.assertIn("retired:", result.stdout)

    def test_idle_live_worker_is_settled(self):
        result, calls = self.run_script(status="idle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rm", self.verbs(calls))

    def test_finished_worker_skips_kill(self):
        result, calls = self.run_script(state="finished", status=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("kill", self.verbs(calls))
        self.assertEqual(self.verbs(calls)[-3:], ["placement-prune", "rm", "get"])

    def test_failed_prune_never_runs_hc_rm(self):
        result, calls = self.run_script(prune="refused")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("placement-prune", self.verbs(calls))
        self.assert_not_removed(calls)
        self.assertIn("not removed", result.stderr)

    def test_prune_nonzero_exit_without_error_key_never_runs_hc_rm(self):
        result, calls = self.run_script(prune="exit-nonzero")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("placement-prune", self.verbs(calls))
        self.assert_not_removed(calls)

    def test_prune_error_key_with_exit_zero_never_runs_hc_rm(self):
        result, calls = self.run_script(prune="error-key")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("placement-prune", self.verbs(calls))
        self.assert_not_removed(calls)

    def test_prune_without_json_never_runs_hc_rm(self):
        result, calls = self.run_script(prune="not-json")
        self.assertNotEqual(result.returncode, 0)
        self.assert_not_removed(calls)

    def test_unsettled_worker_is_refused_before_any_change(self):
        for status in ("working", "blocked", "unknown"):
            with self.subTest(status=status):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refused", result.stderr)
                self.assertEqual(self.verbs(calls), ["get"])

    def test_new_slug_and_id8_name_is_accepted(self):
        valid_names = (
            f"cos-plan-{TASK8}-1",
            f"cos-my-slug-2-{TASK8}-99",
            f"cos-{'a' * 16}-{TASK8}-99",
            f"cos-a-{TASK8}-1",
        )
        for name in valid_names:
            with self.subTest(name=name):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(name=name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("rm", self.verbs(calls))
                self.assertIn("retired:", result.stdout)

    def test_foreign_name_is_refused_before_any_change(self):
        bad_names = (
            "cos-fedcba9876543210-1",
            "cos-plan-fedcba98-1",
            f"x-cos-{TASK}-1",
            f"x-cos-plan-{TASK8}-1",
            f"cos-{TASK}",
            f"cos-plan-{TASK8}",
            f"cos-{TASK}x-1",
            f"cos-plan-{TASK8}x-1",
            "cos-anchor-1",
            f"cos-h-{TASK}",
            f"cos-Plan-{TASK8}-1",
            f"cos-1plan-{TASK8}-1",
            f"cos-a--b-{TASK8}-1",
            f"cos-plan--{TASK8}-1",
            f"cos-plan-{TASK8}-0",
        )
        for name in bad_names:
            for state in ("live", "finished"):
                with self.subTest(name=name, state=state):
                    (self.root / "calls.log").write_text("")
                    result, calls = self.run_script(name=name, state=state)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("refused", result.stderr)
                    self.assertEqual(self.verbs(calls), ["get"])

    def test_absent_terminal_is_refused(self):
        result, calls = self.run_script(args=[TASK, OWNER, SESSION, "t404"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.verbs(calls), ["get"])

    def test_kill_that_never_finishes_stops_before_prune(self):
        result, calls = self.run_script(ignore_kill=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("placement-prune", self.verbs(calls))
        self.assert_not_removed(calls)

    def test_terminal_still_present_after_rm_is_a_failure(self):
        result, calls = self.run_script(ignore_rm=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.verbs(calls)[-2:], ["rm", "get"])
        self.assertNotIn("retired:", result.stdout)

    def test_wrong_arguments_change_nothing(self):
        for args in ([TASK, OWNER, SESSION], ["not-hex!", OWNER, SESSION, ADDRESS]):
            with self.subTest(args=args):
                result, calls = self.run_script(args=args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])

    # --- The pre-kill retirable check (plan 87a217115737471b, T19-T21) ---------------------

    def assert_nothing_changed(self, result, calls):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refused", result.stderr)
        for verb in ("kill", "placement-prune", "rm"):
            self.assertNotIn(verb, self.verbs(calls))
        self.assert_not_removed(calls)

    def test_t19_retirable_ambiguous_or_another_task_refuses_before_kill(self):
        for spec in ({"class": "ambiguous"}, {"class": "unrecorded"}, {"class": "retire-now", "task_id": "fedcba9876543210"},
                     {"exit": True}):
            with self.subTest(retirable=spec):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(retirable=spec)
                self.assert_nothing_changed(result, calls)
                self.assertEqual(self.verbs(calls), ["get", "retirable"])
                retirable = calls[1]
                self.assertEqual(retirable, ["tasks.py", "retirable", "--owner", OWNER, "--hc-session", SESSION,
                                             "--address", ADDRESS])

    def test_t20_foreign_working_or_gate_blocked_is_refused_before_any_change(self):
        for kind in ("foreign", "working", "orphan", "gate-blocked:observe", "anchor", "retire-outside"):
            with self.subTest(retirable=kind):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(retirable={"class": kind})
                self.assert_nothing_changed(result, calls)

    def test_t21_status_or_identity_change_after_the_check_is_refused_before_kill(self):
        """Race R1/R3: retirable answered retire-now, then the worker resumed or was replaced."""
        for after in ({"status": "working"}, {"status": "blocked"}, {"created_ms": 1},
                      {"name": f"cos-{TASK}-2"}):
            with self.subTest(after=after):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(retirable={"after": after})
                self.assert_nothing_changed(result, calls)
                self.assertEqual(self.verbs(calls), ["get", "retirable", "get"])

    def test_t21_retire_worker_sets_the_ledger_root_retirable_read(self):
        root = self.root / "state-v2"
        log = self.root / "env.log"
        (self.root / "skill" / "scripts" / "tasks.py").write_text(
            STUB_TASKS.replace('\nmode = open(', '\nopen(os.path.join(root, "env.log"), "a").write(os.environ["COS_STATE_DIR"] + "\\n")\nmode = open(', 1))
        result, calls = self.run_script(retirable={"root": str(root)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text().splitlines(), [str(root)])

    # --- Outside-ledger workers: retire-worker.sh --outside (T22-T26) ----------------------

    OUTSIDE = dict(labels={"cos.ledger": "outside", "cos.task": "730a45bb056846a9", "cos.outcome": "accepted"},
                   parent="t1")

    def run_outside(self, labels=None, parent="t1", state="live", status="done", retirable=None):
        terminal = dict(self.OUTSIDE, parent=parent)
        if labels is not None:
            terminal["labels"] = labels
        return self.run_script(state=state, status=status, name="cos-rs-s44rv-oob", terminal=terminal,
                               retirable=retirable, args=["--outside", OWNER, SESSION, ADDRESS])

    def test_t22_outside_happy_path_kills_waits_removes_and_never_prunes(self):
        result, calls = self.run_outside()
        self.assertEqual(result.returncode, 0, result.stderr)
        verbs = self.verbs(calls)
        self.assertEqual(verbs[:3], ["get", "retirable", "get"])
        self.assertLess(verbs.index("kill"), verbs.index("rm"))
        self.assertEqual(verbs[-2:], ["rm", "get"])
        self.assertNotIn("placement-prune", verbs)
        self.assertTrue(all(c[1] == SESSION for c in calls if c[0] == "hc"))
        self.assertIn("retired-outside: " + ADDRESS, result.stdout)
        self.assertIn("730a45bb056846a9", result.stdout)
        (self.root / "calls.log").write_text("")
        finished, calls = self.run_outside(state="finished", status=None)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual(self.verbs(calls), ["get", "retirable", "get", "rm", "get"])

    def assert_outside_control(self):
        """Positive control: the same fixture with every gate satisfied retires."""
        result, calls = self.run_outside()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rm", self.verbs(calls))
        (self.root / "calls.log").write_text("")

    def test_t23_outside_without_an_outcome_label_is_refused(self):
        self.assert_outside_control()
        for retirable in (None, {"class": "outside-open"}, {"class": "retire-outside"}):
            for outcome in (None, "merged"):
                with self.subTest(retirable=retirable, outcome=outcome):
                    (self.root / "calls.log").write_text("")
                    labels = {"cos.ledger": "outside", "cos.task": "x"}
                    if outcome:
                        labels["cos.outcome"] = outcome
                    result, calls = self.run_outside(labels=labels, retirable=retirable or {"class": "retire-outside"})
                    self.assert_nothing_changed(result, calls)

    def test_t24_outside_of_another_parent_is_refused(self):
        self.assert_outside_control()
        for retirable in ({"class": "foreign"}, {"class": "retire-outside"}):
            with self.subTest(retirable=retirable):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_outside(parent="t7", retirable=retirable)
                self.assert_nothing_changed(result, calls)

    def test_t25_outside_with_an_allocation_tab_or_role_label_is_refused(self):
        self.assert_outside_control()
        for extra in ({"cos.allocation": "a"}, {"herdr.tab": "cos-tab-a"}, {"cos.role": "helper"}):
            with self.subTest(label=extra):
                (self.root / "calls.log").write_text("")
                labels = dict(self.OUTSIDE["labels"], **extra)
                result, calls = self.run_outside(labels=labels, retirable={"class": "retire-outside"})
                self.assert_nothing_changed(result, calls)

    def test_t26_outside_while_working_is_refused_before_any_change(self):
        for status in ("working", "blocked", "unknown"):
            with self.subTest(status=status):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_outside(status=status)
                self.assert_nothing_changed(result, calls)
                self.assertEqual(self.verbs(calls), ["get"])

    def test_t22_outside_arguments_and_ledger_classes_are_refused(self):
        terminal = OWNER.rpartition("#")[2]
        for args in (["--outside", OWNER, SESSION], ["--outside", "hc:other#t1", SESSION, ADDRESS],
                     ["--outside", "/socket#w1:p1", SESSION, ADDRESS],
                     # review N7: the owner key is a literal prefix plus one terminal address
                     ["--outside", OWNER + "#t9", SESSION, ADDRESS], ["--outside", OWNER + " x", SESSION, ADDRESS],
                     ["--outside", OWNER + "/x", SESSION, ADDRESS], ["--outside", "hc:%s#" % SESSION, SESSION, ADDRESS],
                     ["--outside", "hc:d*#" + terminal, "d*", ADDRESS], ["--outside", "hc:?#" + terminal, "?", ADDRESS],
                     ["--outside", "hc:[a-z]*#" + terminal, "[a-z]*", ADDRESS]):
            with self.subTest(args=args):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_script(args=args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(calls, [])
        for kind in ("retire-now", "retire-finished", "outside-open"):
            with self.subTest(retirable=kind):
                (self.root / "calls.log").write_text("")
                result, calls = self.run_outside(retirable={"class": kind})
                self.assert_nothing_changed(result, calls)


if __name__ == "__main__":
    unittest.main()

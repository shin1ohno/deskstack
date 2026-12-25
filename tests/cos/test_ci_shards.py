"""The shards of .github/workflows/cos.yml cover every test file and every mutant on both Python versions, and the
verdicts fail closed.

The required checks only read the result of the matrix jobs, so a shard or a version missing from a matrix would let
work that never ran pass as green.
"""

import collections
import importlib.util
import re
import subprocess
import unittest

from tests import REPO_ROOT

WORKFLOW = (REPO_ROOT / ".github/workflows/cos.yml").read_text(encoding="utf-8")
CI = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
SCRIPTS = REPO_ROOT / "skills/chief-of-staff/scripts"
VERDICTS = {"cos-ledger-tests": "ledger-tests", "cos-ledger-conformance": "ledger-conformance",
            "cos-placement-mutations": "mutations"}
# {gate: (runner, its list of mutants, the key of a mutant's name)}
GATES = {"placement": ("test_mutate_worker_placement", "GATES", "id"), "quota-agy": ("test_mutate_quota_agy", "MUTATIONS", 0)}
# The part of the mutations job whose three runners have no shards: {step: runner}.
LIFECYCLE = {"Worker retirement mutation gate": "test_mutate_retirement",
             "Pane lifecycle mutation gate": "test_mutate_pane_lifecycle", "Linear mutation gate": "test_mutate_linear"}
# The mutants that the quota/agy gate leaves out here. Only setup has the files they change and their test.
SETUP_ONLY = {"l02_profile_isolated", "l02_launch_ready", "l02_profile_home", "l06_updater_knob", "l06_config_write",
              "l07_inline_trust", "l19_emitter_blank_line", "l19_main_line"}


def job(name):
    """The text of one job, without its first line."""
    return re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", WORKFLOW, re.M | re.S).group(1)


def matrix():
    """{gate: [(shard, of), ...]} of the mutations job."""
    rows = collections.defaultdict(list)
    for gate, shard, of in re.findall(r"^ +- \{gate: ([\w-]+), shard: (\d+), of: (\d+)\}$", job("mutations"), re.M):
        rows[gate].append((int(shard), int(of)))
    return rows


def step(name, text):
    """The text of the job's one step with this name."""
    found, = [part for part in text.split("\n      - ") if part.startswith(f"name: {name}\n")]
    return re.sub(r"(?:\n      #.*)+\Z", "", found.rstrip("\n")) + "\n"   # without the comment of the next step


def load(module):
    spec = importlib.util.spec_from_file_location(module, SCRIPTS / f"{module}.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


class Triggers(unittest.TestCase):
    def test_every_pull_request_and_every_push_to_main_runs_the_workflow(self):
        # A filter on pull_request would leave the required checks pending; one on push would stop the deploys.
        for name, text in (("cos", WORKFLOW), ("ci", CI)):
            with self.subTest(name):
                self.assertIn("\non:\n  push:\n    branches: [main]\n  pull_request:\n\npermissions:\n", text)

    def test_only_an_older_run_of_the_same_pull_request_is_cancelled(self):
        # The deploy reads the checks of each commit of main, so a push to main must not end the run of another one.
        for name, text in (("cos", WORKFLOW), ("ci", CI)):
            with self.subTest(name):
                self.assertIn("\nconcurrency:\n  group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' "
                              "&& github.ref || github.sha }}\n  cancel-in-progress: true\n", text)


class PythonVersions(unittest.TestCase):
    def test_every_matrix_job_runs_on_both_versions(self):
        for name in VERDICTS.values():
            text = job(name)
            self.assertEqual(re.findall(r"^        python: (.*)$", text, re.M), ['["3.12", "3.9"]'], name)
            # A step after the ledger suite runs one file on a later Python, which nothing else in the job uses.
            later = ['"3.14"'] if name == "ledger-tests" else []
            self.assertEqual(re.findall(r"^          python-version: (.*)$", text, re.M),
                             ["${{ matrix.python }}", *later], name)
            # An exclude would drop a combination, and an include could change one.
            self.assertNotRegex(text, r"(?m)^        (?:include|exclude):")


class MutationShards(unittest.TestCase):
    def test_the_matrix_names_every_shard_of_both_gates_once(self):
        rows = matrix()
        self.assertEqual(set(rows), {*GATES, "lifecycle"})
        self.assertEqual(rows["lifecycle"], [(1, 1)])
        self.assertEqual(sum(len(shards) for shards in rows.values()), job("mutations").count("- {"))
        for gate, shards in rows.items():
            self.assertEqual(shards, [(index, len(shards)) for index in range(1, len(shards) + 1)], gate)

    def test_the_shards_deal_every_mutant_to_exactly_one_shard(self):
        for gate, (name, attribute, key) in GATES.items():
            shards = matrix()[gate]
            module = load(name)
            rows = getattr(module, attribute)
            self.assertGreater(len(rows), 400, gate)
            dealt = [id(row) for index, of in shards for row in rows[module.shard(f"{index}/{of}")]]
            self.assertEqual(sorted(dealt), sorted(id(row) for row in rows), gate)
            # The runner compares the names of its own shard only.
            self.assertEqual(len({row[key] for row in rows}), len(rows), f"{gate}: two mutants share a name")

    def test_python_39_leaves_out_only_the_mutants_that_setups_scripts_cannot_test_there(self):
        expected = {"placement": ["G19-brief"],
                    "quota-agy": ["l15_project_only_mode", "l15_profile_append", "l15_worker_home_append",
                                  "l15_shared_main_emitter"]}
        for gate, (name, attribute, _) in GATES.items():
            module = load(name)
            rows = getattr(module, attribute)
            self.assertEqual(module.left_out(rows, (3, 9, 6)), expected[gate])
            self.assertEqual(module.left_out(rows, (3, 12, 0)), [])

    def test_a_shard_outside_the_range_is_refused(self):
        for name, _, _ in GATES.values():
            module = load(name)
            for text in ("0/3", "4/3", "1", "1/0", "a/b", ""):
                with self.subTest(module=name, text=text), self.assertRaises(ValueError):
                    module.shard(text)

    def test_each_gate_has_a_step_that_passes_its_shard_to_its_runner(self):
        # A step whose condition names no gate is skipped, and a job of skipped steps is green.
        for gate, (name, _, _) in GATES.items():
            text = step(f"Chief of Staff {gate.replace('quota-agy', 'quota/agy')} mutation gate", job("mutations"))
            self.assertEqual(re.findall(r"^        if: (.*)$", text, re.M), [f"matrix.part.gate == '{gate}'"])
            self.assertIn("          SHARD: ${{ matrix.part.shard }}/${{ matrix.part.of }}\n", text)
            command = re.search(rf"python3 \S*/{name}\.py\"(?:.*\\\n)*.*\n", text).group(0)
            self.assertTrue(text.endswith(command), "the runner's exit status is not the step's")
            self.assertTrue(command.endswith(' --shard "$SHARD"\n'), command)

    def test_the_lifecycle_part_runs_each_of_its_runners(self):
        for name, runner in LIFECYCLE.items():
            text = step(name, job("mutations"))
            self.assertEqual(re.findall(r"^        if: (.*)$", text, re.M), ["matrix.part.gate == 'lifecycle'"])
            last = text.rstrip("\n").splitlines()[-1]
            self.assertRegex(last, rf'python3 "\$SKILL_IN_SETUP/scripts/{runner}\.py" --output \S+(?: --jobs \d)?$')

    def test_the_quota_agy_gate_leaves_out_only_the_mutants_of_setups_own_files(self):
        runner = load("test_mutate_quota_agy")
        left_out = {row[0]: row[1] for row in runner.MUTATIONS if row[4].startswith(runner.WORKER_PROFILES)}
        self.assertEqual(set(left_out), SETUP_ONLY)
        self.assertEqual({path for path in left_out.values() if "skills/chief-of-staff" in path}, set())


class LedgerShards(unittest.TestCase):
    def test_the_two_shards_run_every_test_file_once(self):
        self.assertEqual(re.findall(r"^        shard: (.*)$", job("ledger-tests"), re.M), ["[1, 2]"])
        text = step("Chief of Staff task ledger regression suite", job("ledger-tests"))
        self.assertIn("          SHARD: ${{ matrix.shard }}\n", text)
        self.assertNotIn("        if:", text)
        # The names of the listed files go to one suite runner, whose exit status is the step's.
        command = text[text.index("          sed "):]
        self.assertRegex(command, r"""\A          sed '[^']+' "\$files" \| xargs python3 "\$SKILL_IN_SETUP/scripts/m9_suites\.py" """
                                  r'--backend files \\\n            --timeout \d+ --out \S+ --allowed-skips \S+/ledger-suite-skips\.json"\n\Z')
        self.assertIn("set -o pipefail", text)
        # A module that hangs is ended well before the job is, so that the step can print its output.
        limit = 60 * int(re.search(r"^    timeout-minutes: (\d+)$", job("ledger-tests"), re.M).group(1))
        self.assertLessEqual(int(re.search(r"--timeout (\d+)", command).group(1)), limit / 2)
        script = re.search(r"^ +find .*?(?= > \"\$files\")", text, re.M | re.S).group(0)
        listed = []
        for shard in ("1", "2"):
            run = subprocess.run(["bash", "-eo", "pipefail", "-c", script], capture_output=True, text=True, check=True,
                                 env={"PATH": "/usr/bin:/bin", "SHARD": shard, "SKILL_IN_SETUP": str(SCRIPTS.parent)})
            listed.append(run.stdout.splitlines())
        expected = sorted(str(path) for path in SCRIPTS.glob("test_*.py") if not path.name.startswith("test_mutate_"))
        self.assertGreater(len(expected), 50)
        self.assertEqual(sorted(listed[0] + listed[1]), expected)
        self.assertLessEqual(abs(len(listed[0]) - len(listed[1])), 1)


class Evidence(unittest.TestCase):
    def test_every_matrix_job_keeps_its_evidence_when_it_fails(self):
        for name in VERDICTS.values():
            with self.subTest(name):
                last = job(name).rstrip("\n").split("\n      - ")[-1]
                self.assertRegex(last, r"\Aname: Keep .*\n        if: failure\(\)\n        uses: actions/upload-artifact@")
                self.assertIn("${{ env.EVIDENCE }}", last)


class Verdicts(unittest.TestCase):
    def test_each_required_check_always_runs_and_needs_its_shards(self):
        for verdict, shards in VERDICTS.items():
            text = job(verdict)
            self.assertIn(f"    needs: {shards}\n    if: always()\n", text)
            self.assertIn(f"          RESULT: ${{{{ needs.{shards}.result }}}}\n", text)
            self.assertNotIn("continue-on-error", text + job(shards))
            self.assertNotIn("        if:", text)

    def test_only_success_passes(self):
        # GitHub reports 'abandoned', which its documentation does not list, when no runner takes a shard.
        for verdict in VERDICTS:
            script = re.search(r"^        run: (.*)$", job(verdict), re.M).group(1)
            for result in ("success", "failure", "cancelled", "skipped", "abandoned", ""):
                run = subprocess.run(["bash", "-e", "-c", script], capture_output=True,
                                     env={"PATH": "/usr/bin:/bin", "RESULT": result})
                self.assertEqual(run.returncode == 0, result == "success", (verdict, result))


if __name__ == "__main__":
    unittest.main()

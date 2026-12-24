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
SCRIPTS = REPO_ROOT / "skills/chief-of-staff/scripts"
VERDICTS = {"cos-ledger-tests": "ledger-tests", "cos-ledger-conformance": "ledger-conformance",
            "cos-placement-mutations": "mutations"}
# {gate: (runner, its list of mutants, the key of a mutant's name)}
GATES = {"placement": ("test_mutate_worker_placement", "GATES", "id"), "quota-agy": ("test_mutate_quota_agy", "MUTATIONS", 0)}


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
    return found.rstrip("\n") + "\n"


def load(module):
    spec = importlib.util.spec_from_file_location(module, SCRIPTS / f"{module}.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


class Triggers(unittest.TestCase):
    def test_every_pull_request_and_every_push_to_main_runs_the_workflow(self):
        # A filter on pull_request would leave the required checks pending; one on push would stop the deploys.
        self.assertIn("\non:\n  push:\n    branches: [main]\n  pull_request:\n\npermissions:\n", WORKFLOW)


class PythonVersions(unittest.TestCase):
    def test_every_matrix_job_runs_on_both_versions(self):
        for name in VERDICTS.values():
            text = job(name)
            self.assertEqual(re.findall(r"^        python: (.*)$", text, re.M), ['["3.12", "3.9"]'], name)
            self.assertEqual(re.findall(r"^          python-version: (.*)$", text, re.M), ["${{ matrix.python }}"], name)
            # An exclude would drop a combination, and an include could change one.
            self.assertNotRegex(text, r"(?m)^        (?:include|exclude):")


class MutationShards(unittest.TestCase):
    def test_the_matrix_names_every_shard_of_both_gates_once(self):
        rows = matrix()
        self.assertEqual(set(rows), set(GATES))
        self.assertEqual(sum(len(shards) for shards in rows.values()), job("mutations").count("- {"))
        for gate, shards in rows.items():
            self.assertEqual(shards, [(index, len(shards)) for index in range(1, len(shards) + 1)], gate)

    def test_the_shards_deal_every_mutant_to_exactly_one_shard(self):
        for gate, shards in matrix().items():
            name, attribute, key = GATES[gate]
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


class LedgerShards(unittest.TestCase):
    def test_the_two_shards_run_every_test_file_once(self):
        self.assertEqual(re.findall(r"^        shard: (.*)$", job("ledger-tests"), re.M), ["[1, 2]"])
        text = step("Chief of Staff task ledger regression suite", job("ledger-tests"))
        self.assertIn("          SHARD: ${{ matrix.shard }}\n", text)
        self.assertNotIn("        if:", text)
        self.assertTrue(text.endswith(' xargs -P 4 -n 1 python3 -m unittest -v < "$files"\n'), text)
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

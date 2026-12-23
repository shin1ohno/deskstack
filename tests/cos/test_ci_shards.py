"""The shards of .github/workflows/cos.yml cover every test file and every mutant, and the verdicts fail closed.

The required checks cos-ledger-tests and cos-placement-mutations only read the result of the shard jobs, so a shard
missing from a matrix would let work that never ran pass as green.
"""

import collections
import importlib.util
import re
import subprocess
import unittest

from tests import REPO_ROOT

WORKFLOW = (REPO_ROOT / ".github/workflows/cos.yml").read_text(encoding="utf-8")
SCRIPTS = REPO_ROOT / "skills/chief-of-staff/scripts"
VERDICTS = {"cos-ledger-tests": "ledger-tests", "cos-placement-mutations": "mutations"}
GATES = {"placement": ("test_mutate_worker_placement", "GATES"), "quota-agy": ("test_mutate_quota_agy", "MUTATIONS")}


def job(name):
    """The text of one job, without its first line."""
    return re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", WORKFLOW, re.M | re.S).group(1)


def matrix():
    """{gate: [(shard, of), ...]} of the mutations job."""
    rows = collections.defaultdict(list)
    for gate, shard, of in re.findall(r"^ +- \{gate: ([\w-]+), shard: (\d+), of: (\d+)\}$", job("mutations"), re.M):
        rows[gate].append((int(shard), int(of)))
    return rows


def load(module):
    spec = importlib.util.spec_from_file_location(module, SCRIPTS / f"{module}.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


class MutationShards(unittest.TestCase):
    def test_the_matrix_names_every_shard_of_both_gates_once(self):
        rows = matrix()
        self.assertEqual(set(rows), set(GATES))
        self.assertEqual(sum(len(shards) for shards in rows.values()), job("mutations").count("- {"))
        for gate, shards in rows.items():
            self.assertEqual(shards, [(index, len(shards)) for index in range(1, len(shards) + 1)], gate)

    def test_the_shards_deal_every_mutant_to_exactly_one_shard(self):
        for gate, shards in matrix().items():
            name, attribute = GATES[gate]
            module = load(name)
            rows = getattr(module, attribute)
            self.assertGreater(len(rows), 400, gate)
            dealt = [id(row) for index, of in shards for row in rows[module.shard(f"{index}/{of}")]]
            self.assertEqual(sorted(dealt), sorted(id(row) for row in rows), gate)

    def test_a_shard_outside_the_range_is_refused(self):
        for name, _ in GATES.values():
            module = load(name)
            for text in ("0/3", "4/3", "1", "1/0", "a/b", ""):
                with self.subTest(module=name, text=text), self.assertRaises(ValueError):
                    module.shard(text)

    def test_each_gate_has_a_step_that_passes_its_shard_to_its_runner(self):
        # A step whose condition names no gate is skipped, and a job of skipped steps is green.
        steps = job("mutations").split("\n      - ")
        for gate, (name, _) in GATES.items():
            step, = [step for step in steps if f"        if: matrix.gate == '{gate}'\n" in step]
            command = re.search(rf"python3 \S*/{name}\.py\"(?:.*\\\n)*.*", step).group(0)
            self.assertIn('--shard "$SHARD"', command)


class LedgerShards(unittest.TestCase):
    def test_the_two_shards_run_every_test_file_once(self):
        text = job("ledger-tests")
        self.assertIn("        shard: [1, 2]\n", text)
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

    def test_only_success_passes(self):
        for verdict in VERDICTS:
            script = re.search(r"^        run: (.*)$", job(verdict), re.M).group(1)
            for result in ("success", "failure", "cancelled", "skipped", ""):
                run = subprocess.run(["bash", "-e", "-c", script], capture_output=True,
                                     env={"PATH": "/usr/bin:/bin", "RESULT": result})
                self.assertEqual(run.returncode == 0, result == "success", (verdict, result))


if __name__ == "__main__":
    unittest.main()

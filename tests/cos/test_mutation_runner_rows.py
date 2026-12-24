"""Every mutation runner of the skill runs in cos.yml, and its rows match today's code and name tests that exist.

A runner that CI does not start goes stale unseen: three rows of test_mutate_pane_lifecycle.py no longer matched the
code they were to change. These checks read the rows only and run no mutant.
"""

import ast
import contextlib
import functools
import importlib
import json
import re
import sys
import unittest

from tests import REPO_ROOT

SCRIPTS = REPO_ROOT / "skills/chief-of-staff/scripts"
WORKFLOW = (REPO_ROOT / ".github/workflows/cos.yml").read_text(encoding="utf-8")


@contextlib.contextmanager
def scripts_on_path():
    sys.path.insert(0, str(SCRIPTS))
    try:
        yield
    finally:
        sys.path.remove(str(SCRIPTS))


def load(name):
    with scripts_on_path():
        return importlib.import_module(name)


@functools.lru_cache(maxsize=None)
def tests_of(module):
    """{"module.Class.test"} of a test file, with the tests a class inherits from another one of the file.

    The file is read, not imported."""
    tree = ast.parse((SCRIPTS / f"{module}.py").read_text(encoding="utf-8"))
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}

    def tests(case):
        own = {node.name for node in case.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test")}
        return own.union(*(tests(classes[base.id]) for base in case.bases
                           if isinstance(base, ast.Name) and base.id in classes))
    return {f"{module}.{name}.{test}" for name, case in classes.items() for test in tests(case)}


class RunnersInCiTest(unittest.TestCase):
    def test_a_step_of_the_workflow_starts_every_runner(self):
        runners = {path.name for path in SCRIPTS.glob("test_mutate_*.py")}
        self.assertGreater(len(runners), 5)
        started = set(re.findall(r'^ +(?:run: )?python3 "\$SKILL_IN_SETUP/scripts/(test_mutate_\w+\.py)"',
                                 WORKFLOW, re.M))
        self.assertEqual(started, runners)


class PaneLifecycleRowsTest(unittest.TestCase):
    def test_every_row_changes_the_code_and_names_a_test(self):
        runner = load("test_mutate_pane_lifecycle")
        self.assertGreater(len(runner.GATES), 40)
        # Only the function that a row changes is parsed for each row: tasks_impl.py takes a second on its own.
        functions = {}
        for name in {runner.module_of(gate) for gate in runner.GATES}:
            source = (SCRIPTS / name).read_text(encoding="utf-8")
            functions.update({(name, node.name): ast.unparse(node) + "\n" for node in ast.parse(source).body
                              if isinstance(node, ast.FunctionDef)})
        for gate in runner.GATES:
            with self.subTest(gate=gate[0]):
                source = functions[runner.module_of(gate), gate[1].rsplit(":", 1)[-1]]
                self.assertNotEqual(runner.mutated(source, gate), source)
                self.assertIn(runner.test_of(gate), tests_of(runner.test_of(gate).split(".")[0]))


class RetirementRowsTest(unittest.TestCase):
    def test_every_row_changes_the_code_and_names_a_test(self):
        runner = load("test_mutate_retirement")
        self.assertGreater(len(runner.GATES), 50)
        for gate in runner.GATES:
            with self.subTest(gate=gate["id"]):
                self.assertIn(gate["test"], tests_of(gate["test"].split(".")[0]))
                if "/" not in gate["module"]:   # the others change hooks, which only the setup repository has
                    source = (SCRIPTS / gate["module"]).read_text(encoding="utf-8")
                    self.assertNotEqual(runner.mutate(source, gate), source)


class RemoteExemptionsTest(unittest.TestCase):
    def test_every_exemption_names_a_test(self):
        # CI does not run all suites on remote-inproc, so nothing else notices an exemption whose test was renamed.
        entries = json.loads((SCRIPTS / "m9-suite-exemptions.json").read_text(encoding="utf-8"))
        self.assertGreater(len(entries), 0)
        self.assertEqual([entry["test"] for entry in entries
                          if entry["test"] not in tests_of(entry["test"].split(".")[0])], [])


if __name__ == "__main__":
    unittest.main()

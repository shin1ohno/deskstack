"""test_mutate_ledger_invariants.py counts a mutant as killed only when a named test fails on an assertion.

Each case runs the runner's main() on a small directory of its own: one module, its tests and a list of mutations.
"""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT

RUNNER = REPO_ROOT / "skills/chief-of-staff/scripts/test_mutate_ledger_invariants.py"
GUARD = '''def admit(value):
    if value < 0:
        raise ValueError("negative")
    return value
'''
TESTS = '''import json, unittest
from pathlib import Path
import guard

class GuardTest(unittest.TestCase):
    def test_negative_is_refused(self):
        with self.assertRaises(ValueError):
            guard.admit(-1)

    def test_value_is_returned(self):
        self.assertEqual(guard.admit(2) + 0, 2)

    def test_reads_a_data_file(self):
        limit = json.loads(Path(__file__).with_name("limit.json").read_text())
        self.assertEqual(guard.admit(limit), 5)

class DynamoLocalConformance(unittest.TestCase):
    def test_value_is_returned(self):
        self.assertEqual(guard.admit(2), 2)
'''
NEGATIVE, VALUE = "test_guard.GuardTest.test_negative_is_refused", "test_guard.GuardTest.test_value_is_returned"
DATA, DYNAMO = "test_guard.GuardTest.test_reads_a_data_file", "test_guard.DynamoLocalConformance.test_value_is_returned"
NO_CHECK = [("guard.py", "if value < 0:", "if False:")]


class LedgerMutationRunnerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.scripts = self.base / "scripts"
        self.scripts.mkdir()
        for name, text in (("guard.py", GUARD), ("test_guard.py", TESTS), ("limit.json", "5\n")):
            (self.scripts / name).write_text(text, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("mutate_ledger_invariants", RUNNER)
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)

    def run_rows(self, rows, *options):
        """(exit status, summary.json, stderr) of one run over rows, without a DynamoDB endpoint."""
        output = self.base / "out"
        environment = {name: value for name, value in os.environ.items() if name != "COS_LEDGER_DYNAMODB_ENDPOINT"}
        errors = io.StringIO()
        with mock.patch.object(self.runner, "HERE", self.scripts), \
                mock.patch.object(self.runner, "MUTATIONS", rows), \
                mock.patch.dict(os.environ, environment, clear=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            status = self.runner.main(["--output", str(output), *options])
        summary = output / "summary.json"
        return status, json.loads(summary.read_text()) if summary.exists() else None, errors.getvalue()

    def test_a_named_test_that_fails_kills_its_mutant(self):
        status, summary, _ = self.run_rows([("no check", NO_CHECK, [NEGATIVE])])
        self.assertEqual((status, [row["killed"] for row in summary["mutations"]]), (0, [True]))

    def test_a_mutant_that_only_errors_is_not_killed(self):
        # The addition raises TypeError before the assertion: the test proves nothing about the guard.
        rows = [("wrong type", [("guard.py", "    return value\n", "    return None\n")], [VALUE]),
                ("missing name", [("guard.py", "def admit(value):", "def refuse(value):")], [NEGATIVE])]
        status, summary, _ = self.run_rows(rows)
        self.assertEqual((status, [row["killed"] for row in summary["mutations"]]), (1, [False, False]))

    def test_a_row_may_name_the_error_its_test_ends_with(self):
        edits = [("guard.py", "    return value\n", "    return None\n")]
        rows = [("the named error", edits, [VALUE], "TypeError: unsupported operand"),
                ("another error", edits, [VALUE], "ValueError: negative")]
        status, summary, _ = self.run_rows(rows)
        self.assertEqual((status, [row["killed"] for row in summary["mutations"]]), (1, [True, False]))

    def test_a_failure_beside_an_error_is_not_a_kill(self):
        edits = [("guard.py", "    return value\n", "    return None\n"), *NO_CHECK]
        status, summary, _ = self.run_rows([("both", edits, [NEGATIVE, VALUE])])
        self.assertEqual((status, summary["mutations"][0]["killed"]), (1, False))

    def test_a_mutant_that_does_not_parse_is_refused(self):
        with self.assertRaises(SystemExit) as stopped:
            self.run_rows([("syntax", [("guard.py", "if value < 0:", "if value <:")], [NEGATIVE])])
        self.assertIn("guard.py", str(stopped.exception.code))

    def test_the_mutated_copy_holds_the_data_files_its_tests_read(self):
        edits = [("guard.py", "    return value\n", "    return value + 1\n")]
        status, summary, _ = self.run_rows([("off by one", edits, [DATA])])
        self.assertEqual((status, summary["mutations"][0]["killed"]), (0, True))

    def test_a_mutant_without_its_fixture_is_recorded_as_skipped(self):
        rows = [("no check", NO_CHECK, [NEGATIVE]), ("dynamo only", NO_CHECK, [DYNAMO])]
        status, summary, _ = self.run_rows(rows)
        self.assertEqual(status, 0)
        self.assertEqual([row["mutation"] for row in summary["mutations"]], ["no check"])
        self.assertEqual([row["mutation"] for row in summary["skipped"]], ["dynamo only"])

    def test_the_ci_option_refuses_to_run_without_the_dynamodb_fixture(self):
        status, summary, errors = self.run_rows([("dynamo only", NO_CHECK, [DYNAMO])], "--require-dynamodb")
        self.assertEqual((status, summary), (2, None))
        self.assertIn("COS_LEDGER_DYNAMODB_ENDPOINT", errors)

    def test_a_failing_baseline_stops_the_run_and_shows_its_log(self):
        (self.scripts / "guard.py").write_text(GUARD.replace("value < 0", "value < 9"), encoding="utf-8")
        status, summary, errors = self.run_rows([("no check", [("guard.py", "if value < 9:", "if False:")], [VALUE])])
        self.assertEqual((status, summary["mutations"]), (1, []))
        self.assertIn("test_value_is_returned", errors)


if __name__ == "__main__":
    unittest.main()

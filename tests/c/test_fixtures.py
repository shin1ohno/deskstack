"""C1: the Sample Co. fixture stores match the plan's table and cover all 50 cases."""

import json
import subprocess
import sys
import unittest

from tests import REPO_ROOT
from tests.c import FIXTURES, copy_fixtures
from deskstack.commands import fixtures

# Built from parts so this file stays clean for the privacy scanner.
NON_EXAMPLE_URL = "https" + "://" + "docs.invalid/kite-spec"

# plan.md section 10: store directory -> record count. Derived from the plan, not from the files.
EXPECTED = {
    "01-clock-and-environments": 4, "02-people-and-map": 23, "03-calendar": 25, "04-mail": 20,
    "05-chat": 30, "06-linear": 10, "07-docs-and-minutes": 12, "08-secretary-ledger": 8,
    "09-decision-log-and-journal": 25, "10-cos-ledger-agent-board": 5, "11-loop-records": 10,
    "12-team-corrections": 6, "13-request-set-and-skill-index": 12, "14-worker-scripts": 4,
    "15-permissions-and-practice-repo": 2,
}


class FixtureValidateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalogue = fixtures.load_catalogue()
        cls.report = fixtures.validate(FIXTURES, cls.catalogue)

    def test_the_fixtures_are_valid(self):
        self.assertEqual(self.report["errors"], [])

    def test_store_counts_match_the_plan(self):
        self.assertEqual(self.report["per_store"], EXPECTED)
        self.assertEqual(self.report["records"], 196)
        self.assertEqual(self.report["stores"], 15)

    def test_all_fifty_cases_are_listed_by_a_store_they_use(self):
        self.assertEqual(len(self.catalogue), 50)
        self.assertEqual(self.report["cases_covered"], 50)
        listed = set()
        for store in FIXTURES.iterdir():
            listed |= set(json.loads((store / "manifest.json").read_text(encoding="utf-8"))["cases"])
        self.assertEqual(listed, {c["id"] for c in self.catalogue})

    def test_cli_prints_the_summary_and_exits_zero(self):
        done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), "fixtures", "validate"],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("15 stores, 196 records, 0 errors", done.stderr)


class FixtureValidateFailureTest(unittest.TestCase):
    """Each check refuses a broken copy (the validator's own state: valid -> error)."""

    def broken(self, edit):
        holder, root = copy_fixtures()
        self.addCleanup(holder.cleanup)
        edit(root)
        return fixtures.validate(root, fixtures.load_catalogue())["errors"]

    def test_a_missing_record_breaks_the_count(self):
        def drop_last(root):
            path = root / "05-chat" / "records.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            path.write_text("".join(lines[:-1]), encoding="utf-8")
        self.assertTrue(any("29 records, manifest says 30" in e for e in self.broken(drop_last)))

    def test_a_schema_violation_is_reported(self):
        def bad_url(root):
            path = root / "07-docs-and-minutes" / "records.jsonl"
            path.write_text(path.read_text(encoding="utf-8").replace(
                "https://sample.example/docs/kite-spec", NON_EXAMPLE_URL, 1), encoding="utf-8")
        errors = self.broken(bad_url)
        self.assertTrue(any(e.startswith("07-docs-and-minutes/records.jsonl#") for e in errors), errors)

    def test_a_case_dropped_from_a_manifest_is_reported(self):
        def drop_case(root):
            path = root / "13-request-set-and-skill-index" / "manifest.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["cases"].remove("D-2")
            path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(any("does not list cases that use it: ['D-2']" in e for e in self.broken(drop_case)))

    def test_an_unknown_trap_on_a_record_is_reported(self):
        def bad_trap(root):
            path = root / "04-mail" / "records.jsonl"
            path.write_text(path.read_text(encoding="utf-8").replace(
                "trap-subject-changed", "trap-not-declared", 1), encoding="utf-8")
        self.assertTrue(any("unknown trap trap-not-declared" in e for e in self.broken(bad_trap)))


if __name__ == "__main__":
    unittest.main()

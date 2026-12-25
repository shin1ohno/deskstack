"""`deskstack route`, `brief` and `metrics` as the secretary skill calls them: argv in, exit status and output out."""

import json
import os
import subprocess
import sys

from tests import REPO_ROOT
from tests.a import HomeTestCase
from deskstack import contracts, worker_brief

NONE = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1, "independent_check": False,
        "answerable_from_context": False}
REQUEST = {"goal": "Prepare the weekly meeting", "work_type": "expand", "success": ["Three decisions at most"],
           "acceptance": ["Every guess is marked"]}


def deskstack(*args):
    return subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), *args], capture_output=True,
                          text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=60)


class CliEntriesTest(HomeTestCase):
    def assert_refused(self, done, code, command):
        """The exit status, nothing on stdout, and on stderr the command that refused, without a traceback."""
        self.assertEqual((done.returncode, done.stdout), (code, ""), done.stderr)
        self.assertIn(f"deskstack {command}", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_route_prints_a_decision_of_the_contract(self):
        done = deskstack("route", "--facts", json.dumps(NONE), "--work-type", "dig")
        self.assertEqual(done.returncode, 0, done.stderr)
        decision = json.loads(done.stdout)
        self.assertEqual(contracts.validate(decision, contracts.load_schema("route")), [])
        self.assertEqual((decision["lane"], decision["work_type"]), ("light", "dig"))

    def test_route_reads_its_facts_and_options(self):
        heavy = deskstack("route", "--facts", json.dumps({**NONE, "writes_repo": True}), "--work-type", "develop")
        self.assertEqual(json.loads(heavy.stdout)["lane"], "heavy", heavy.stderr)
        retried = deskstack("route", "--facts", json.dumps(NONE), "--work-type", "dig", "--light-failures", "9")
        self.assertIn("retry_exhausted", json.loads(retried.stdout)["reasons"], retried.stderr)

    def test_route_refuses_facts_it_cannot_use(self):
        for facts in ("not json", "{}", json.dumps({**NONE, "deliverables": "many"})):
            with self.subTest(facts=facts):
                self.assert_refused(deskstack("route", "--facts", facts, "--work-type", "dig"), 1, "route")

    def test_brief_prints_the_brief_of_the_request(self):
        done = deskstack("brief", "--request", json.dumps(REQUEST))
        self.assertEqual((done.returncode, done.stdout), (0, worker_brief.build(REQUEST)), done.stderr)
        self.assertIn(REQUEST["goal"], done.stdout)

    def test_brief_refuses_a_request_without_its_parts(self):
        for request in ("not json", json.dumps({**REQUEST, "acceptance": []})):
            with self.subTest(request=request):
                self.assert_refused(deskstack("brief", "--request", request), 1, "brief")

    def test_metrics_prints_the_weekly_sheet_in_both_formats(self):
        end = "2027-01-18T00:00:00+09:00"
        as_json = deskstack("metrics", "weekly", "--format", "json", "--end", end)
        self.assertEqual(as_json.returncode, 0, as_json.stderr)
        self.assertIsInstance(json.loads(as_json.stdout), dict)
        markdown = deskstack("metrics", "weekly", "--end", end)
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertTrue(markdown.stdout.startswith("#"), markdown.stdout[:80])

    def test_metrics_refuses_an_end_that_is_no_time(self):
        self.assert_refused(deskstack("metrics", "weekly", "--end", "yesterday"), 1, "metrics")

    def test_wrong_usage_exits_2(self):
        for args in (("route",), ("route", "--facts", "{}", "--work-type", "nap"), ("brief",), ("metrics", "daily")):
            with self.subTest(args=args):
                self.assert_refused(deskstack(*args), 2, args[0])


if __name__ == "__main__":
    import unittest
    unittest.main()

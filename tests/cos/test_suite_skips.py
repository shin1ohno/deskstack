"""m9_suites.py --allowed-skips fails a run in which a test was skipped that nobody allowed, and --timeout one that hangs.

unittest ends with OK when it skips a test, so a runner image without ruby, node or unshare would drop those tests
unseen. Each case runs the suite runner on a small directory of its own.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT

RUNNER = REPO_ROOT / "skills/chief-of-staff/scripts/m9_suites.py"
SUITE = '''import unittest

class ToolTest(unittest.TestCase):
    @unittest.skip("ruby is not on PATH")
    def test_needs_ruby(self):
        pass

    def test_plain(self):
        pass
'''
CLASS_SKIP = '''import unittest

class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("webrick is not available")

    def test_page(self):
        pass
'''
RUBY = {"test": "test_tool.ToolTest.test_needs_ruby", "reason": "ruby is not on PATH", "why": "another job runs it"}


class AllowedSkipsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.suites = self.base / "suites"
        self.suites.mkdir()
        self.write("test_tool.py", SUITE)

    def write(self, name, text):
        (self.suites / name).write_text(text, encoding="utf-8")

    def run_suites(self, allowed=None, *options):
        """(exit status, the failed entries, stderr)."""
        if allowed is not None:
            path = self.base / "allowed.json"
            path.write_text(json.dumps(allowed), encoding="utf-8")
            options += ("--allowed-skips", str(path))
        done = subprocess.run([sys.executable, str(RUNNER), "--backend", "files", "--out", str(self.base / "out"),
                               "--suites", str(self.suites), *options], capture_output=True, text=True, timeout=120)
        return done.returncode, json.loads(done.stdout)["failed"] if done.stdout else None, done.stderr

    def test_a_skip_that_the_list_does_not_name_fails(self):
        code, failed, _ = self.run_suites([])
        self.assertEqual((code, failed), (1, ["test_tool.ToolTest.test_needs_ruby (skipped: ruby is not on PATH)"]))

    def test_a_listed_skip_passes_by_test_class_or_module(self):
        for name in (RUBY["test"], "test_tool.ToolTest", "test_tool"):
            with self.subTest(name):
                self.assertEqual(self.run_suites([{**RUBY, "test": name}])[:2], (0, []))

    def test_a_listed_test_that_is_skipped_for_another_reason_fails(self):
        self.assertEqual(self.run_suites([{**RUBY, "reason": "node is not on PATH"}])[0], 1)

    def test_a_class_that_skips_itself_fails(self):
        self.write("test_tool.py", CLASS_SKIP)
        code, failed, _ = self.run_suites([])
        self.assertEqual((code, len(failed)), (1, 1))
        self.assertIn("webrick is not available", failed[0])

    def test_an_entry_that_names_no_test_fails(self):
        code, failed, _ = self.run_suites([RUBY, {**RUBY, "test": "test_tool.ToolTest.test_gone"}])
        self.assertEqual((code, failed), (1, ["test_tool.ToolTest.test_gone (allowed to skip, but no such test)"]))

    def test_an_entry_of_a_module_that_did_not_run_is_ignored(self):
        self.assertEqual(self.run_suites([RUBY, {**RUBY, "test": "test_other.OtherTest"}])[:2], (0, []))

    def test_an_entry_without_a_reason_why_is_refused(self):
        self.assertEqual(self.run_suites([{**RUBY, "why": " "}])[:2], (2, None))

    def test_a_module_without_tests_fails(self):
        self.write("test_empty.py", "")
        self.assertEqual(self.run_suites([RUBY])[:2], (1, ["test_empty (ran no test)"]))

    def test_the_output_of_a_failed_module_is_printed(self):
        self.write("test_tool.py", SUITE.replace("def test_plain(self):\n        pass",
                                                 "def test_plain(self):\n        self.assertEqual('left', 'right')"))
        code, _, errors = self.run_suites([RUBY])
        self.assertEqual(code, 1)
        self.assertIn("'left' != 'right'", errors)

    def test_a_module_that_hangs_fails_and_its_output_names_the_test(self):
        self.write("test_hang.py", "import time\nimport unittest\n\n\nclass HangTest(unittest.TestCase):\n"
                                   "    def test_never_ends(self):\n        time.sleep(600)\n")
        code, failed, errors = self.run_suites(None, "--timeout", "5")
        self.assertEqual((code, failed), (1, ["test_hang (ended with timeout after 5.0 s)"]))
        self.assertIn("test_never_ends", errors)

    def test_without_the_option_a_skip_passes(self):
        self.assertEqual(self.run_suites()[:2], (0, []))


if __name__ == "__main__":
    unittest.main()

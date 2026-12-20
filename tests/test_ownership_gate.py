"""GT08: one owner per path; a stream branch changes only its own paths."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT

SCRIPT = REPO_ROOT / "tools" / "check_ownership.py"
spec = importlib.util.spec_from_file_location("check_ownership", SCRIPT)
check_ownership = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_ownership)

OWNERS = {"bootstrap": ["README.md", "contracts/"], "A": ["lib/a.py", "tests/a/"],
          "B": ["lib/b.py"], "C": ["fixtures/"]}
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@sample.example",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@sample.example"}


class Repo:
    """A throwaway git repository with contracts/ownership.json."""

    def __init__(self, root: Path, owners: dict):
        self.root = root
        self.git("init", "-q", "-b", "main")
        self.write("contracts/ownership.json", json.dumps({"v": 1, "owners": owners}))
        self.write("README.md", "# t\n")
        self.commit("bootstrap")
        self.git("branch", "integration")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), "-c", "commit.gpgsign=false", *args],
                              check=True, capture_output=True, text=True, env=ENV).stdout

    def write(self, rel, text="x\n"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def check(self, branch, base="integration"):
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(self.root),
                               "--branch", branch, "--base", base],
                              capture_output=True, text=True, env=ENV)


class OwnershipStructureTest(unittest.TestCase):
    def test_entries_held_by_two_owners_are_reported(self):
        owners = {**OWNERS, "B": ["lib/b.py", "tests/a/helpers.py"]}
        self.assertEqual(len(check_ownership.overlaps(owners)), 1)

    def test_path_without_owner_is_reported(self):
        errors = check_ownership.unowned_or_shared(OWNERS, ["README.md", "notes.txt"])
        self.assertEqual(errors, ["no owner: notes.txt"])

    def test_repository_ownership_map_is_consistent(self):
        owners = check_ownership.load(REPO_ROOT / "contracts" / "ownership.json")
        self.assertEqual(check_ownership.overlaps(owners), [])


class BranchCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name), OWNERS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stream_branch_changing_its_own_path_passes(self):
        self.repo.git("checkout", "-q", "-b", "stream-a/work", "integration")
        self.repo.write("lib/a.py")
        self.repo.commit("A1")
        result = self.repo.check("stream-a/work")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_stream_branch_changing_another_streams_path_fails(self):
        self.repo.git("checkout", "-q", "-b", "stream-a/work", "integration")
        self.repo.write("lib/b.py")
        self.repo.commit("A touches B")
        result = self.repo.check("stream-a/work")
        self.assertEqual(result.returncode, 1)
        self.assertIn("lib/b.py", result.stdout)

    def test_merging_another_streams_branch_is_not_a_violation(self):
        self.repo.git("checkout", "-q", "-b", "stream-b/work", "integration")
        self.repo.write("lib/b.py")
        self.repo.commit("B1")
        self.repo.git("checkout", "-q", "-b", "stream-a/work", "integration")
        self.repo.write("lib/a.py")
        self.repo.commit("A1")
        self.repo.git("merge", "-q", "--no-ff", "--no-edit", "stream-b/work")
        result = self.repo.check("stream-a/work")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_branch_without_owner_prefix_fails(self):
        self.repo.git("checkout", "-q", "-b", "misc", "integration")
        self.assertEqual(self.repo.check("misc").returncode, 1)

    def test_tracked_file_without_owner_fails_on_any_branch(self):
        self.repo.write("stray.txt")
        self.repo.commit("stray")
        result = self.repo.check("integration")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no owner: stray.txt", result.stdout)


if __name__ == "__main__":
    unittest.main()

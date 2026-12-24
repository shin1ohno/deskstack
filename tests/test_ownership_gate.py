"""GT08: every tracked path has exactly one owner, whatever the branch is called."""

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
          "B": ["lib/b.py"], "C": ["fixtures/"], "cos": ["skills/chief-of-staff/"]}
REPOSITORY_OWNERS = check_ownership.load(REPO_ROOT / "contracts" / "ownership.json")
# Paths plan-v2 section 3.4 gives the cos owner; the last three move from A.
COS_PATHS = ["skills/chief-of-staff/SKILL.md", "skills/chief-of-staff/scripts/tasks.py",
             "skills/retro/SKILL.md", "agents/session-retrospective.md",
             ".github/workflows/cos.yml", "tests/cos/test_probe.py",
             "lib/deskstack/ledger.py", "lib/deskstack/cos_reader.py",
             "lib/deskstack/commands/ledger.py"]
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

    def check(self):
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(self.root)],
                              capture_output=True, text=True, env=ENV)


class OwnershipStructureTest(unittest.TestCase):
    def test_entries_held_by_two_owners_are_reported(self):
        owners = {**OWNERS, "B": ["lib/b.py", "tests/a/helpers.py"]}
        self.assertEqual(len(check_ownership.overlaps(owners)), 1)

    def test_path_without_owner_is_reported(self):
        errors = check_ownership.unowned_or_shared(OWNERS, ["README.md", "notes.txt"])
        self.assertEqual(errors, ["no owner: notes.txt"])

    def test_path_with_two_owners_is_reported(self):
        owners = {**OWNERS, "B": ["lib/b.py", "tests/a/helpers.py"]}
        errors = check_ownership.unowned_or_shared(owners, ["tests/a/helpers.py", "tests/a/test_a.py"])
        self.assertEqual(errors, ["two owners ['A', 'B']: tests/a/helpers.py"])

    def test_repository_ownership_map_is_consistent(self):
        self.assertEqual(check_ownership.overlaps(REPOSITORY_OWNERS), [])

    def test_the_cos_paths_belong_to_cos_alone(self):
        for path in [*COS_PATHS, "vendor/pstack/upstream/skills/tdd/SKILL.md"]:
            with self.subTest(path=path):
                self.assertEqual(check_ownership.owners_of(REPOSITORY_OWNERS, path), ["cos"])


class CommandTest(unittest.TestCase):
    """The command on a repository, on branches with and without an owner's name in front."""

    BRANCHES = ("fix/x", "feat/x", "misc", "cos/probe", "bootstrap/x", "stream-a/work", "integration")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name), OWNERS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_branch_may_change_paths_of_several_owners(self):
        for branch in self.BRANCHES:
            with self.subTest(branch=branch):
                self.repo.git("checkout", "-q", "-b", branch, "main")
                for path in ("README.md", "lib/a.py", "lib/b.py", "skills/chief-of-staff/SKILL.md"):
                    self.repo.write(path, f"{branch}\n")
                self.repo.commit("change across owners")
                result = self.repo.check()
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_remote_integration_branch_plays_no_part(self):
        self.repo.git("update-ref", "refs/remotes/origin/integration", "main")
        self.repo.git("checkout", "-q", "-b", "stream-a/work", "main")
        self.repo.write("lib/b.py")
        self.repo.commit("another owner's path, not on integration")
        result = self.repo.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_tracked_file_without_owner_fails_on_any_branch(self):
        self.repo.write("stray.txt")
        self.repo.commit("stray")
        for branch in self.BRANCHES:
            with self.subTest(branch=branch):
                self.repo.git("checkout", "-q", "-b", branch, "main")
                result = self.repo.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn("no owner: stray.txt", result.stdout)

    def test_tracked_file_with_two_owners_fails(self):
        self.repo.write("contracts/ownership.json",
                        json.dumps({"v": 1, "owners": {**OWNERS, "B": ["lib/b.py", "lib/a.py"]}}))
        self.repo.write("lib/a.py")
        self.repo.commit("two owners")
        result = self.repo.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("two owners ['A', 'B']: lib/a.py", result.stdout)


if __name__ == "__main__":
    unittest.main()

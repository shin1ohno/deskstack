"""skills/chief-of-staff/DEPLOY names exactly the files a release of the skill needs.

The setup repository's release program builds each host's copy of the skill from the files DEPLOY names and nothing
else, so a runtime file that DEPLOY leaves out is missing on every host. scripts/ledger_move.py was such a file. It
came after DEPLOY, and the ledger move runbook runs it from the deployed skill.

These tests hold the release convention. Every tracked file of the skill ships except DEPLOY itself, the tests
(scripts/test_*.py) and the eval cases (evals/). Every script that a shipped document names ships too.
"""

import re
import subprocess
import unittest

from tests import REPO_ROOT

SKILL = "skills/chief-of-staff"
TEST_SCRIPT = re.compile(r"scripts/test_[^/]*\.py")
# A script path in a document, such as `<skill-dir>/scripts/ledger_move.py`. Group 1 is the skill directory written
# in front of it, if any, so that skills/<other>/scripts/<name> is not read as a script of this skill.
SCRIPT_REFERENCE = re.compile(r"(?:skills/([\w.-]+)/)?scripts/([\w.-]*\w)")


def entries(text):
    """The entries of a DEPLOY list as the release program reads them: stripped, without blank and # lines."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def ships(path):
    """Whether a repository path of the skill belongs in a release."""
    relative = path.removeprefix(SKILL + "/")
    return relative != "DEPLOY" and not relative.startswith("evals/") and not TEST_SCRIPT.fullmatch(relative)


def tracked_files():
    """The skill's tracked files, as repository paths."""
    out = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", SKILL], check=True,
                         capture_output=True).stdout
    return sorted(path for path in out.decode("utf-8").split("\0") if path)


def deploy_problems(listed, tracked, documents):
    """What keeps listed (the DEPLOY entries) from being the skill's release, as sorted tuples. [] when nothing does.

    tracked holds the skill's tracked files and documents maps a shipped document's path to its text.
    """
    problems = {("listed twice", entry) for entry in listed if listed.count(entry) > 1}
    runtime = {path for path in tracked if ships(path)}
    problems |= {("not listed", path) for path in runtime - set(listed)}
    problems |= {("listed, not a shipped file", entry) for entry in set(listed) - runtime}
    for document, text in documents.items():
        for match in SCRIPT_REFERENCE.finditer(text):
            path = f"{SKILL}/scripts/{match.group(2)}"
            if match.group(1) in (None, "chief-of-staff") and ships(path) and path not in listed:
                problems.add(("named, not listed", path, document))
    return sorted(problems)


class DeployListTest(unittest.TestCase):
    def setUp(self):
        self.tracked = tracked_files()
        self.listed = entries((REPO_ROOT / SKILL / "DEPLOY").read_text(encoding="utf-8"))
        self.documents = {path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in self.tracked
                          if ships(path) and path.endswith((".md", ".yaml"))}

    def test_deploy_lists_every_runtime_file_and_every_script_the_documents_name(self):
        self.assertEqual(deploy_problems(self.listed, self.tracked, self.documents), [])

    def test_deploy_without_ledger_move_is_reported(self):
        """The negative control: DEPLOY as it was before it listed the script the runbook runs."""
        script = f"{SKILL}/scripts/ledger_move.py"
        before = [entry for entry in self.listed if entry != script]
        self.assertEqual(len(before), len(self.listed) - 1)
        problems = deploy_problems(before, self.tracked, self.documents)
        self.assertIn(("not listed", script), problems)
        self.assertIn(("named, not listed", script, f"{SKILL}/references/procedures.md"), problems)

    def test_a_named_script_that_is_gone_is_reported_and_another_skills_script_is_not(self):
        documents = {"doc.md": "python3 <skill-dir>/scripts/gone.py; ~/.agents/skills/other/scripts/tool.py"}
        problems = deploy_problems([], [], documents)
        self.assertEqual(problems, [("named, not listed", f"{SKILL}/scripts/gone.py", "doc.md")])


if __name__ == "__main__":
    unittest.main()

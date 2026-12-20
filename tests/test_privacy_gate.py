"""GT07: personal and company information never enters the public repository."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT

SCRIPT = REPO_ROOT / "tools" / "check_privacy.py"
spec = importlib.util.spec_from_file_location("check_privacy", SCRIPT)
check_privacy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_privacy)

# Built from parts so this file itself stays clean for the scanner.
AT = "@"
LEAKS = {
    "email": "a" + AT + "corp.co.jp",
    "ipv4": ".".join(["10", "0", "0", "5"]),
    "home-path": "/" + "home" + "/x/notes",
    "host": "build-box" + ".local",
    "url": "https://" + "intranet.corp.test/page",
}
CLEAN = ["x" + AT + "sample.example", "https://sample.example/minutes/1",
         "https://docs.sample.example/a", "~/.local/state/deskstack", "version 3.12"]


def run(root: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root)], capture_output=True,
                          text=True, env={**os.environ, **(env or {})})


class PrivacyGateTest(unittest.TestCase):
    def test_each_kind_of_leak_is_detected(self):
        for kind, leak in LEAKS.items():
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "note.md").write_text(f"連絡先: {leak}\n", encoding="utf-8")
                result = run(Path(tmp))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"note.md:1: {kind}", result.stdout)
                self.assertNotIn(leak, result.stdout)  # the log does not repeat the leak

    def test_example_domains_and_local_state_path_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ok.md").write_text("\n".join(CLEAN) + "\n", encoding="utf-8")
            result = run(Path(tmp))
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_denylist_terms_are_detected_without_printing_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.md").write_text("Project Nightjar の資料\n", encoding="utf-8")
            result = run(Path(tmp), {"DESKSTACK_PRIVATE_DENYLIST": "nightjar\nother"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("denylist term #1", result.stdout)
        self.assertNotIn("ightjar", result.stdout)

    def test_commit_author_email_must_be_noreply(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = ["git", "-C", tmp, "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "init", "-q", tmp], check=True)
            for email in ("1+someone" + AT + "users.noreply.github.com", "me" + AT + "corp.co.jp"):
                env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": email,
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": email}
                subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "c"], check=True, env=env)
            findings = check_privacy.scan_commits(Path(tmp), "HEAD", [])
        self.assertEqual(len(findings), 2)  # author and committer of the second commit
        self.assertTrue(all("-email" in f for f in findings))


class RepositoryIsCleanTest(unittest.TestCase):
    def test_tracked_files_have_no_findings(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        with mock.patch.dict(os.environ, {"DESKSTACK_PRIVATE_DENYLIST": ""}):
            files = check_privacy.tracked_files(REPO_ROOT)
            self.assertEqual(check_privacy.scan_files(REPO_ROOT, files, []), [])


if __name__ == "__main__":
    unittest.main()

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


NOREPLY = "1+someone" + AT + "users.noreply.github.com"
OWN_ADDRESS = "me" + AT + "corp.co.jp"


def commit(repo: str, email: str, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": email}
    git = ["git", "-C", repo, "-c", "commit.gpgsign=false"]
    subprocess.run(git + list(args), check=True, env=env, capture_output=True)
    return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()


def pull_request_checkout(tmp: str, head_email: str) -> str:
    """A repository shaped like CI's pull request checkout; returns the head sha.

    HEAD is the merge commit GitHub creates (base + head), authored with the
    account's own address; the pull request head is its second parent.
    """
    subprocess.run(["git", "init", "-q", "-b", "main", tmp], check=True)
    Path(tmp, "a.md").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", tmp, "add", "a.md"], check=True)
    commit(tmp, NOREPLY, "commit", "-q", "-m", "base")
    subprocess.run(["git", "-C", tmp, "checkout", "-q", "-b", "feature"], check=True)
    head = commit(tmp, head_email, "commit", "-q", "--allow-empty", "-m", "head")
    subprocess.run(["git", "-C", tmp, "checkout", "-q", "main"], check=True)
    commit(tmp, NOREPLY, "commit", "-q", "--allow-empty", "-m", "base moved on")
    commit(tmp, OWN_ADDRESS, "merge", "-q", "--no-ff", "-m", "Merge head into base", "feature")
    return head


def run_ci(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--root", root, *args], capture_output=True,
                          text=True, env={**os.environ, "DESKSTACK_PRIVATE_DENYLIST": ""})


class CiCommitRangeTest(unittest.TestCase):
    """The CI step on a pull request checks the head commits, not GitHub's merge commit."""

    def test_merge_commit_with_own_address_does_not_fail_a_pull_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            head = pull_request_checkout(tmp, NOREPLY)
            result = run_ci(tmp, "--ci-event", "pull_request", "--pr-head", head)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_head_commit_with_own_address_still_fails_a_pull_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            head = pull_request_checkout(tmp, OWN_ADDRESS)
            result = run_ci(tmp, "--ci-event", "pull_request", "--pr-head", head)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"commit {head[:12]}: author-email", result.stdout)
        self.assertNotIn(OWN_ADDRESS, result.stdout)

    def test_a_push_still_checks_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, NOREPLY)
            result = run_ci(tmp, "--ci-event", "push", "--pr-head", "")
        self.assertEqual(result.returncode, 1)  # a merge commit pushed to a branch is checked
        self.assertIn("author-email", result.stdout)

    def test_pull_request_without_head_sha_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, NOREPLY)
            result = run_ci(tmp, "--ci-event", "pull_request", "--pr-head", "")
        self.assertEqual(result.returncode, 2)


class RepositoryIsCleanTest(unittest.TestCase):
    def test_tracked_files_have_no_findings(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        with mock.patch.dict(os.environ, {"DESKSTACK_PRIVATE_DENYLIST": ""}):
            files = check_privacy.tracked_files(REPO_ROOT)
            self.assertEqual(check_privacy.scan_files(REPO_ROOT, files, []), [])


if __name__ == "__main__":
    unittest.main()

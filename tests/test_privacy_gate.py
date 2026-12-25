"""GT07: personal and company information never enters the public repository."""

from __future__ import annotations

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


LOOPBACK_IPV4 = ".".join(["127", "0", "0", "1"])
ANY_IPV4 = ".".join(["0", "0", "0", "0"])
USERS = "/" + "Users" + "/"
PLACEHOLDER_HOME = USERS + "you"
# URLs on the hosts this repository itself uses. Each one must pass.
ALLOWED = ["https://" + "github.com/sample-co/x", "http://" + LOOPBACK_IPV4 + ":47100/",
           "http://" + "localhost:8000/"]
# The hosts, the address and the home path in the vendored pstack documents.
# Each one must pass in any file.
VENDORED = ["https://" + "api2.cursor.sh/automations/webhook/<id>",
            "https://" + "tailscale.com/install.sh", "https://" + "pele.run/api",
            f"`{ANY_IPV4}:<port>`", "http://" + ANY_IPV4 + ":8000/",
            PLACEHOLDER_HOME, f"`{PLACEHOLDER_HOME}/proj`", f'"{PLACEHOLDER_HOME}"',
            # What may follow a host: a port, a path, a query, a fragment or a closing delimiter.
            "https://" + "pele.run", "https://" + "pele.run:443/x", "https://" + "pele.run?a=1",
            "https://" + "pele.run#a", "(" + "https://" + "pele.run).", "<" + "https://" + "pele.run>",
            '"' + "https://" + 'pele.run", then', "https://" + "pele.run, then",
            # Dots in a name below the placeholder home do not leave it.
            PLACEHOLDER_HOME + "/a..b/...", PLACEHOLDER_HOME + "/..cache"]
# Near misses that the check must still find, with the kinds of finding each one gives.
REJECTED = {
    "https://" + "api.github.com/x": ["url"],
    "https://" + "gist.github.com/x": ["url"],
    "https://" + "github.company.net/x": ["url"],
    "http://" + ".".join(["127", "0", "0", "2"]) + ":80/": ["ipv4", "url"],
    ".".join(["10", "0", "0", "1"]): ["ipv4"],
}
# Near misses of VENDORED: other hosts, addresses and home paths.
VENDORED_NEAR_MISSES = {
    "https://" + "api.cursor.sh/x": ["url"],
    "https://" + "cursor.sh/x": ["url"],
    "https://" + "login.tailscale.com/x": ["url"],
    "https://" + "tailscale.com.corp.test/x": ["url"],
    "https://" + "docs.pele.run/x": ["url"],
    # The host goes on after the allowed name: an encoded dot, an underscore,
    # an ideographic full stop, or text glued to a port or a comma.
    "https://" + "tailscale.com%2ecorp.test/": ["url"],
    "https://" + "tailscale.com_corp.test/": ["url"],
    "https://" + "tailscale.com\u3002corp.test/": ["url"],
    "https://" + "tailscale.com:443corp.test/": ["url"],
    "https://" + "tailscale.com,corp.test/": ["url"],
    ".".join(["0", "0", "0", "1"]): ["ipv4"],
    ".".join(["100", "64", "0", "7"]): ["ipv4"],
    ".".join(["10", "0", "0", "0"]): ["ipv4"],
    "http://" + ".".join(["10", "0", "0", "0"]) + "/": ["ipv4", "url"],
    "http://" + ".".join(["0", "0", "0", "1"]) + "/": ["ipv4", "url"],
    USERS + "someone/proj": ["home-path"],
    USERS + "youssef/proj": ["home-path"],
    USERS + "you.name/proj": ["home-path"],
    USERS + "you-2": ["home-path"],
    USERS + "You/proj": ["home-path"],
    USERS + "you\u00e9/proj": ["home-path"],
    USERS + "you+x/proj": ["home-path"],
    "/" + "home" + "/you/proj": ["home-path"],
    PLACEHOLDER_HOME + USERS + "someone": ["home-path"],
    # A parent segment can lead to another person's home.
    PLACEHOLDER_HOME + "/../someone": ["home-path"],
    PLACEHOLDER_HOME + "/proj/../../someone": ["home-path"],
    PLACEHOLDER_HOME + "/%2e%2e/someone": ["home-path"],
    f"`{PLACEHOLDER_HOME}/..`": ["home-path"],
}


class AllowListTest(unittest.TestCase):
    def test_allowed_hosts_pass(self):
        for text in ALLOWED:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "ok.md").write_text(f"see {text}\n", encoding="utf-8")
                result = run(Path(tmp))
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_near_misses_are_still_detected(self):
        for text, kinds in REJECTED.items():
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "note.md").write_text(f"see {text}\n", encoding="utf-8")
                result = run(Path(tmp))
                self.assertEqual(result.returncode, 1, result.stdout)
                found = sorted(line.split()[1] for line in result.stdout.splitlines())
                self.assertEqual(found, kinds, result.stdout)

    def test_an_allowed_name_before_an_at_sign_is_not_the_host(self):
        for text in ["https://" + "github.com" + AT + "buildbox/",
                     "http://" + "localhost:8000" + AT + "buildbox/",
                     "https://" + "github.com:x" + AT + "buildbox/",
                     "https://" + "github.com%40buildbox/"]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "note.md").write_text(f"see {text}\n", encoding="utf-8")
                result = run(Path(tmp))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual([line.split()[1] for line in result.stdout.splitlines()], ["url"])

    def test_a_deny_list_term_in_an_allowed_url_path_is_still_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "note.md").write_text("see " + "https://" + "github.com/nightjar-co/x\n", encoding="utf-8")
            result = run(Path(tmp), {"DESKSTACK_PRIVATE_DENYLIST": "nightjar"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout.splitlines(), ["note.md:1: denylist term #1"])

    def test_the_vendored_values_pass_in_any_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "ok.md").write_text("\n".join(VENDORED) + "\n", encoding="utf-8")
            result = run(Path(tmp))
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_other_hosts_addresses_and_home_paths_are_still_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "note.md").write_text("\n".join(VENDORED_NEAR_MISSES) + "\n", encoding="utf-8")
            result = run(Path(tmp))
        self.assertEqual(result.returncode, 1, result.stdout)
        found = [line.rsplit(" ", 1)[0] for line in result.stdout.splitlines()]
        expected = [f"note.md:{number}: {kind}"
                    for number, kinds in enumerate(VENDORED_NEAR_MISSES.values(), 1) for kind in kinds]
        self.assertEqual(found, expected)

    def test_a_deny_list_term_beside_an_allowed_value_is_still_found(self):
        lines = ["https://" + "tailscale.com/nightjar", f"{ANY_IPV4} nightjar",
                 f"{PLACEHOLDER_HOME}/nightjar"]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "note.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            result = run(Path(tmp), {"DESKSTACK_PRIVATE_DENYLIST": "nightjar"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout.splitlines(),
                         [f"note.md:{number}: denylist term #1" for number in (1, 2, 3)])

    def test_the_allow_list_holds_only_the_hosts_the_contract_names(self):
        # Adding a host is a contract change. One pull request edits the constants,
        # this test and the Privacy section of contracts/conventions.md.
        self.assertEqual(check_privacy.PUBLIC_HOSTS,
                         ("github.com", "api2.cursor.sh", "tailscale.com", "pele.run"))
        self.assertEqual(check_privacy.LOOPBACK_HOSTS, (LOOPBACK_IPV4, "localhost"))
        self.assertEqual(check_privacy.UNSPECIFIED_IPV4, ANY_IPV4)
        self.assertEqual(check_privacy.PLACEHOLDER_HOME, PLACEHOLDER_HOME)


NOREPLY = "1+someone" + AT + "users.noreply.github.com"
OWN_ADDRESS = "me" + AT + "corp.co.jp"


def commit(repo: str, email: str, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": email}
    git = ["git", "-C", repo, "-c", "commit.gpgsign=false"]
    subprocess.run(git + list(args), check=True, env=env, capture_output=True)
    return subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()


def pull_request_checkout(tmp: str, head_message: str = "head", head_file: str = "ok\n") -> str:
    """A repository shaped like CI's pull request checkout; returns the head sha.

    HEAD is the merge commit GitHub creates (base + head), authored and
    committed with the account's own address, as is the head commit. The head
    commit carries `head_message` and writes `head_file` to b.md.
    """
    subprocess.run(["git", "init", "-q", "-b", "main", tmp], check=True)
    Path(tmp, "a.md").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "-C", tmp, "add", "a.md"], check=True)
    commit(tmp, NOREPLY, "commit", "-q", "-m", "base")
    subprocess.run(["git", "-C", tmp, "checkout", "-q", "-b", "feature"], check=True)
    Path(tmp, "b.md").write_text(head_file, encoding="utf-8")
    subprocess.run(["git", "-C", tmp, "add", "b.md"], check=True)
    head = commit(tmp, OWN_ADDRESS, "commit", "-q", "-m", head_message)
    subprocess.run(["git", "-C", tmp, "checkout", "-q", "main"], check=True)
    commit(tmp, NOREPLY, "commit", "-q", "--allow-empty", "-m", "base moved on")
    commit(tmp, OWN_ADDRESS, "merge", "-q", "--no-ff", "-m", f"Merge {head} into {'0' * 40}", "feature")
    return head


def run_commits(root: str) -> subprocess.CompletedProcess:
    """The CI command (`--commits HEAD`, used on push and pull_request alike) against `root`."""
    return subprocess.run([sys.executable, str(SCRIPT), "--root", root, "--commits", "HEAD"],
                          capture_output=True, text=True,
                          env={**os.environ, "DESKSTACK_PRIVATE_DENYLIST": ""})


class CommitCheckTest(unittest.TestCase):
    """Commit messages are checked; commit author and committer e-mails are not."""

    def test_author_and_committer_emails_are_not_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp)
            result = run_commits(tmp)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")

    def test_each_kind_of_leak_in_a_commit_message_is_detected(self):
        for kind, leak in LEAKS.items():
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                head = pull_request_checkout(tmp, head_message=f"subject\n\nsee {leak}")
                result = run_commits(tmp)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"commit {head[:12]} message:3: {kind}", result.stdout)
                self.assertNotIn(leak, result.stdout)

    def test_a_deny_list_term_in_a_commit_message_is_detected_without_printing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            head = pull_request_checkout(tmp, head_message="subject\n\nfor Project Nightjar")
            result = subprocess.run([sys.executable, str(SCRIPT), "--root", tmp, "--commits", "HEAD"],
                                    capture_output=True, text=True,
                                    env={**os.environ, "DESKSTACK_PRIVATE_DENYLIST": "other\nnightjar"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout.splitlines(), [f"commit {head[:12]} message:3: denylist term #2"])

    def test_each_kind_of_leak_in_a_committed_file_is_detected(self):
        for kind, leak in LEAKS.items():
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                pull_request_checkout(tmp, head_file=f"連絡先: {leak}\n")
                result = run_commits(tmp)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"b.md:1: {kind}", result.stdout)
                self.assertNotIn(leak, result.stdout)

    def test_tracked_files_are_scanned_and_untracked_ones_are_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, head_file=f"{LEAKS['email']}\n")
            Path(tmp, "untracked.md").write_text(f"{LEAKS['ipv4']}\n", encoding="utf-8")
            root = Path(tmp)
            findings = check_privacy.scan_files(root, check_privacy.tracked_files(root), [])
        self.assertEqual(len(findings), 1, findings)
        self.assertTrue(findings[0].startswith("b.md:1: email "), findings)


NOREPLY_DOMAIN = "users.noreply.github.com"
# GitHub's two no-reply forms. A commit message may hold them, e.g. in the
# Co-authored-by trailer GitHub writes on a squash merge.
NOREPLY_FORMS = ["1+someone" + AT + NOREPLY_DOMAIN, "41+Some-One" + AT + NOREPLY_DOMAIN,
                 "someone" + AT + NOREPLY_DOMAIN]
# Addresses a commit message still must not hold: other github.com hosts, a
# subdomain or a suffix of the no-reply domain, a local part GitHub does not
# write, and any other domain.
NOT_NOREPLY = ["1+someone" + AT + "api.github.com", "1+someone" + AT + "github.com",
               "1+someone" + AT + "noreply.github.com", "1+someone" + AT + "evil." + NOREPLY_DOMAIN,
               "1+someone" + AT + NOREPLY_DOMAIN + ".corp.test", "first.last" + AT + NOREPLY_DOMAIN,
               "me" + AT + "corp.co.jp"]


def trailer(address: str) -> str:
    return f"subject\n\nCo-authored-by: Some One <{address}>"


class NoreplyAddressTest(unittest.TestCase):
    """Only a commit message may hold a GitHub no-reply address."""

    def test_a_noreply_address_in_a_commit_message_is_not_a_finding(self):
        for address in NOREPLY_FORMS:
            with self.subTest(address=address), tempfile.TemporaryDirectory() as tmp:
                pull_request_checkout(tmp, head_message=trailer(address))
                result = run_commits(tmp)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")

    def test_any_other_address_in_a_commit_message_is_a_finding(self):
        for address in NOT_NOREPLY:
            with self.subTest(address=address), tempfile.TemporaryDirectory() as tmp:
                head = pull_request_checkout(tmp, head_message=trailer(address))
                result = run_commits(tmp)
                self.assertEqual(result.returncode, 1, result.stdout)
                found = [line.rsplit(" ", 1)[0] for line in result.stdout.splitlines()]
                self.assertEqual(found, [f"commit {head[:12]} message:3: email"])
                self.assertNotIn(address, result.stdout)

    def test_a_noreply_address_in_a_file_is_a_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, head_message=trailer(NOREPLY_FORMS[0]),
                                  head_file=f"{NOREPLY_FORMS[0]}\n")
            result = run_commits(tmp)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([line.rsplit(" ", 1)[0] for line in result.stdout.splitlines()],
                         ["b.md:1: email"])

    def test_a_noreply_address_in_a_file_under_root_is_a_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "note.md").write_text(f"連絡先: {NOREPLY_FORMS[2]}\n", encoding="utf-8")
            result = run(Path(tmp))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("note.md:1: email", result.stdout)


# Dependabot ends its commit messages with "Signed-off-by: dependabot[bot] <this address>".
DEPENDABOT = "support" + AT + "github.com"
NOT_DEPENDABOT = ["support" + AT + "api.github.com", "support" + AT + "github.com.corp.test", "x.support" + AT + "github.com",
                  "support+x" + AT + "github.com", "Support" + AT + "github.com", "support" + AT + "corp.test"]


def sign_off(address: str) -> str:
    return f"ci: bump the actions group\n\nSigned-off-by: dependabot[bot] <{address}>"


class DependabotAddressTest(unittest.TestCase):
    """Only a commit message may hold the sign-off address of Dependabot."""

    def test_the_sign_off_of_dependabot_is_not_a_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, head_message=sign_off(DEPENDABOT))
            result = run_commits(tmp)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_any_other_address_in_the_sign_off_is_a_finding(self):
        for address in NOT_DEPENDABOT:
            with self.subTest(address=address), tempfile.TemporaryDirectory() as tmp:
                head = pull_request_checkout(tmp, head_message=sign_off(address))
                result = run_commits(tmp)
                self.assertEqual(result.returncode, 1, result.stdout)
                found = [line.rsplit(" ", 1)[0] for line in result.stdout.splitlines()]
                self.assertEqual(found, [f"commit {head[:12]} message:3: email"])

    def test_the_address_in_a_file_is_a_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            pull_request_checkout(tmp, head_message=sign_off(DEPENDABOT), head_file=f"{DEPENDABOT}\n")
            result = run_commits(tmp)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual([line.rsplit(" ", 1)[0] for line in result.stdout.splitlines()], ["b.md:1: email"])


class RepositoryIsCleanTest(unittest.TestCase):
    def test_tracked_files_have_no_findings(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        with mock.patch.dict(os.environ, {"DESKSTACK_PRIVATE_DENYLIST": ""}):
            files = check_privacy.tracked_files(REPO_ROOT)
            self.assertEqual(check_privacy.scan_files(REPO_ROOT, files, []), [])


if __name__ == "__main__":
    unittest.main()

"""Guards that no other test of this repository noticed when a mutation runner removed them.

The setup repository's bin/test-worker-profiles tests the Codex trust, Codex worktree and agy launch guards through its
bin/worker-profile. The two lifecycle guards had no test that fails on them alone: another check refused the same call.
test_mutate_quota_agy.py and test_mutate_pane_lifecycle.py name the tests of this file.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import agy
import cos_site
import placement
import tasks
import test_pane_lifecycle

MODEL, EFFORT = "gemini-4-hydrogen-medium", "medium"


def table(path, level="trusted"):
    return f'[projects.{json.dumps(str(path))}]\ntrust_level = "{level}"\n'


class CodexGuardCase(unittest.TestCase):
    """A home whose site names <home>/Projects as the repository root, with one repository in it."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.home = self.base / "home"
        site = self.base / "site"
        site.mkdir()
        (site / cos_site.SITE_FILE).write_text(json.dumps({"schema": 1, "repo_root": "~/Projects"}))
        environment = mock.patch.dict(os.environ, {cos_site.SITE_DIR_ENV: str(site)})
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.repository(self.home / "Projects" / "repo")
        self.main = self.home / ".codex" / "config.toml"
        self.profile = self.home / ".agents" / "codex-homes" / "dev" / "config.toml"
        for config in (self.main, self.profile):
            config.parent.mkdir(parents=True)
            config.write_text(table(self.repo))

    def git(self, *args):
        subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        *args], check=True, capture_output=True)

    def repository(self, path):
        path.mkdir(parents=True)
        self.git("init", "-q", str(path))
        self.git("-C", str(path), "commit", "-q", "--allow-empty", "-m", "first")
        return path


class CodexTrustTest(CodexGuardCase):
    def evidence(self, cwd=None):
        return placement.codex_trust_evidence(cwd or self.repo, self.home, self.profile)

    def refused(self, label, cwd=None):
        with self.assertRaisesRegex(ValueError, "codex_trust_converge_required: " + label):
            self.evidence(cwd)

    def test_a_profile_may_trust_only_what_the_main_config_trusts(self):
        other = self.home / "Projects" / "other"
        self.main.write_text(table(self.repo) + table(other))
        self.assertEqual(self.evidence()["main_root"], str(self.repo))
        self.main.write_text(table(self.repo))
        self.profile.write_text(table(self.repo) + table(other))
        self.refused("profile subset")

    def test_the_main_config_must_trust_the_repository(self):
        self.evidence()
        self.main.write_text(table(self.repo, "untrusted"))
        self.profile.write_text("")
        self.refused("main ")

    def test_the_profile_must_trust_the_repository(self):
        self.evidence()
        self.profile.write_text("")
        self.refused("profile ")

    def test_an_entry_for_the_directory_itself_wins_over_the_repository(self):
        nested = self.repo / "nested"
        nested.mkdir()
        self.evidence(nested)
        self.main.write_text(table(self.repo) + table(nested, "untrusted"))
        self.refused("main ", nested)
        self.main.write_text(table(self.repo))
        self.profile.write_text(table(self.repo) + table(nested, "untrusted"))
        self.refused("profile ", nested)


class CodexRepositoryTest(CodexGuardCase):
    def test_a_repository_outside_the_repository_root_is_refused(self):
        self.assertEqual(placement.codex_repository(self.repo, self.home)["main_root"], str(self.repo))
        outside = self.repository(self.base / "outside")
        with self.assertRaisesRegex(ValueError, "not under the repository root"):
            placement.codex_repository(outside, self.home)

    def test_a_worktree_whose_backlink_names_another_checkout_is_refused(self):
        worktree = self.base / "worktree"
        self.git("-C", str(self.repo), "worktree", "add", "-q", "-b", "side", str(worktree))
        facts = placement.codex_repository(worktree, self.home)
        self.assertEqual((facts["root"], facts["main_root"]), (str(worktree), str(self.repo)))
        (Path(facts["gitdir"]) / "gitdir").write_text(str(self.repo / ".git") + "\n")
        with self.assertRaisesRegex(ValueError, "backlinks do not match"):
            placement.codex_repository(worktree, self.home)


class AgyLaunchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.task = {"id": "0123456789abcdef", "cwd": str(self.root), "origin": {"receipt_sha256": "b" * 64}}
        directory = self.root / self.task["id"]
        directory.mkdir()
        self.executable = directory / "native-agy"
        self.executable.write_bytes(b"inert fixture")
        self.executable.chmod(0o700)
        self.catalog = directory / "catalog.json"
        self.catalog.write_text(json.dumps({
            "schema": "agy-catalog-v1", "executable": str(self.executable),
            "executable_stat": agy.executable_stat(self.executable),
            "models": [{"id": MODEL, "label": "Gemini 4 Hydrogen (Medium)"}]}))

    def test_an_executable_that_changed_since_the_catalog_is_refused(self):
        self.assertEqual(agy.catalog(self.catalog, MODEL, EFFORT)["native_executable"], str(self.executable))
        self.executable.write_bytes(b"another executable")
        with self.assertRaisesRegex(ValueError, "stat changed"):
            agy.catalog(self.catalog, MODEL, EFFORT)

    def test_a_frozen_plan_must_disable_the_updater(self):
        plan = {"harness": "agy", "route": "herdr1", "cwd": str(self.root), "profile": "dev", "model": MODEL,
                "effort": EFFORT, "reason": "fixture", "task_id": self.task["id"], "owner_epoch": "a" * 64,
                "origin_receipt_sha256": "b" * 64, "profile_isolated": False, "launch_ready": False,
                "native_route_supported": True, "profile_file": None, "instruction_bytes": None,
                "instruction_sha256": None, "argv": ["agy", "--model", MODEL, "--effort", EFFORT],
                "env_set": {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}, "env_unset": ["CLAUDE_CODE_EFFORT_LEVEL"],
                **agy.catalog(self.catalog, MODEL, EFFORT)}
        attempt = {"route": "herdr1", "profile": "dev", "model": MODEL, "effort": EFFORT}

        def verify(**changes):
            return agy.verify_frozen_plan(self.root, self.task,
                                          {**attempt, "default_launch_plan": {**plan, **changes}}, "a" * 64)
        self.assertEqual(verify()["native_executable"], str(self.executable))
        with self.assertRaisesRegex(ValueError, "differs from task"):
            verify(env_set={})


class LifecycleGuardTest(unittest.TestCase):
    def test_a_resumed_worker_keeps_its_recorded_launch_options(self):
        fixture = test_pane_lifecycle.LifecycleTest("test_new_attempt_discards_previous_settle")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()

        def run(*args):
            return tasks.run(tasks.parser().parse_args(args), fixture.root)
        task = run("new", "--linear-waiver", "Owner fixture waiver", "--owner", fixture.owner,
                   "--cwd", str(fixture.trusted_repo()), "--topic", "fixture", "--scope", "test", "--acceptance",
                   "works", *test_pane_lifecycle.legacy_new_args(fixture.root, fixture.owner))["task"]["id"]
        attempt = ["attempt", task, "--owner", fixture.owner, "--kind", "codex", "--model", "model", "--effort", "low",
                   "--profile", "common", "--route", "herdr1", "--reason", "test"]
        run(*attempt)
        record = tasks.read_task(fixture.root, task)
        record["state"] = "retry"
        record["attempts"][0].update(launch_options=["-a", "never"], original_launch_request={"prompt": "original"},
                                     observed_session="11111111-1111-1111-1111-111111111111",
                                     observed_model="model", observed_effort="low")
        tasks.save_task(fixture.root, record)
        with self.assertRaisesRegex(ValueError, "reuse cannot change launch options"):
            run(*attempt, "--reuse-agent", "--launch-options", "[]")

    def test_the_identity_of_a_worker_is_read_from_the_recorded_server_only(self):
        pane = {"pane_id": "w1:p2", "terminal_id": "term2", "agent": "codex", "workspace_id": "w1", "tab_id": "w1:t1"}
        process = {"shell_pid": 10, "foreground_process_group_id": 11,
                   "foreground_processes": [{"pid": 11, "argv": ["codex"], "cwd": "/fixture"}]}
        answers = {("status", "server"): "status: running\nsocket: /fixture/socket\n",
                   ("pane", "get"): {"result": {"pane": pane}},
                   ("agent", "get"): {"result": {"agent": {**pane, "name": "worker"}}},
                   ("pane", "process-info"): {"result": {"process_info": process}}}
        target = {"route": "herdr1", "machine_id": None, "socket_or_core": "/fixture/socket"}
        with mock.patch.object(placement, "target_native", lambda target, *args, **options: answers[args[:2]]):
            self.assertEqual(placement.native_identity(target, "w1:p2")["terminal_id"], "term2")
            with self.assertRaisesRegex(ValueError, "authority target socket changed"):
                placement.native_identity({**target, "socket_or_core": "/other/socket"}, "w1:p2")


if __name__ == "__main__":
    unittest.main()

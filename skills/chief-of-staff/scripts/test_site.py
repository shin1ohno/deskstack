"""Tests for cos_site.py: site.json and the work-host overlay, and the service guard that reads the overlay.

The three negative controls of plan-v2 step S1 are OverlayGuardTest's test_* methods named *_refused: with a
missing overlay, a broken overlay, and a work client config on a host the overlay does not list, the personal
ledger service is refused before any credential is read. Each fails when its guard is removed: the
missing-file and invalid-JSON branches of site.read_overlay, and the boundary check of
ledger_client.remote_config.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cos_site as site  # noqa: E402

import ledger_client as client  # noqa: E402
import ledger_model as model  # noqa: E402

# The fixture site of the test modules that need a personal host, the legacy controller session and a repository
# root (use_fixture_site): the work hosts the scripts named themselves before the overlay, the session the
# fixtures' unqualified controller ids belong to, and the repository root the fixture homes create.
FIXTURE_WORK_HOSTS = ("ab12cd34ef", "smp-dev-instance-1", "work-cloud")
FIXTURE_SITE = {"schema": 1, "legacy_session": "lab-dev", "repo_root": "~/Projects",
                "setup_checkout": "~/Projects/setup"}
_fixture_dir = None


def use_fixture_site():
    """Point DESKSTACK_SITE_DIR (this process and the commands it starts) at the fixture site: an overlay that
    lists FIXTURE_WORK_HOSTS, so this host counts as personal, and site.json FIXTURE_SITE. A test module calls
    it once at import; a test that needs another site patches the variable itself."""
    global _fixture_dir
    if _fixture_dir is None:
        import atexit
        _fixture_dir = Path(tempfile.mkdtemp(prefix="cos-fixture-site-"))
        atexit.register(shutil.rmtree, _fixture_dir, True)
        (_fixture_dir / site.OVERLAY_FILE).write_text(
            json.dumps({"schema": 1, "work_hosts": list(FIXTURE_WORK_HOSTS)}), encoding="utf-8")
        (_fixture_dir / site.SITE_FILE).write_text(json.dumps(FIXTURE_SITE), encoding="utf-8")
    os.environ[site.SITE_DIR_ENV] = str(_fixture_dir)
    return _fixture_dir

REGION = "eu-west-1"
PERSONAL_CONFIG = {
    "schema": 1, "boundary": "personal", "backend": "dual", "region": REGION,
    "urls": {"control": "https://%s.lambda-url.%s.on.aws/" % ("a" * 32, REGION),
             "read": "https://%s.lambda-url.%s.on.aws/" % ("b" * 32, REGION)},
    "roles": {"controller": "arn:aws:iam::123456789012:role/cos-ledger-controller"},
    "source_profile": "fleet", "session_name": "host-a",
}


class SiteDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="cos-site-"))
        self.addCleanup(shutil.rmtree, self.dir)
        patcher = mock.patch.dict(os.environ, {site.SITE_DIR_ENV: str(self.dir)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def overlay(self, text):
        (self.dir / site.OVERLAY_FILE).write_text(text, encoding="utf-8")

    def site_json(self, value):
        (self.dir / site.SITE_FILE).write_text(value if isinstance(value, str) else json.dumps(value),
                                               encoding="utf-8")


class OverlayTest(SiteDirCase):
    def test_a_well_formed_overlay_decides_by_short_host_name(self):
        self.overlay(json.dumps({"schema": 1, "work_hosts": ["work-a", "Work-B"]}))
        self.assertEqual(site.boundary_of_this_host("host-a"), "personal")
        self.assertEqual(site.boundary_of_this_host("work-a"), "work")
        self.assertEqual(site.boundary_of_this_host("WORK-B"), "work")
        self.assertTrue(site.listed_work_host("work-b"))
        self.assertFalse(site.listed_work_host("host-a"))
        self.assertIsNone(site.overlay_problem())

    def test_missing_unreadable_or_broken_overlay_means_work(self):
        cases = {"missing": None, "not json": "{", "not an object": "[]", "no schema": '{"work_hosts": []}',
                 "wrong schema": '{"schema": 2, "work_hosts": []}', "hosts not a list": '{"schema": 1, "work_hosts": "x"}',
                 "empty host name": '{"schema": 1, "work_hosts": [""]}',
                 "extra key": '{"schema": 1, "work_hosts": [], "personal": true}'}
        for name, text in cases.items():
            with self.subTest(name):
                path = self.dir / site.OVERLAY_FILE
                if path.exists():
                    path.unlink()
                if text is not None:
                    self.overlay(text)
                self.assertEqual(site.boundary_of_this_host("host-a"), "work")
                self.assertFalse(site.listed_work_host("host-a"))
                self.assertIsNotNone(site.overlay_problem())
        (self.dir / site.OVERLAY_FILE).unlink()
        (self.dir / site.OVERLAY_FILE).mkdir()   # unreadable as a file
        self.assertEqual(site.boundary_of_this_host("host-a"), "work")

    def test_the_site_dir_variable_pointing_at_an_empty_dir_keeps_the_work_default(self):
        empty = self.dir / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {site.SITE_DIR_ENV: str(empty)}):
            self.assertEqual(site.overlay_path(), empty / site.OVERLAY_FILE)
            self.assertEqual(site.boundary_of_this_host("host-a"), "work")
            with self.assertRaises(model.Unavailable):
                client.remote_config(PERSONAL_CONFIG, "host-a")

    def test_without_the_variable_the_overlay_is_under_the_home(self):
        with mock.patch.dict(os.environ, {site.SITE_DIR_ENV: ""}):
            self.assertEqual(site.overlay_path(), Path("~/.config/deskstack/work-hosts.json").expanduser())


class OverlayGuardTest(SiteDirCase):
    """The service guard of ledger_client: both the client config and the overlay must say personal."""

    def test_personal_config_and_personal_overlay_reach_the_service(self):
        self.overlay(json.dumps({"schema": 1, "work_hosts": ["work-a"]}))
        self.assertEqual(client.remote_config(PERSONAL_CONFIG, "host-a"), PERSONAL_CONFIG)

    def test_missing_overlay_is_refused(self):
        with self.assertRaisesRegex(model.Unavailable, "work host never reaches"):
            client.remote_config(PERSONAL_CONFIG, "host-a")

    def test_broken_overlay_is_refused(self):
        self.overlay('{"schema": 1, "work_hosts": ["work-a"]')   # truncated JSON
        with self.assertRaisesRegex(model.Unavailable, "work host never reaches"):
            client.remote_config(PERSONAL_CONFIG, "host-a")

    def test_work_config_on_a_host_the_overlay_does_not_list_is_refused(self):
        self.overlay(json.dumps({"schema": 1, "work_hosts": ["work-a"]}))
        work = {**PERSONAL_CONFIG, "boundary": "work"}
        with self.assertRaisesRegex(model.Unavailable, "boundary personal"):
            client.remote_config(work, "host-a")

    def test_a_listed_host_reads_only_a_work_config(self):
        self.overlay(json.dumps({"schema": 1, "work_hosts": ["work-a"]}))
        path = self.dir / "config.json"
        path.write_text(json.dumps({"schema": 1, "boundary": "personal", "backend": "files"}), encoding="utf-8")
        with self.assertRaisesRegex(client.ConfigError, "work host"):
            client.read_config(path, host="work-a")
        work = {"schema": 1, "boundary": "work", "backend": "files"}
        path.write_text(json.dumps(work), encoding="utf-8")
        self.assertEqual(client.read_config(path, host="work-a"), work)
        with self.assertRaisesRegex(model.Unavailable, "work host never reaches"):
            client.remote_config(PERSONAL_CONFIG, "work-a")

    def test_a_missing_overlay_does_not_stop_reading_a_personal_config(self):
        """tasks.py keeps running on the files: only the service is refused."""
        path = self.dir / "config.json"
        path.write_text(json.dumps(PERSONAL_CONFIG), encoding="utf-8")
        self.assertEqual(client.read_config(path, host="host-a"), PERSONAL_CONFIG)


class SiteJsonTest(SiteDirCase):
    def test_absent_file_has_no_values(self):
        self.assertEqual(site.read_site(), {})
        self.assertIsNone(site.value("legacy_session"))
        self.assertEqual(site.team_keys(), ())

    def test_values_are_read(self):
        self.site_json({"schema": 1, "legacy_session": "host-a", "repo_root": "/srv/repos",
                        "setup_checkout": "/srv/repos/setup", "linear": {"team_keys": ["ABC"]}})
        self.assertEqual(site.value("legacy_session"), "host-a")
        self.assertEqual(site.value("repo_root"), "/srv/repos")
        self.assertEqual(site.team_keys(), ("ABC",))
        with self.assertRaises(KeyError):
            site.value("unknown")

    def test_path_values_resolve_under_the_owner_home_or_stay_absolute(self):
        self.site_json({"schema": 1, "repo_root": "~/repos", "setup_checkout": "/srv/setup"})
        self.assertEqual(site.home_path("repo_root", "/srv/owner"), Path("/srv/owner/repos"))
        self.assertEqual(site.home_path("setup_checkout", "/srv/owner"), Path("/srv/setup"))
        self.site_json({"schema": 1})
        self.assertIsNone(site.home_path("repo_root", "/srv/owner"))
        with self.assertRaises(KeyError):
            site.home_path("legacy_session", "/srv/owner")

    def test_broken_or_malformed_file_raises(self):
        cases = {"not json": "{", "not an object": "[]", "no schema": {"legacy_session": "a"},
                 "unknown key": {"schema": 1, "region": "x"}, "empty string": {"schema": 1, "repo_root": ""},
                 "not a string": {"schema": 1, "legacy_session": 3},
                 "relative path": {"schema": 1, "repo_root": "repos"},
                 "home of another user": {"schema": 1, "setup_checkout": "~other/setup"},
                 "team keys not a list": {"schema": 1, "linear": {"team_keys": "ABC"}},
                 "linear extra key": {"schema": 1, "linear": {"team_keys": [], "users": []}}}
        for name, value in cases.items():
            with self.subTest(name):
                self.site_json(value)
                with self.assertRaises(site.SiteError):
                    site.read_site()
        (self.dir / site.SITE_FILE).unlink()
        (self.dir / site.SITE_FILE).mkdir()
        with self.assertRaises(site.SiteError):
            site.read_site()


if __name__ == "__main__":
    unittest.main()

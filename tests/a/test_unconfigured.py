"""Without a `connector` in config.json no command reads the fixtures, and the owner is told what to write."""

import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from tests.a import HomeTestCase
from deskstack import connectors, envprobe, notices
from deskstack.commands import digest as digest_cmd
from deskstack.commands import env as env_cmd
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import loops as loops_cmd
from deskstack.commands import setup as setup_cmd
from deskstack.connectors.fake import FakeConnector

UNCONFIGURED = {"no config.json": None, "no connector key": {"approved_models": ["claude-opus-5.5"]},
                "sources without a connector": {"sources": ["calendar", "mail"]}, "null": {"connector": None},
                "empty": {"connector": ""}}


class UnconfiguredTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES", "DESKSTACK_FIXTURES"):
            os.environ.pop(name, None)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "owner"  # `loops begin` binds the run to it
        self.opened = []
        opened, original = self.opened, FakeConnector.__init__

        def recorded(connector, store, config=None):
            opened.append(store)
            original(connector, store, config)

        spy = mock.patch.object(FakeConnector, "__init__", recorded)
        spy.start()
        self.addCleanup(spy.stop)

    def configure(self, config):
        target = Path(self.home) / "config.json"
        target.unlink(missing_ok=True)
        if config is not None:
            target.write_text(json.dumps(config), encoding="utf-8")

    def cli(self, module, *argv):
        """(exit code, JSON on stdout, stderr)"""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = module.main(list(argv))
        return code, json.loads(out.getvalue()), err.getvalue()

    def assert_says_what_to_write(self, text):
        self.assertIn("config.json", text)
        self.assertIn('"connector": "harness"', text)

    def test_probe_finds_no_source_and_setup_offers_no_loop(self):
        for label, config in UNCONFIGURED.items():
            with self.subTest(config=label):
                self.configure(config)
                code, env, err = self.cli(env_cmd, "probe")
                self.assertEqual((code, [s for s, found in env["sources"].items() if found]), (0, []))
                self.assert_says_what_to_write(err)
                code, asked, _ = self.cli(setup_cmd, "ask")
                self.assertEqual((code, asked["loops"]), (0, []))
                self.assert_says_what_to_write(asked.get("configure", ""))
                self.assertEqual(self.opened, [])

    def test_tick_stops_and_writes_nothing(self):
        for label, config in UNCONFIGURED.items():
            with self.subTest(config=label):
                self.configure(config)
                code, result, err = self.cli(l1_cmd, "tick")
                self.assertEqual((code, self.opened), (1, []))
                self.assert_says_what_to_write(result.get("configure", ""))
                self.assertIn("connector", err)
                # The secretary reads missing_sources as a calendar that was read only in part.
                self.assertNotIn("missing_sources", result)
                self.assertFalse((Path(self.home) / "briefs").exists())

    def test_digest_shows_a_queued_notice_as_unchecked(self):
        self.configure(None)
        notices.enqueue("L1", "l1:calendar:x", notices.state_hash({"a": 1}), "evening", "会議がある",
                        recheck={"kind": "event_upcoming", "ref": "calendar:x"})
        code, result, err = self.cli(digest_cmd, "flush")
        self.assertEqual((code, result["unchecked"], self.opened), (0, ["l1:calendar:x"], []))
        self.assert_says_what_to_write(err)

    def test_loops_read_nothing(self):
        self.configure(None)
        code, result, _ = self.cli(loops_cmd, "run", "L1")
        self.assertEqual((code, result["ran"][0]["reason"]), (1, "connector_not_harness"))
        code, result, _ = self.cli(loops_cmd, "begin", "L1")
        self.assertEqual((code, result["reads"], self.opened), (0, [], []))

    def test_the_fixtures_are_read_when_config_names_them(self):
        self.configure({"connector": "fake"})
        code, env, err = self.cli(env_cmd, "probe")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(all(env["sources"][store] for store in connectors.STORES))
        self.assertEqual(sorted(self.opened), sorted(connectors.STORES))
        code, asked, _ = self.cli(setup_cmd, "ask")
        self.assertEqual((code, asked["loops"]), (0, ["L1"]))
        self.assertNotIn("configure", asked)
        self.assertEqual(self.cli(l1_cmd, "tick")[0], 0)

    def test_sources_from_the_environment_do_not_name_a_connector(self):
        self.configure(None)
        with mock.patch.dict(os.environ, {"DESKSTACK_SOURCES": "calendar, mail"}):
            self.assertEqual(envprobe.connector_config()["sources"], ["calendar", "mail"])
            self.assertEqual(self.cli(l1_cmd, "tick")[0], 1)
        self.assertEqual(self.opened, [])

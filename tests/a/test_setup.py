"""First run: loop candidates by source, GT16 (no registration before approval)."""

import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from tests.a import HomeTestCase
from deskstack import connectors, envprobe, outbound, questions, setup_flow, store
from deskstack.commands import setup as setup_cmd

STUB = {"fake": "tests.a.stub_connector:StubConnector"}


class SetupTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self._registry = mock.patch.dict(connectors.REGISTRY, STUB)
        self._registry.start()
        (Path(self.home) / "config.json").write_text(json.dumps(
            {"connector": "fake", "approved_models": ["claude-opus-5.5"], "harness_model": "claude-sonnet-4-5"}))

    def tearDown(self):
        self._registry.stop()
        super().tearDown()

    def candidates(self, env):
        return {l["loop"]: l for l in env["loops"]}

    def test_all_sources_make_l1_a_candidate(self):
        env = envprobe.probe()
        self.assertTrue(all(env["sources"][s] for s in connectors.STORES))
        self.assertTrue(self.candidates(env)["L1"]["candidate"])
        self.assertEqual(setup_flow.offerable(env), ["L1"])

    def test_without_calendar_l1_and_l5_are_not_candidates(self):
        with mock.patch.dict(os.environ, {"DESKSTACK_SOURCES": "mail,linear,docs"}):
            env = envprobe.probe()
        loops = self.candidates(env)
        self.assertFalse(env["sources"]["calendar"])
        self.assertFalse(loops["L1"]["candidate"])
        self.assertIn("calendar", loops["L1"]["missing"])
        self.assertFalse(loops["L5"]["candidate"])
        self.assertEqual(setup_flow.offerable(env), [])

    def test_unimplemented_loops_are_never_offered(self):
        env = envprobe.probe()
        self.assertTrue(self.candidates(env)["L2"]["candidate"])
        self.assertNotIn("L2", setup_flow.offerable(env))

    def test_setup_question_has_the_question_shape(self):
        asked = setup_flow.ask(envprobe.probe())
        self.assertEqual(questions.validate(asked["options"]), [])
        self.assertIn("asked_at", asked["env"]["approval"])

    def test_register_before_approval_is_refused_and_writes_nothing(self):  # GT16
        env = setup_flow.ask(envprobe.probe())["env"]
        with self.assertRaises(outbound.Refused) as caught:
            setup_flow.register(env)
        self.assertEqual(caught.exception.gate, "GT16")
        self.assertFalse((Path(self.home) / "drafts").exists())
        self.assertEqual(store.read_all("ledger"), [])

    def test_register_of_an_unapproved_loop_is_refused(self):  # GT16
        env = setup_flow.approve(envprobe.probe(), ["L1"], "session:setup")
        with self.assertRaises(outbound.Refused):
            setup_flow.register(env, ["L2"])

    def test_approval_then_register_writes_only_drafts(self):
        env = setup_flow.approve(envprobe.probe(), ["L1"], "session:setup")
        self.assertEqual(env["watch_until"], "2027-01-26T10:00:00+09:00")
        drafts = setup_flow.register(env)
        self.assertEqual([d["action"] for d in drafts], ["schedule_register"])
        self.assertEqual(drafts[0]["payload"]["text"], "/loop 30m /secretary loop L1")
        self.assertEqual(drafts[0]["status"], "draft")
        pending = [e for e in store.read_all("ledger") if e.get("kind") == "draft_pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(store.read_all("decisions")[0]["source"]["kind"], "conversation")

    def test_approving_a_loop_that_is_not_offered_fails(self):
        with mock.patch.dict(os.environ, {"DESKSTACK_SOURCES": "mail"}):
            env = envprobe.probe()
        with self.assertRaises(ValueError):
            setup_flow.approve(env, ["L1"], "session:setup")

    def test_cli_register_before_approval_exits_3(self):  # GT16 through the command
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(setup_cmd.main(["ask"]), 0)
            self.assertEqual(setup_cmd.main(["register"]), 3)
        self.assertFalse((Path(self.home) / "drafts").exists())

    def test_env_json_keeps_the_approval_across_probes(self):
        env = setup_flow.approve(envprobe.probe(), ["L1"], "session:setup")
        envprobe.write(env)
        again = envprobe.probe()
        self.assertEqual(again["approval"]["loops"], ["L1"])
        self.assertEqual(again["watch_until"], env["watch_until"])

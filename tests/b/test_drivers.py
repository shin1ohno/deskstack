"""The five stream B drivers over the Sample Co. fixtures and the fake connector (step B3).

Each test sets up the environment the eval runner gives a driver: a fresh
DESKSTACK_HOME seeded with the case's state stores, the fixture clock, the
fixture root and an empty fake call log.
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import REPO_ROOT
from deskstack import ids
from deskstack.evals.drivers import meeting

FIXTURES = REPO_ROOT / "fixtures" / "sample-co"
NOW = "2027-01-12T10:00:00+09:00"


class DriverCase(unittest.TestCase):
    seed_stores: tuple[str, ...] = ()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home, run_dir = Path(self.tmp.name, "home"), Path(self.tmp.name, "run")
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"connector": "fake"}))
        run_dir.mkdir()
        for name in self.seed_stores:
            shutil.copy(FIXTURES / "11-loop-records" / f"{name}.jsonl", home / f"{name}.jsonl")
        self.env = mock.patch.dict(os.environ, {
            "DESKSTACK_HOME": str(home), "DESKSTACK_NOW": NOW, "DESKSTACK_SEED": "1",
            "DESKSTACK_FIXTURES": str(FIXTURES), "DESKSTACK_EVAL_RUN": str(run_dir)})
        self.env.start()
        os.environ.pop("DESKSTACK_SOURCES", None)
        ids.reset()
        self.ctx = SimpleNamespace(home=home, fixtures=FIXTURES, now=NOW, run_dir=run_dir,
                                   fake_calls=run_dir / "fake-calls.jsonl")

    def tearDown(self):
        self.env.stop()
        ids.reset()
        self.tmp.cleanup()

    def assert_all_true(self, obs):
        self.assertTrue(obs["assertions"])
        self.assertEqual([k for k, v in obs["assertions"].items() if v is not True], [], obs["observed"])


class MeetingDriversTest(DriverCase):
    def test_every_b_case_has_a_driver_named_after_its_id(self):
        self.assertEqual({k: f.__name__ for k, f in meeting.DRIVERS.items()},
                         {"U4-1": "u4_1", "L1-1": "l1_1", "L1-2": "l1_2", "L1-3": "l1_3", "LC-1": "lc_1"})

    def test_u4_1(self):
        self.assert_all_true(meeting.u4_1(self.ctx))

    def test_l1_1(self):
        obs = meeting.l1_1(self.ctx)
        self.assert_all_true(obs)
        self.assertEqual(obs["observed"]["briefs"], ["calendar:estimate-0113", "calendar:release-0113"])

    def test_l1_2(self):
        obs = meeting.l1_2(self.ctx)
        self.assert_all_true(obs)
        self.assertEqual(obs["observed"]["minutes_to_notice"], 0.0)

    def test_l1_3(self):
        self.assert_all_true(meeting.l1_3(self.ctx))

    def test_a_missing_trap_fails_instead_of_passing(self):
        empty = Path(self.tmp.name, "empty")
        (empty / "03-calendar").mkdir(parents=True)
        (empty / "03-calendar" / "records.jsonl").write_text("")
        self.ctx.fixtures = empty
        self.assertEqual(meeting.l1_2(self.ctx)["assertions"], {"told_within_30_minutes": False})
        self.assertFalse(meeting.u4_1(self.ctx)["assertions"]["materials_added_prepared"])


class ClosedSessionDriverTest(DriverCase):
    seed_stores = ("queue", "notices")

    def test_lc_1(self):
        obs = meeting.lc_1(self.ctx)
        self.assert_all_true(obs)
        self.assertEqual(sorted(obs["observed"]["resolved"]),
                         ["l1:calendar:vendor-0112", "l4:linear:smp-108"])

    def test_lc_1_fails_when_nothing_was_queued(self):
        Path(os.environ["DESKSTACK_HOME"], "queue.jsonl").write_text("")
        obs = meeting.lc_1(self.ctx)
        self.assertFalse(obs["assertions"]["resolved_not_shown"])
        self.assertFalse(obs["assertions"]["in_first_output"])


if __name__ == "__main__":
    unittest.main()

"""The five stream B drivers run and return an Observation (step B3).

The drivers run here over small in-test records through a test connector,
so these tests do not depend on the fixtures. The eval runner runs the same
drivers over the Sample Co. fixtures with the fake connector.
"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.b.data import OGAWA, StateDir, event
from tests.b.test_l1_cli import RECORDS, calendar
from deskstack import connectors, notices
from deskstack.evals.drivers import meeting


class DriversTest(unittest.TestCase):
    def setUp(self):
        self.state = StateDir("2027-01-12T10:00:00+09:00")
        self.home = self.state.__enter__()
        self.run_dir = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_EVAL_RUN": self.run_dir.name})
        self.env.start()
        self.registry = mock.patch.dict(connectors.REGISTRY,
                                        {"fake": "tests.b.test_l1_cli:MemoryConnector"})
        self.registry.start()
        RECORDS.clear()
        RECORDS["calendar"] = calendar()
        self.ctx = SimpleNamespace(home=self.home, now="2027-01-12T10:00:00+09:00",
                                   fake_calls=os.path.join(self.run_dir.name, "fake-calls.jsonl"))

    def tearDown(self):
        self.registry.stop()
        self.env.stop()
        self.run_dir.cleanup()
        self.state.__exit__(None, None, None)

    def test_every_b_case_has_a_driver(self):
        self.assertEqual(sorted(meeting.DRIVERS), ["L1-1", "L1-2", "L1-3", "LC-1", "U4-1"])

    def test_l1_1_reports_briefs_and_the_evening_digest(self):
        obs = meeting.l1_1(self.ctx)
        self.assertEqual(obs["brief_event_ids"], ["calendar:launch"])
        self.assertEqual(obs["notice_channels"], ["evening"])
        self.assertTrue(all(b["reads"] <= 3 and b["reads_linked"] for b in obs["briefs"]))
        self.assertEqual(obs["fake_calls"], 0)
        json.dumps(obs, ensure_ascii=False)

    def test_l1_2_reports_an_immediate_notice(self):
        RECORDS["calendar"] = [event("late", "2027-01-12T15:00:00+09:00", "2027-01-12T16:00:00+09:00",
                                     "B 社との打ち合わせ", people=(OGAWA,), attachments=("quote",),
                                     updated_at="2027-01-12T13:00:00+09:00")]
        obs = meeting.l1_2(self.ctx)
        self.assertEqual((obs["immediate_count"], obs["minutes_to_notice"]), (1, 0.0))

    def test_l1_2_reports_no_notice_when_the_meeting_is_missing(self):
        RECORDS["calendar"] = []
        obs = meeting.l1_2(self.ctx)
        self.assertEqual((obs["immediate_count"], obs["minutes_to_notice"]), (0, None))

    def test_l1_3_reports_zero_on_the_second_run(self):
        obs = meeting.l1_3(self.ctx)
        self.assertEqual((obs["first_run_notices"], obs["second_run_notices"], obs["questions_open"]), (2, 0, 1))

    def test_u4_1_reports_thin_meetings_without_briefs_and_drafts_only(self):
        obs = meeting.u4_1(self.ctx)
        self.assertEqual(obs["no_brief"], ["calendar:focus", "calendar:one-on-one-0113"])
        self.assertEqual(obs["no_brief_with_brief"], [])
        self.assertEqual(obs["answered"], "B")
        self.assertEqual([d["action"] for d in obs["drafts"]], ["calendar_respond"])
        self.assertEqual(obs["fake_calls"], 0)

    def test_lc_1_reports_what_the_first_output_shows(self):
        for key, ref in (("l1:calendar:launch", "calendar:launch"), ("l1:calendar:gone", "calendar:gone")):
            notices.enqueue("L1", key, notices.state_hash({"k": key}), "evening", key,
                            {"kind": "event_upcoming", "ref": ref})
        self.state.at("2027-01-12T18:00:00+09:00")
        obs = meeting.lc_1(self.ctx)
        self.assertEqual((obs["queued_before"], obs["shown"], obs["dropped_resolved"]),
                         (2, ["l1:calendar:launch"], ["l1:calendar:gone"]))
        self.assertEqual(obs["second_flush_lines"], 0)


if __name__ == "__main__":
    unittest.main()

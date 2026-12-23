"""`deskstack loops`: what is due starts one unattended session, and nothing else starts one."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.b.data import StateDir
from deskstack import envprobe, ledger, notices, settings_gen
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import loops as loops_cmd
from deskstack.connectors import harness
from deskstack.loops import l1, lease

DESKSTACK = str(REPO_ROOT / "bin" / "deskstack")
TUESDAY = "2027-01-12T"
L1_ROW = {"loop": "L1", "requires_any": [], "requires_all": ["calendar"], "interval_minutes": 30,
          "schedule": {"at": ["17:00"]}, "implemented": True}


def calendar_answer(*events):
    return {"accessRole": "owner", "timeZone": "Asia/Tokyo", "events": [
        {"id": local, "summary": title, "status": "confirmed", "updated": "2027-01-11T00:00:00Z",
         "start": {"dateTime": f"{day}T10:00:00+09:00"}, "end": {"dateTime": f"{day}T11:00:00+09:00"},
         "organizer": {"email": "aoki@sample.example"},
         "attendees": [{"email": "aoki@sample.example", "responseStatus": "accepted"},
                       {"email": "self@sample.example", "self": True, "responseStatus": "accepted"}]}
        for local, title, day in events]}


def ended(pid):
    """Whether a process is gone, or only waits to be collected, within a few seconds."""
    for _ in range(50):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


class LoopsCase(unittest.TestCase):
    ROWS = [L1_ROW]

    def setUp(self):
        self.state = StateDir(TUESDAY + "09:00:00+09:00")
        self.home = Path(self.state.__enter__())
        self.addCleanup(self.state.__exit__, None, None, None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fake = Path(folder.name)
        (self.fake / "claude").symlink_to(REPO_ROOT / "tests" / "b" / "fake_claude.py")
        env = mock.patch.dict(os.environ, {"FAKE_CLAUDE": str(self.fake),
                                           "PATH": f"{self.fake}:{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES"):
            os.environ.pop(name, None)
        config = mock.patch.object(envprobe, "loops_config", lambda: {"loops": self.ROWS})
        config.start()
        self.addCleanup(config.stop)
        (self.home / "config.json").write_text(json.dumps({"connector": "harness"}))
        self.approve("L1")
        self.behave("works")
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer(("e1", "Kite 公開判断", "2027-01-13"))))

    def approve(self, *loops):
        envprobe.write({"v": 1, "probed_at": TUESDAY + "09:00:00+09:00", "sources": {}, "approved_models": [],
                        "harness_model": "harness", "loops": [],
                        "approval": {"asked_at": TUESDAY + "09:00:00+09:00", "approved_at": TUESDAY + "09:00:00+09:00",
                                     "loops": list(loops)}})

    def behave(self, mode):
        (self.fake / "mode").write_text(mode)

    def calls(self):
        log = self.fake / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def at(self, moment):
        self.state.at(TUESDAY + moment + ":00+09:00")

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = loops_cmd.main(list(argv))
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def on_the_timetable(self):
        """The first check only puts the loop on the timetable."""
        self.assertEqual(self.cli("run"), (0, {"ran": []}))


class RunTest(LoopsCase):
    def test_nothing_due_starts_no_session(self):
        for moment in ("09:00", "12:00", "16:59"):
            self.at(moment)
            self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(self.calls(), [])
        self.at("17:00")
        self.assertEqual(self.cli("run")[0], 0)
        self.assertEqual(len(self.calls()), 1)

    def test_a_due_loop_reads_and_queues_its_notice_once(self):
        self.on_the_timetable()
        self.at("17:10")
        code, out = self.cli("run")
        self.assertEqual((code, [(r["loop"], r["state"]) for r in out["ran"]]), (0, [("L1", "succeeded")]))
        self.assertEqual([(q["channel"], q["line"]) for q in notices.pending()],
                         [("evening", "明日 10:00 Kite 公開判断: 読むだけ（新しい会議）")])
        self.assertEqual(json.loads((self.fake / "tick.json").read_text())["triage"][0]["why"], "new")
        self.at("17:20")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(len(self.calls()), 1)

    def test_what_a_run_read_is_gone_when_it_ends(self):
        self.on_the_timetable()
        self.at("17:00")
        self.cli("run")
        self.assertEqual(list((self.home / "stage").glob("runs/*/bodies")), [])
        self.assertEqual(len(list((self.home / "stage").glob("runs/*/pages/*.json"))), 2)

    def test_the_session_gets_the_checked_permissions_an_empty_folder_and_its_number(self):
        self.on_the_timetable()
        self.at("17:00")
        self.cli("run")
        call = self.calls()[0]
        settings_gen.check_headless_args(call["args"], DESKSTACK, expected={"--plugin-dir": str(REPO_ROOT)})
        self.assertEqual((call["in_folder"], call["nonblocking"]), ([], "false"))
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.home))
        self.assertEqual(int(call["run"]), lease.runs("L1")[0]["run"])

    def test_a_tool_that_a_session_reported_is_denied_by_name_from_then_on(self):
        self.on_the_timetable()
        self.at("17:00")
        self.behave("silent")
        for moment in ("17:00", "17:30", "18:00"):
            self.at(moment)
            self.cli("run")
        denied = [call["args"][call["args"].index("--disallowedTools") + 1].split(",") for call in self.calls()]
        self.assertEqual(["mcp__other__post_note" in names for names in denied], [False, True, True])

    def test_a_folder_with_settings_of_its_own_is_refused(self):
        self.on_the_timetable()
        (self.home / "launch" / ".claude").mkdir(parents=True)
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["state"], self.calls()), (1, "failed", []))

    def test_a_missing_connection_fails_the_run_at_the_start(self):
        self.on_the_timetable()
        self.behave("signed_out")
        self.at("17:00")
        started = time.monotonic()
        code, out = self.cli("run")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", "not_connected: calendar"))
        self.assertTrue(ended(int((self.fake / "child").read_text())))

    def test_a_session_that_hangs_is_stopped_with_its_children(self):
        self.on_the_timetable()
        self.behave("hangs")
        self.at("17:00")
        with mock.patch.object(loops_cmd, "SESSION_SECONDS", 2):
            code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", "timed_out"))
        self.assertTrue(ended(int((self.fake / "child").read_text())))
        self.assertIsNotNone(lease.acquire("L1", 15))

    def test_a_child_that_outlives_its_session_is_stopped_too(self):
        self.on_the_timetable()
        self.behave("leaves_child")
        self.at("17:00")
        with mock.patch.object(loops_cmd, "SESSION_SECONDS", 2):
            code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", "timed_out"))
        self.assertTrue(ended(int((self.fake / "child").read_text())))

    def test_a_session_that_ends_well_without_the_last_step_is_a_failure(self):
        self.on_the_timetable()
        self.at("17:00")
        for mode, reason in (("silent", "no_result"), ("crashes", "claude_failed")):
            self.behave(mode)
            with self.subTest(mode=mode):
                code, out = self.cli("run", "L1")
                self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", reason))
        self.assertEqual(notices.pending(), [])

    def test_a_failed_run_is_tried_again_after_half_an_hour(self):
        self.on_the_timetable()
        self.behave("silent")
        self.at("17:00")
        self.cli("run")
        self.behave("works")
        self.at("17:20")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.at("17:30")
        self.assertEqual(self.cli("run")[1]["ran"][0]["state"], "succeeded")

    def test_a_loop_in_progress_is_left_alone(self):
        self.on_the_timetable()
        self.at("17:00")
        lease.acquire("L1", 15)
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(self.cli("run", "L1"), (3, {"ran": [{"loop": "L1", "state": "refused", "reason": "busy"}]}))
        self.assertEqual(self.calls(), [])

    def test_only_approved_loops_run_by_themselves(self):
        self.on_the_timetable()
        self.approve()
        self.at("17:00")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        (self.home / "env.json").unlink()
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(self.calls(), [])

    def test_packets_of_past_days_go_even_when_nothing_is_due(self):
        packets = self.home / "briefs" / "2027-01-11" / "packets"
        packets.mkdir(parents=True)
        (packets / "e1.json").write_text("{}")
        self.cli("run")
        self.assertFalse(packets.exists())


class TwoLoopsTest(LoopsCase):
    ROWS = [{**L1_ROW, "loop": "L4", "requires_all": []}, L1_ROW]

    def test_loops_due_at_one_time_each_run_and_a_failure_stops_no_other(self):
        self.approve("L1", "L4")
        self.on_the_timetable()
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, [(r["loop"], r["state"]) for r in out["ran"]]),
                         (1, [("L4", "failed"), ("L1", "succeeded")]))


class SwitchTest(LoopsCase):
    def test_a_loop_that_is_off_does_not_run_until_it_is_on_again(self):
        self.on_the_timetable()
        self.cli("off", "L1")
        self.at("17:00")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.at("17:10")
        self.assertEqual(self.cli("on", "L1")[0], 0)
        self.assertEqual(self.cli("run"), (0, {"ran": []}))  # 17:00 passed while it was off
        self.assertEqual(self.calls(), [])
        self.state.at("2027-01-13T17:00:00+09:00")
        self.assertEqual(self.cli("run")[1]["ran"][0]["loop"], "L1")

    def test_list_and_due_say_what_run_will_do(self):
        self.on_the_timetable()
        row = self.cli("list")[1]["loops"][0]
        self.assertEqual((row["loop"], row["approved"], row["off"], row["next"], row["last_run"], row["last_success"]),
                         ("L1", True, False, TUESDAY + "17:00:00+09:00", None, None))
        self.assertEqual(self.cli("due"), (0, {"due": []}))
        self.at("17:05")
        self.assertEqual(self.cli("due"), (0, {"due": [{"loop": "L1", "since": TUESDAY + "17:00:00+09:00"}]}))
        self.cli("run")
        self.assertEqual(self.cli("due"), (0, {"due": []}))
        row = self.cli("list")[1]["loops"][0]
        self.assertEqual((row["last_run"]["state"], row["last_success"]), ("succeeded", TUESDAY + "17:05:00+09:00"))

    def test_an_unknown_loop_is_a_usage_error(self):
        for argv in (("run", "L9"), ("begin", "L2"), ("off", "../L1")):
            self.assertEqual(self.cli(*argv)[0], 2, argv)


class SessionTest(LoopsCase):
    """`/secretary loop L1`: the session of the owner takes the same turn."""

    def test_a_session_takes_the_turn_and_gives_it_back(self):
        code, begun = self.cli("begin", "L1")
        self.assertEqual((code, begun["loop"]), (0, "L1"))
        self.assertEqual(begun["reads"], l1.reads(l1_cmd.clock.now()))
        self.assertEqual(self.cli("begin", "L1")[0], 3)
        self.assertEqual(harness.batches(begun["run"]), [])
        code, ended = self.cli("end", "L1", "--run", str(begun["run"]))
        self.assertEqual((code, ended["state"]), (0, "succeeded"))
        self.assertEqual(self.cli("begin", "L1")[0], 0)

    def test_a_session_can_give_up(self):
        begun = self.cli("begin", "L1")[1]
        self.assertEqual(self.cli("end", "L1", "--run", str(begun["run"]), "--failed")[1]["state"], "failed")

    def test_a_number_that_the_stage_already_used_gives_the_turn_back(self):
        harness.begin(1, l1_cmd.clock.parse(TUESDAY + "09:30:00+09:00"))
        harness.end(1)
        self.assertEqual(self.cli("begin", "L1")[0], 3)
        self.assertEqual((self.cli("begin", "L1")[1]["run"], lease.runs("L1")[1]["state"]), (2, "failed"))

    def test_only_the_current_run_can_be_ended(self):
        old = self.cli("begin", "L1")[1]["run"]
        self.cli("end", "L1", "--run", str(old), "--failed")
        new = self.cli("begin", "L1")[1]["run"]
        self.assertEqual(self.cli("end", "L1", "--run", str(old))[0], 3)
        self.assertEqual([(r["run"], r["state"]) for r in lease.runs("L1")], [(new, "running"), (old, "failed")])


class ReadsTest(LoopsCase):
    """The reads that the sessions are told to do are enough for the harness connector to call them complete."""

    def test_the_reads_cover_what_the_tick_asks(self):
        self.state.at("2027-01-15T17:00:00+09:00")  # Friday: the next working day is Monday
        reads = {r["tool"]: r["input"] for r in l1.reads(l1_cmd.clock.now())}
        self.assertEqual(reads["mcp__claude_ai_Google_Calendar__list_events"],
                         {"startTime": "2027-01-01T00:00:00+09:00", "endTime": "2027-01-19T00:00:00+09:00"})
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer(("e1", "Kite 公開判断", "2027-01-18"))))
        code, out = self.cli("run", "L1")
        self.assertEqual((code, out["ran"][0]["state"]), (0, "succeeded"))
        tick = json.loads((self.fake / "tick.json").read_text())
        self.assertEqual((tick["for_date"], tick["queued"]), ("2027-01-18", 1))
        self.assertNotIn("mail", tick["missing_sources"])
        self.assertEqual(len(ledger.list_items(kind="decision_pending")), 1)


if __name__ == "__main__":
    unittest.main()

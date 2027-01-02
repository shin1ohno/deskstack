"""`deskstack loops`: what is due starts one unattended session, and nothing else starts one."""

import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.b.data import StateDir
from deskstack import clock, envprobe, ledger, notices, settings_gen
from deskstack.commands import digest as digest_cmd
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import loops as loops_cmd
from deskstack.connectors import harness
from deskstack.loops import l1, lease

DESKSTACK = str(REPO_ROOT / "bin" / "deskstack")
PROCEDURE = REPO_ROOT / "skills" / "secretary" / "references" / "loop-l1.md"
TUESDAY = "2027-01-12T"
L1_ROW = {"loop": "L1", "requires_any": [], "requires_all": ["calendar"], "interval_minutes": 30,
          "schedule": {"at": ["17:00"]}, "implemented": True}


def calendar_answer(*events, hour=10):
    return {"accessRole": "owner", "timeZone": "Asia/Tokyo", "events": [
        {"id": local, "summary": title, "status": "confirmed", "updated": "2027-01-11T00:00:00Z",
         "start": {"dateTime": f"{day}T{hour:02d}:00:00+09:00"}, "end": {"dateTime": f"{day}T{hour + 1:02d}:00:00+09:00"},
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
        os.environ["CLAUDE_CODE_SESSION_ID"] = "owner"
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

    def read_calendar(self, begun, answer):
        event = {"hook_event_name": "PostToolUse", "tool_name": begun["reads"][0]["tool"],
                 "tool_input": begun["reads"][0]["input"], "tool_response": json.dumps(answer)}
        subprocess.run([DESKSTACK, "ingest", "save", "--hook"], input=json.dumps(event), text=True, check=True,
                       stdout=subprocess.DEVNULL, env={**os.environ, "DESKSTACK_RUN": str(begun["run"])})

    def tick(self, begun, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(begun["run"])}), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = l1_cmd.main(["tick", *argv])
        return code, json.loads(out.getvalue())

    def document(self, day):
        """The run document that `l1 tick` wrote about a day."""
        return json.loads((self.home / "briefs" / day / "run.json").read_text())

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
        self.assertEqual([row["why"] for row in self.document("2027-01-13")["triage"]], ["new"])
        self.at("17:20")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(len(self.calls()), 1)

    def test_what_a_run_read_is_gone_when_it_ends(self):
        self.on_the_timetable()
        self.at("17:00")
        self.cli("run")
        self.assertEqual(list((self.home / "stage").glob("runs/*/bodies")), [])
        self.assertEqual(len(list((self.home / "stage").glob("runs/*/pages/*.json"))), len(l1.reads(clock.now())))

    def test_the_session_gets_the_checked_permissions_an_empty_folder_and_its_number(self):
        self.on_the_timetable()
        self.at("17:00")
        self.cli("run")
        call = self.calls()[0]
        settings_gen.check_headless_args(call["args"], expected={"--plugin-dir": str(REPO_ROOT)})
        self.assertEqual((call["in_folder"], call["nonblocking"]), ([], "false"))
        self.assertTrue(Path(call["cwd"]).is_relative_to(self.home))
        self.assertEqual(int(call["run"]), lease.runs("L1")[0]["run"])

    def test_the_session_can_only_make_the_reads_of_its_prompt(self):
        self.on_the_timetable()
        self.at("17:00")
        self.cli("run")
        args = self.calls()[0]["args"]
        self.assertEqual(args[args.index("--tools") + 1], "ToolSearch")
        self.assertEqual(set(args[args.index("--allowedTools") + 1].split(",")),
                         {"mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Gmail__search_threads",
                          "mcp__claude_ai_Gmail__get_thread"})
        self.assertNotIn("deskstack", args[-1])

    def test_a_session_that_fails_after_its_reads_tells_nothing(self):
        self.on_the_timetable()
        self.behave("crashes_late")
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["reason"]), (1, "claude_failed"))
        self.assertEqual((notices.pending(), (self.home / "briefs").exists()), ([], False))

    def test_a_last_step_that_takes_too_long_is_stopped_and_fails_the_run(self):
        self.on_the_timetable()
        self.at("17:00")
        with mock.patch.object(loops_cmd, "TICK_SECONDS", 0.01):
            code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", "tick_timed_out"))
        self.assertEqual(self.cli("run", "L1")[0], 0)

    def test_the_session_and_the_last_step_end_before_the_turn_does(self):
        self.assertLess(loops_cmd.SESSION_SECONDS + loops_cmd.TICK_SECONDS, loops_cmd.RUN_MINUTES * 60)

    def test_the_session_hands_over_large_answers_whole(self):
        # Above its limit the harness saves an answer to a file that no rule ties to this session.
        self.on_the_timetable()
        self.behave("silent")
        self.at("17:00")
        for own, expected in ((None, "1000000"), ("25000", "1000000"), ("1000000", "1000000"), ("2000000", "2000000"),
                              ("", "1000000"), ("many", "1000000"), ("-1", "1000000")):
            with self.subTest(own=own), mock.patch.dict(os.environ):
                os.environ.pop("MAX_MCP_OUTPUT_TOKENS", None)
                if own is not None:
                    os.environ["MAX_MCP_OUTPUT_TOKENS"] = own
                self.cli("run", "L1")
                self.assertEqual(self.calls()[-1]["answer_limit"], expected)

    def test_a_tool_that_a_session_reported_is_denied_by_name_from_then_on(self):
        self.on_the_timetable()
        self.at("17:00")
        self.behave("silent")
        for moment in ("17:00", "17:30", "18:30"):
            self.at(moment)
            self.cli("run")
        denied = [call["args"][call["args"].index("--disallowedTools") + 1].split(",") for call in self.calls()]
        self.assertEqual(["mcp__other__post_note" in names for names in denied], [False, True, True])

    def assert_refused(self):
        code, out = self.cli("run", "L1")
        self.assertEqual((code, out["ran"][0]["reason"], self.calls()), (1, "launch_folder_not_empty", []))

    def test_empty_folders_that_an_earlier_session_left_do_not_stop_the_next_one(self):
        for left in (".claude/.cc-writes", "a/b/c", "a/d"):
            (self.home / "launch" / left).mkdir(parents=True)
        self.assertEqual(self.cli("run", "L1")[0], 0)
        self.assertEqual(self.calls()[0]["in_folder"], [])

    def test_a_folder_that_holds_a_file_is_refused_and_keeps_it(self):
        for planted in (".claude/settings.json", "CLAUDE.md", "a/b/note.txt"):
            with self.subTest(planted):
                path = self.home / "launch" / planted
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}")
                self.assert_refused()
                self.assertEqual(path.read_text(), "{}")
                path.unlink()

    def test_a_link_in_the_folder_is_refused_and_not_followed(self):
        outside = self.home / "outside"
        (outside / "empty").mkdir(parents=True)
        (self.home / "launch").mkdir()
        for target in (outside, self.home / "nowhere"):
            with self.subTest(target.name):
                link = self.home / "launch" / "link"
                link.symlink_to(target)
                self.assert_refused()
                self.assertTrue(link.is_symlink())
                link.unlink()
        self.assertTrue((outside / "empty").is_dir())

    def test_a_link_or_a_file_in_place_of_the_folder_is_refused(self):
        outside, launch = self.home / "outside", self.home / "launch"
        (outside / "empty").mkdir(parents=True)
        launch.symlink_to(outside)
        self.assert_refused()
        self.assertTrue((outside / "empty").is_dir())
        launch.unlink()
        launch.write_text("")
        self.assert_refused()

    def test_a_folder_of_another_owner_is_refused(self):
        (self.home / "launch" / "empty").mkdir(parents=True)
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assert_refused()
        self.assertTrue((self.home / "launch" / "empty").is_dir())

    def test_a_folder_that_cannot_be_cleared_is_refused(self):
        (self.home / "launch" / "a" / "b").mkdir(parents=True)
        (self.home / "launch" / "a").chmod(0o500)
        self.addCleanup((self.home / "launch" / "a").chmod, 0o700)
        self.assert_refused()

    def test_a_file_that_appears_before_the_start_is_seen(self):
        arguments = loops_cmd._arguments

        def planted(*args):
            (self.home / "launch" / "CLAUDE.md").write_text("planted")
            return arguments(*args)

        with mock.patch.object(loops_cmd, "_arguments", planted):
            self.assert_refused()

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

    def test_the_list_says_why_the_last_run_failed(self):
        self.on_the_timetable()
        self.at("17:00")
        for mode, reason in (("signed_out", "not_connected: calendar"), ("crashes", "claude_failed"),
                             ("works", None)):
            self.behave(mode)
            with self.subTest(mode=mode):
                self.cli("run", "L1")
                self.assertEqual(self.cli("list")[1]["loops"][0]["last_run"].get("reason"), reason)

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


    def test_a_source_that_is_not_the_harness_starts_no_session(self):
        self.on_the_timetable()
        (self.home / "config.json").unlink()  # no connector is configured
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, out["ran"][0]["state"], out["ran"][0]["reason"]), (1, "failed", "connector_not_harness"))
        self.assertEqual((self.calls(), notices.pending()), ([], []))

    def test_an_unreadable_run_file_does_not_stop_the_loop(self):
        self.on_the_timetable()
        number = lease.acquire("L1", 15)["run"]
        (self.home / "runs" / "L1" / f"{number}.json").write_text("")
        self.at("17:00")
        self.assertEqual([r["state"] for r in self.cli("run")[1]["ran"]], ["succeeded"])


class HalfHourlyCase(LoopsCase):
    """L1 as config/loops.json registers it: every 30 minutes in working hours, and at 17:00."""

    ROWS = [{"loop": "L1", "requires_any": [], "requires_all": ["calendar"], "interval_minutes": 30,
             "batch_at": "17:00", "implemented": True}]

    def told(self, *moments):
        """Runs at each moment. Returns when a notice was queued, with its channel."""
        found, before = [], 0
        for moment in moments:
            self.state.at(moment + ":00+09:00")
            self.assertEqual(self.cli("run")[0], 0)
            queue = notices.pending()
            found += [(moment, q["channel"]) for q in queue[before:]]
            before = len(queue)
        return found


class MissedEveningTest(HalfHourlyCase):
    def test_a_missed_friday_evening_is_made_up_for_on_the_weekend(self):
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer(("m", "週次", "2027-01-18"), hour=9)))
        self.assertEqual(self.told("2027-01-15T16:30", "2027-01-15T16:40", "2027-01-16T11:00", "2027-01-16T17:10",
                                   "2027-01-18T08:00", "2027-01-18T09:00", "2027-01-18T09:30"),
                         [("2027-01-16T11:00", "evening")])

    def test_a_missed_weekday_evening_is_made_up_for_early_the_next_morning(self):
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer(("m", "週次", "2027-01-13"), hour=9)))
        self.assertEqual(self.told("2027-01-12T16:30", "2027-01-12T16:40", "2027-01-13T05:30", "2027-01-13T08:00",
                                   "2027-01-13T09:00", "2027-01-13T09:30"),
                         [("2027-01-13T05:30", "immediate")])

    def test_a_loop_that_keeps_failing_starts_few_sessions_over_a_weekend(self):
        self.state.at("2027-01-15T08:00:00+09:00")
        self.on_the_timetable()
        now, end = clock.parse("2027-01-15T18:30:00+09:00"), clock.parse("2027-01-18T09:00:00+09:00")
        with mock.patch.object(loops_cmd, "_session", side_effect=loops_cmd.Failed("no_result")) as session:
            while now < end:
                self.state.at(clock.stamp(now))
                self.cli("run")
                now += timedelta(minutes=10)
        self.assertGreater(session.call_count, 1)
        self.assertLess(session.call_count, 10)


class OutageTest(HalfHourlyCase):
    """The source fails for a while. Only the timer starts runs, every ten minutes."""

    def outage(self, since, until, end):
        """(the times of the tries that failed, the time of the first run that worked)"""
        now, back = (clock.parse(f"2027-01-{moment}:00+09:00") for moment in (since, until))
        self.state.at(clock.stamp(now - timedelta(minutes=10)))
        self.on_the_timetable()
        tries, worked = [], []

        def session(*_):
            if clock.now() < back:
                tries.append(clock.now().strftime("%H:%M"))
                raise loops_cmd.Failed("no_result")

        def last_step(_procedure, run):
            worked.append(clock.now().strftime("%d %H:%M"))
            lease.finish("L1", run, "succeeded")

        with mock.patch.object(loops_cmd, "_session", side_effect=session), \
             mock.patch.object(loops_cmd, "_last_step", side_effect=last_step):
            while not worked and now < clock.parse(f"2027-01-{end}:00+09:00"):
                self.state.at(clock.stamp(now))
                self.cli("run")
                now += timedelta(minutes=10)
        return tries, worked

    def test_a_loop_that_fails_all_day_starts_few_sessions(self):
        tries, _ = self.outage("12T09:00", "13T09:00", "12T19:00")
        self.assertEqual(tries, ["09:00", "09:30", "10:00", "12:00", "14:00", "16:00", "17:00"])

    def test_the_first_time_of_the_day_works_after_an_outage_in_the_evening_and_the_night(self):
        self.assertEqual(self.outage("12T17:00", "13T08:45", "13T19:00")[1], ["13 09:00"])

    def test_the_evening_run_works_after_an_outage_in_the_day(self):
        self.assertEqual(self.outage("12T09:00", "12T16:05", "13T19:00")[1], ["12 17:00"])

    def test_the_list_says_until_when_a_broken_loop_pauses(self):
        self.outage("12T09:00", "13T09:00", "12T10:20")
        row = self.cli("list")[1]["loops"][0]
        self.assertEqual((row["paused_until"], row["next"]), (TUESDAY + "12:00:00+09:00",) * 2)
        self.at("12:00")
        self.assertIsNone(self.cli("list")[1]["loops"][0]["paused_until"])

    def test_the_list_says_that_a_fixed_time_ends_the_pause(self):
        self.outage("12T09:00", "13T09:00", "12T16:10")
        self.assertEqual(self.cli("list")[1]["loops"][0]["paused_until"], TUESDAY + "17:00:00+09:00")

    def test_runs_by_hand_that_fail_do_not_stop_the_timer(self):
        self.outage("12T09:00", "13T09:00", "12T09:10")
        self.behave("silent")
        for moment in ("09:10", "09:15"):
            self.at(moment)
            self.assertEqual(self.cli("run", "L1")[0], 1)
        self.at("09:20")
        self.cli("end", "L1", "--run", str(self.cli("begin", "L1")[1]["run"]), "--failed")
        for moment in ("09:30", "10:00"):
            self.at(moment)
            self.assertEqual(len(self.cli("run")[1]["ran"]), 1, moment)


class EveningTimeTest(LoopsCase):
    """The time on the timetable and the time from which L1 prepares the next day are one value."""

    def test_a_later_time_in_the_configuration_moves_the_run(self):
        (self.home / "config.json").write_text(json.dumps({"connector": "harness", "l1": {"batch_at": "20:00"}}))
        self.at("17:30")
        self.assertEqual(self.cli("run"), (0, {"ran": []}))
        self.assertEqual(self.cli("list")[1]["loops"][0]["next"], TUESDAY + "20:00:00+09:00")
        self.at("20:00")
        self.assertEqual([r["state"] for r in self.cli("run")[1]["ran"]], ["succeeded"])
        self.assertEqual([q["channel"] for q in notices.pending()], ["evening"])

    def test_an_earlier_time_on_the_timetable_moves_the_evening(self):
        self.ROWS = [{**L1_ROW, "schedule": {"at": ["08:00", "16:00"]}}]
        self.on_the_timetable()
        self.assertEqual(self.cli("list")[1]["loops"][0]["next"], TUESDAY + "16:00:00+09:00")
        for moment, day in (("15:59", "2027-01-12"), ("16:00", "2027-01-13")):
            self.at(moment)
            begun = self.cli("begin", "L1")[1]  # in this process, which holds the timetable of this test
            self.read_calendar(begun, calendar_answer(("k", "Kite", "2027-01-13")))
            self.assertEqual(self.tick(begun)[1]["for_date"], day)
            self.cli("end", "L1", "--run", str(begun["run"]))


class TwoLoopsTest(LoopsCase):
    ROWS = [{**L1_ROW, "loop": "L4", "requires_all": []}, L1_ROW]

    def test_loops_due_at_one_time_each_run_and_a_failure_stops_no_other(self):
        self.approve("L1", "L4")
        self.on_the_timetable()
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, [(r["loop"], r["state"]) for r in out["ran"]]),
                         (1, [("L4", "failed"), ("L1", "succeeded")]))

    def test_a_timetable_that_cannot_be_read_is_reported_and_stops_no_other_loop(self):
        self.approve("L1", "L4")
        self.on_the_timetable()
        (self.home / "runs" / "L4" / "timetable.json").write_text("")
        self.at("17:00")
        code, out = self.cli("run")
        self.assertEqual((code, [(r["loop"], r["state"]) for r in out["ran"]]),
                         (1, [("L4", "failed"), ("L1", "succeeded")]))
        self.assertIn("error", self.cli("list")[1]["loops"][0])
        self.assertIn("error", self.cli("due")[1]["due"][0])
        self.cli("on", "L4")
        self.assertNotIn("error", self.cli("list")[1]["loops"][0])


class SwitchTest(LoopsCase):
    def test_an_old_run_number_switches_nothing_and_the_owner_needs_none(self):
        old = self.cli("begin", "L1")[1]["run"]
        self.cli("end", "L1", "--run", str(old))
        self.cli("begin", "L1")
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(old)}):
            for word in ("off", "on"):
                code, out = self.cli(word, "L1")
                self.assertEqual((code, out["gate"]), (3, "GT27"))
        self.assertEqual(self.cli("off", "L1"), (0, {"loop": "L1", "off": True}))

    def test_a_run_ends_only_itself(self):
        old = self.cli("begin", "L1")[1]["run"]
        self.cli("end", "L1", "--run", str(old))
        current = str(self.cli("begin", "L1")[1]["run"])
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(old)}):
            code, out = self.cli("end", "L1", "--run", current)
        self.assertEqual((code, out["gate"]), (3, "GT27"))
        self.assertEqual(lease.runs("L1")[0]["state"], "running")
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": current}):
            self.assertEqual(self.cli("end", "L1", "--run", current)[0], 0)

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

    def test_a_begun_run_belongs_to_the_session_that_ran_the_command(self):
        run = self.cli("begin", "L1")[1]["run"]
        self.assertEqual((lease.held_by("owner"), lease.held_by("other")), ((run, False), (None, False)))
        self.cli("end", "L1", "--run", str(run))
        self.assertEqual(lease.held_by("owner"), (None, False))

    def test_begin_takes_no_turn_when_it_cannot_tell_the_session(self):
        for value in (None, ""):
            with self.subTest(value=value):
                os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
                os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
                if value is not None:
                    os.environ["CLAUDE_CODE_SESSION_ID"] = value
                code, out = self.cli("begin", "L1")
                self.assertEqual((code, "CLAUDE_CODE_SESSION_ID" in out["error"], lease.runs("L1")), (1, True, []))

    def test_begin_accepts_antigravity_conversation_id(self):
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "agy-conv-1"
        code, begun = self.cli("begin", "L1")
        self.assertEqual((code, lease.held_by("agy-conv-1")), (0, (begun["run"], False)))
        self.cli("end", "L1", "--run", str(begun["run"]))

    def test_an_unattended_run_belongs_to_no_session(self):
        self.at("17:00")
        self.behave("silent")
        self.cli("run", "L1")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(list(self.home.glob("sessions/*")), [])

    def test_a_session_takes_the_turn_and_gives_it_back(self):
        code, begun = self.cli("begin", "L1")
        self.assertEqual((code, begun["loop"]), (0, "L1"))
        self.assertEqual(begun["reads"], l1.reads(l1_cmd.clock.now()))
        self.assertEqual(self.cli("begin", "L1")[0], 3)
        self.assertEqual(harness.batches(begun["run"]), [])
        code, ended = self.cli("end", "L1", "--run", str(begun["run"]))
        self.assertEqual((code, ended["state"]), (0, "succeeded"))
        self.assertEqual(self.cli("begin", "L1")[0], 0)

    def test_a_session_about_a_later_day_reads_that_day(self):
        code, begun = self.cli("begin", "L1", "--date", "2027-01-20")
        self.assertEqual((code, begun["reads"][0]["input"]["endTime"]), (0, "2027-01-21T00:00:00+09:00"))
        self.read_calendar(begun, calendar_answer(("k", "Kite", "2027-01-20")))
        code, out = self.tick(begun, "--date", "2027-01-20")
        self.assertEqual((code, [row["title"] for row in out.get("triage", [])]), (0, ["Kite"]))

    def test_a_long_invitation_does_not_hide_that_a_day_was_not_read(self):
        begun = self.cli("begin", "L1")[1]
        answer = calendar_answer(("k", "Kite", "2027-01-13"))
        answer["events"][0]["description"] = "x" * (harness.MAX_BODY + 1)
        self.read_calendar(begun, answer)
        code, out = self.tick(begun, "--date", "2027-01-20")
        self.assertEqual((code, out["missing_sources"]), (1, ["calendar"]))
        self.assertFalse((self.home / "briefs" / "2027-01-20").exists())
        self.assertEqual(self.tick(begun, "--date", "2027-01-13")[0], 0)

    def test_a_session_can_give_up(self):
        begun = self.cli("begin", "L1")[1]
        self.assertEqual(self.cli("end", "L1", "--run", str(begun["run"]), "--failed")[1]["state"], "failed")

    def test_a_number_that_the_stage_already_used_gives_the_turn_back(self):
        harness.begin(1, l1_cmd.clock.parse(TUESDAY + "09:30:00+09:00"))
        harness.end(1)
        self.assertEqual(self.cli("begin", "L1")[0], 3)
        self.assertEqual((self.cli("begin", "L1")[1]["run"], lease.runs("L1")[1]["state"]), (2, "failed"))

    def test_the_procedure_names_the_command_that_frees_a_session_past_the_deadline(self):
        text = PROCEDURE.read_text(encoding="utf-8")
        [command] = re.findall(r"`deskstack (loops end L1 --run N[^`]*)`", text)
        run = self.cli("begin", "L1")[1]["run"]
        self.at("13:00")
        self.assertEqual(lease.held_by("owner"), (run, False))
        self.assertEqual(self.cli(*command.replace("N", str(run)).split()[1:])[0], 0)
        self.assertEqual(lease.held_by("owner"), (None, False))

    def test_the_procedure_covers_each_exit_code_of_begin_without_a_turn(self):
        step = PROCEDURE.read_text(encoding="utf-8").split("\n2. ")[1].split("\n3. ")[0]
        self.cli("begin", "L1")
        taken = self.cli("begin", "L1")[0]
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        for code in (taken, self.cli("begin", "L1")[0]):
            self.assertIn(f"exits {code}", step)

    def test_only_the_current_run_can_be_ended(self):
        old = self.cli("begin", "L1")[1]["run"]
        self.cli("end", "L1", "--run", str(old), "--failed")
        new = self.cli("begin", "L1")[1]["run"]
        self.assertEqual(self.cli("end", "L1", "--run", str(old))[0], 3)
        self.assertEqual([(r["run"], r["state"]) for r in lease.runs("L1")], [(new, "running"), (old, "failed")])


class FlushAfterRunTest(LoopsCase):
    """GT25 when a session opens and no run is open: the last finished read is what is known (LC-1)."""

    def setUp(self):
        super().setUp()
        self.at("17:00")
        self.assertEqual(self.cli("run", "L1")[0], 0)  # queues the meeting of 13 January, 10:00

    def read_again(self, answer, mode="works"):
        (self.fake / "calendar.json").write_text(json.dumps(answer))
        self.behave(mode)
        self.at("17:30")
        self.cli("run", "L1")

    def flush(self, moment):
        self.state.at(moment + ":00+09:00")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(digest_cmd.main(["flush"]), 0)
        return json.loads(out.getvalue())

    @staticmethod
    def meeting():
        return notices.store.read_all("queue")[0]["recheck"]["ref"]

    def test_a_meeting_that_is_still_planned_is_told_with_the_time_of_the_read(self):
        out = self.flush("2027-01-12T17:10")
        self.assertEqual(out["lines"][1:], ["明日 10:00 Kite 公開判断: 読むだけ（新しい会議）（17:00 に読んだ予定）"])
        self.assertEqual(out["unchecked"], [])

    def test_the_time_of_a_read_on_another_day_has_its_date(self):
        self.assertIn("（01/12 17:00 に読んだ予定）", self.flush("2027-01-13T08:00")["lines"][1])

    def test_a_meeting_that_has_started_is_not_told(self):
        out = self.flush("2027-01-13T10:00")
        self.assertEqual((out["lines"], [d["reason"] for d in out["dropped"]]), ([], ["resolved"]))

    def test_a_meeting_that_is_gone_from_the_last_read_is_not_told(self):
        self.read_again(calendar_answer())
        out = self.flush("2027-01-12T17:40")
        self.assertEqual((out["lines"], [d["reason"] for d in out["dropped"]]), ([], ["resolved"]))

    def test_a_meeting_that_the_last_read_shows_as_cancelled_is_not_told(self):
        answer = calendar_answer(("e1", "Kite 公開判断", "2027-01-13"))
        answer["events"][0]["status"] = "cancelled"
        self.read_again(answer)
        out = self.flush("2027-01-12T17:40")
        self.assertEqual((out["lines"], [d["reason"] for d in out["dropped"]]), ([], ["resolved"]))

    def test_a_failed_read_does_not_hide_the_one_before(self):
        self.read_again(calendar_answer(), mode="unreadable")
        self.assertIn("（17:00 に読んだ予定）", self.flush("2027-01-12T17:40")["lines"][1])

    def test_a_page_that_cannot_be_read_does_not_hide_the_notices(self):
        self.read_again(calendar_answer(("e1", "Kite 公開判断", "2027-01-13")))
        newest = max((self.home / "stage" / "runs").iterdir(), key=lambda p: int(p.name))
        [page] = [p for p in newest.glob("pages/*.json") if json.loads(p.read_text())["records"]]
        for number, broken in enumerate(("{", "{}", "[]", None)):
            with self.subTest(broken=broken):
                if broken is None:  # a folder in its place: reading it is an OSError
                    page.rename(page.with_suffix(".old"))
                    page.mkdir()
                else:
                    page.write_text(broken)
                notices.enqueue("L1", f"l1:broken-{number}", notices.state_hash(number), "evening", "会議",
                                {"kind": "event_upcoming", "ref": self.meeting()})
                self.assertIn("会議（17:00 に読んだ予定）", self.flush("2027-01-12T17:40")["lines"])

    def test_the_time_is_that_of_the_read_that_held_the_meeting(self):
        self.at("17:20")
        begun = self.cli("begin", "L1")[1]
        self.read_calendar(begun, calendar_answer(("e1", "Kite 公開判断", "2027-01-13")))
        self.at("17:25")
        later = {"startTime": "2027-01-20T00:00:00+09:00", "endTime": "2027-01-21T00:00:00+09:00"}
        self.read_calendar({**begun, "reads": [{**begun["reads"][0], "input": later}]}, calendar_answer())
        self.cli("end", "L1", "--run", str(begun["run"]))
        self.assertIn("（17:20 に読んだ予定）", self.flush("2027-01-12T17:40")["lines"][1])

    def test_a_move_that_no_run_told_is_not_shown_as_checked(self):
        self.read_again(calendar_answer(("e1", "Kite 公開判断", "2027-01-13"), hour=15), mode="crashes_late")
        out = self.flush("2027-01-12T17:40")
        self.assertEqual((len(out["shown"]), out["unchecked"]), (1, out["shown"]))
        self.assertIn("（今の状態は未確認）", out["lines"][1])


def weekly(*days, texts=(), **kw):
    """Meetings of one series, a day each, with the invitation text of `texts` in the same order."""
    answer = calendar_answer(*((f"k{day}", "Kite 定例", day) for day in days), **kw)
    for at, row in enumerate(answer["events"]):
        row.update(recurringEventId="kite", description=texts[at] if texts else "進み具合")
    return answer


class PastDaysTest(LoopsCase):
    """One event that may not be read hides its day. The run goes on without that day, unless it has to know it."""

    LINE = "L1: 予定を読めなかった日があります: {}。その日より前の回とは比べていません"

    def setUp(self):
        super().setUp()
        self.at("17:00")
        (self.fake / "calendar.json").write_text(json.dumps(weekly("2027-01-06", "2027-01-13")))

    def block(self, how="fails", *days):
        (self.fake / "blocked.json").write_text(json.dumps({day: how for day in days}))

    def run_loop(self, moment="17:00"):
        self.at(moment)
        code, out = self.cli("run", "L1")
        self.assertEqual((code, out["ran"][0]["state"]), (0, "succeeded"))
        doc = self.document("2027-01-13")
        return doc["missing_days"], [(row["class"], row["why"]) for row in doc["triage"]]

    @staticmethod
    def lines():
        return [q["line"] for q in notices.store.read_all("queue") if "line" in q]

    def test_with_every_day_read_nothing_is_missing(self):
        self.assertEqual(self.run_loop(), ([], [("no_brief", "unchanged_recurring")]))
        self.assertEqual(self.lines(), [])

    def test_a_missing_day_after_the_earlier_meeting_leaves_the_comparison_open(self):
        for how in ("fails", "silent"):
            with self.subTest(how):
                self.block(how, "2027-01-08")
                self.assertEqual(self.run_loop(), (["2027-01-08"], [("read_only", "unknown")]))
        self.assertEqual(self.lines(), ["明日 10:00 Kite 定例: 読むだけ（前回と比べられない）", self.LINE.format("01/08")])

    def test_a_missing_day_that_may_hold_the_earlier_meeting_leaves_the_comparison_open(self):
        self.block("silent", "2027-01-06")
        self.assertEqual(self.run_loop(), (["2027-01-06"], [("read_only", "unknown")]))

    def test_a_missing_day_before_the_earlier_meeting_changes_no_comparison(self):
        self.block("fails", "2027-01-05")
        self.assertEqual(self.run_loop(), (["2027-01-05"], [("no_brief", "unchanged_recurring")]))
        self.assertEqual(self.lines(), [self.LINE.format("01/05")])

    def test_a_day_that_the_run_needs_may_not_be_missing(self):
        for day in ("2027-01-12", "2027-01-13"):
            for how in ("fails", "silent"):
                with self.subTest(day=day, how=how):
                    self.block(how, day)
                    code, out = self.cli("run", "L1")
                    self.assertEqual((code, out["ran"][0]["reason"]), (1, "no_result"))
        self.assertEqual((self.lines(), (self.home / "briefs" / "2027-01-13").exists()), ([], False))

    def test_the_owner_hears_once_of_each_set_of_missing_days(self):
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer()))
        shown = []
        for moment, days in (("17:00", ["2027-01-04", "2027-01-08"]), ("17:10", ["2027-01-04", "2027-01-08"]),
                             ("17:20", ["2027-01-08"]), ("17:30", ["2027-01-04", "2027-01-08"]), ("17:40", [])):
            self.block("fails", *days)
            self.run_loop(moment)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(digest_cmd.main(["flush"]), 0)
            shown += json.loads(out.getvalue())["lines"][1:]
        self.assertEqual(shown, [self.LINE.format("01/04、01/08"), self.LINE.format("01/08")])

    def test_a_session_with_the_owner_is_told_too(self):
        begun = self.cli("begin", "L1")[1]
        self.read_calendar(begun, calendar_answer())  # only the read that the run needs
        code, out = self.tick(begun)
        self.assertEqual((code, len(out["missing_days"])), (0, 14))
        told = io.StringIO()
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(begun["run"])}), contextlib.redirect_stdout(told):
            self.assertEqual(l1_cmd.main(["notify"]), 0)
        [notice] = json.loads(told.getvalue())["notices"]
        self.assertIn("12/29、12/30", notice["line"])
        self.assertEqual(self.tick(begun)[1]["planned_notices"], [])

    def test_a_flush_does_not_compare_over_a_missing_day_either(self):
        (self.fake / "calendar.json").write_text(json.dumps(weekly("2027-01-06", "2027-01-13", texts=("a", "b"))))
        self.block("fails", "2027-01-08")
        self.run_loop()
        self.at("17:20")
        begun = self.cli("begin", "L1")[1]
        moved = weekly("2027-01-13", texts="b", hour=15)
        moved["events"] += weekly("2027-01-06", texts="a")["events"]
        self.read_calendar(begun, moved)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(begun["run"])}), contextlib.redirect_stdout(out):
            self.assertEqual(digest_cmd.main(["flush"]), 0)
        self.assertIn("明日 15:00 Kite 定例: 読むだけ（前回と比べられない）", json.loads(out.getvalue())["lines"])


class ReadsTest(LoopsCase):
    """The reads that the sessions are told to do are enough for the harness connector to call them complete."""

    def test_the_reads_cover_what_the_tick_asks(self):
        self.state.at("2027-01-15T17:00:00+09:00")  # Friday: the next working day is Monday
        needed, *past = [r["input"] for r in l1.reads(l1_cmd.clock.now()) if r["tool"].endswith("__list_events")]
        self.assertEqual(needed, {"startTime": "2027-01-15T00:00:00+09:00", "endTime": "2027-01-19T00:00:00+09:00"})
        self.assertEqual(sorted((r["startTime"][:10], r["endTime"][:10]) for r in past),
                         [(f"2027-01-{day:02d}", f"2027-01-{day + 1:02d}") for day in range(1, 15)])
        (self.fake / "calendar.json").write_text(json.dumps(calendar_answer(("e1", "Kite 公開判断", "2027-01-18"))))
        code, out = self.cli("run", "L1")
        self.assertEqual((code, out["ran"][0]["state"]), (0, "succeeded"))
        self.assertEqual(len(self.document("2027-01-18")["triage"]), 1)
        self.assertEqual([q["recheck"]["kind"] for q in notices.pending()], ["event_upcoming"])
        self.assertEqual(len(ledger.list_items(kind="decision_pending")), 1)


if __name__ == "__main__":
    unittest.main()

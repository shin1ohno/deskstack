"""The one timer that runs the loops: who may register it, what it starts, and how the owner sees that it stopped."""

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.a import HomeTestCase, fake_os
from deskstack import board, clock, cos_reader, envprobe, outbound, scheduler
from deskstack.commands import loops as loops_cmd
from deskstack.commands import setup as setup_cmd
from deskstack.loops import lease

L1 = {"loop": "L1", "requires_any": [], "requires_all": ["calendar"], "interval_minutes": 30,
      "schedule": {"every_minutes": 30}, "implemented": True}
L4 = {"loop": "L4", "requires_any": [], "requires_all": [], "interval_minutes": 60, "implemented": True}
CHAT_ONLY = {"loop": "L3", "requires_any": ["chat"], "requires_all": [], "interval_minutes": 30, "implemented": True}


class SchedulerCase(HomeTestCase):
    PLATFORM = "linux"
    ROWS = [L1]

    def setUp(self):
        super().setUp()
        self.os = fake_os.replace_for(self, self.PLATFORM)
        self.user, self.claude, self.units = self.os.user, self.os.claude, self.os.folder
        patch = mock.patch.object(envprobe, "loops_config", lambda: {"loops": self.ROWS})
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("DESKSTACK_RUN", "DESKSTACK_SOURCES"):
            os.environ.pop(name, None)
        self.configure(connector="harness")

    def configure(self, **config):
        (Path(self.home) / "config.json").write_text(json.dumps(config))

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = setup_cmd.main(list(argv))
        return code, json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

    def approve(self):
        self.assertEqual(self.cli("ask")[0], 0)
        self.assertEqual(self.cli("approve", "--source-ref", "session:setup")[0], 0)

    def registered(self):
        self.approve()
        code, out = self.cli("register")
        self.assertEqual(code, 0, out)
        return out

    def unit_files(self):
        return sorted(p.name for p in self.units.iterdir()) if self.units.exists() else []


class RegisterTest(SchedulerCase):
    def test_nothing_is_registered_before_the_approval(self):  # GT16
        self.cli("ask")
        code, message = self.cli("register")
        self.assertEqual((code, self.os.changes, self.unit_files()), (3, 0, []))
        self.assertIn("GT16", message)

    def test_registering_twice_leaves_one_timer(self):
        self.registered()
        files = self.unit_files()
        self.assertEqual(self.cli("register")[0], 0)
        self.assertEqual((len(self.os.active), self.unit_files()), (1, files))

    def test_registering_again_takes_over_a_program_that_moved(self):
        self.registered()
        moved = self.user / "new place"
        moved.mkdir()
        self.claude.rename(moved / "claude")
        os.environ["PATH"] = f"{moved}:/usr/bin:/bin"
        self.assertEqual(self.cli("register")[0], 0)
        self.assertEqual(len(self.os.active), 1)
        self.assertEqual(self.started_with()[1]["PATH"].split(":")[0], str(moved))

    def test_another_pc_that_shares_the_state_is_refused_and_keeps_its_hands_off(self):
        self.registered()
        self.os.pc, self.os.machine = "pc-two", "machine-two"
        before = self.os.changes
        for action in ("register", "unregister"):
            code, message = self.cli(action)
            self.assertEqual((code, self.os.changes), (3, before))
            self.assertIn("pc-one", message)

    def test_a_pc_that_is_gone_can_be_replaced(self):
        self.registered()
        self.os.pc, self.os.machine = "pc-two", "machine-two"
        self.assertEqual(self.cli("register", "--take-over")[0], 0)
        self.assertEqual(self.cli("unregister")[0], 0)

    def test_a_pc_with_a_new_name_is_the_same_pc(self):
        self.registered()
        self.os.pc = "renamed"
        self.assertEqual((self.cli("register")[0], len(self.os.active)), (0, 1))
        self.assertEqual((self.cli("unregister")[0], len(self.os.active)), (0, 0))

    def test_a_state_directory_with_unusual_signs_is_recognised_again(self):
        home = Path(self.home) / 'state 5% of "a\\b"'
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"connector": "harness"}))
        with mock.patch.dict(os.environ, {"DESKSTACK_HOME": str(home)}):
            self.registered()
            self.assertEqual((self.cli("register")[0], len(self.os.active)), (0, 1))
            self.assertEqual((self.cli("unregister")[0], len(self.os.active)), (0, 0))

    def test_the_timer_of_another_state_directory_is_left_alone(self):
        self.registered()
        active, before = dict(self.os.active), self.os.changes
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "config.json").write_text(json.dumps({"connector": "harness"}))
            with mock.patch.dict(os.environ, {"DESKSTACK_HOME": other}):
                self.approve()
                for action in ("register", "unregister"):
                    code, message = self.cli(action)
                    self.assertEqual((code, self.os.active, self.os.changes), (3, active, before))
                    self.assertIn(self.home, message)
                self.assertEqual(self.cli("decline", "--source-ref", "session:no")[0], 0)
        self.assertEqual((self.os.active, self.os.changes), (active, before))

    def test_the_owner_is_told_that_other_pcs_cannot_be_checked(self):
        option = next(o for o in self.cli("ask")[1]["options"] if o["key"] == "A")
        self.assertIn("この PC だけ", option["label"])
        self.assertIn("ほかの PC", option["cost"])
        self.assertTrue([n for n in self.registered()["notes"] if "ほかの PC" in n])

    def test_choosing_not_to_run_takes_back_an_earlier_approval(self):
        self.registered()
        self.assertEqual(self.cli("ask")[0], 0)
        self.assertEqual(self.cli("decline", "--source-ref", "session:no")[0], 0)
        self.assertEqual((self.os.active, self.unit_files()), ({}, []))
        self.assertNotIn("approved_at", envprobe.read()["approval"])
        self.assertEqual(self.cli("register")[0], 3)
        self.approve()
        self.assertEqual(self.cli("register")[0], 0)

    def test_an_approval_from_before_this_scope_registers_nothing(self):
        env = envprobe.probe()
        envprobe.write({**env, "approval": {"asked_at": clock.stamp(), "approved_at": clock.stamp(), "loops": ["L1"],
                                            "source": {"kind": "conversation", "ref": "session:old"}}})
        self.assertEqual((self.cli("register")[0], self.os.changes), (3, 0))

    def test_the_timer_can_move_after_it_was_taken_off(self):
        self.registered()
        self.assertEqual(self.cli("unregister")[0], 0)
        self.assertEqual((self.os.active, self.unit_files()), ({}, []))
        self.os.pc, self.os.machine = "pc-two", "machine-two"
        self.assertEqual(self.cli("register")[0], 0)
        self.assertEqual(len(self.os.active), 1)

    def test_a_source_that_is_not_the_harness_is_refused(self):
        self.approve()
        self.configure(connector="fake")
        code, message = self.cli("register")
        self.assertEqual((code, self.os.changes), (1, 0))
        self.assertIn("harness", message)

    def test_a_missing_claude_is_an_error_and_not_a_dead_timer(self):
        self.approve()
        self.claude.unlink()
        with mock.patch.object(scheduler, "CLAUDE_FOLDERS", ()):
            code, message = self.cli("register")
        self.assertEqual((code, self.os.changes), (1, 0))
        self.assertIn("claude", message)

    def test_a_pc_without_a_readable_machine_id_gets_no_timer(self):
        self.approve()
        self.os.machine = ""
        code, message = self.cli("register")
        self.assertEqual((code, self.os.changes, self.unit_files()), (1, 0, []))
        self.assertIn("machine id", message)
        self.os.machine = "machine-one"
        self.assertEqual((self.cli("register")[0], len(self.os.active)), (0, 1))

    def test_an_old_loop_line_is_told(self):
        self.assertFalse([n for n in self.registered()["notes"] if "/loop" in n])
        outbound.propose("schedule_register", {"description": "ループ L1 の定期実行の登録"},
                         {"subject": "L1 を登録する", "text": "/loop 30m /secretary loop L1"}, "前の版の下書き",
                         {"kind": "conversation", "ref": "session:setup"})
        self.assertTrue([n for n in self.cli("register")[1]["notes"] if "/loop 30m /secretary loop L1" in n])

    def test_the_timer_starts_claude_by_its_path_with_nothing_but_its_own_environment(self):
        self.registered()
        command, env = self.started_with()
        self.assertTrue(all(os.path.isabs(path) for path in command[:2]))
        for moment in ("10:01", "10:30"):  # the first run puts L1 on the timetable
            subprocess.run(command, env={**env, "HOME": str(self.user), "DESKSTACK_NOW": f"2027-01-12T{moment}:00+09:00"},
                           capture_output=True, timeout=60)
        self.assertEqual((self.user / "started").read_text().splitlines(), [str(self.claude)])


class SystemdTest(RegisterTest):
    def started_with(self):
        def words(key):
            line = next(l for l in self.service().splitlines() if l.startswith(key + "="))
            # systemd replaces %h and the like, so a lone percent sign would not reach the program
            return [re.sub("%(.)", lambda match: {"%": "%"}[match.group(1)], word).replace("$$", "$")
                    for word in shlex.split(line.partition("=")[2])]
        return words("ExecStart"), dict(w.split("=", 1) for w in words("Environment"))

    def service(self):
        return next(p for p in self.units.iterdir() if p.suffix == ".service").read_text()

    def test_it_runs_every_ten_minutes_and_makes_up_for_a_missed_time(self):
        self.registered()
        timer = next(iter(self.os.active.values())).splitlines()
        self.assertIn("OnCalendar=*:0/10", timer)
        self.assertIn("Persistent=true", timer)

    def test_a_pc_that_stops_user_timers_at_logout_is_told(self):
        self.assertFalse([n for n in self.registered()["notes"] if "enable-linger" in n])
        self.os.linger = False
        self.assertTrue([n for n in self.cli("register")[1]["notes"] if "enable-linger" in n])


class LaunchdTest(RegisterTest):
    PLATFORM = "darwin"

    def started_with(self):
        agent = next(iter(self.os.active.values()))
        return agent["ProgramArguments"], agent["EnvironmentVariables"]

    def test_it_runs_every_ten_minutes_and_at_login(self):
        self.registered()
        agent = next(iter(self.os.active.values()))
        self.assertEqual(agent["StartCalendarInterval"], [{"Minute": m} for m in (0, 10, 20, 30, 40, 50)])
        self.assertTrue(agent["RunAtLoad"])


del RegisterTest  # its tests run once for each system above


class ScopeTest(SchedulerCase):
    """One approval covers every loop that is implemented and has its sources, also a later one."""

    def approved(self):
        return envprobe.read()["approval"]["loops"]

    def tick(self):
        with mock.patch.object(loops_cmd, "_session", side_effect=loops_cmd.Failed("no_result")):
            return self.cli("tick")

    def test_a_loop_that_is_implemented_later_joins(self):
        self.approve()
        self.assertEqual(self.approved(), ["L1"])
        self.ROWS = [L1, L4, CHAT_ONLY, {**L4, "loop": "L6", "implemented": False}]
        self.tick()
        self.assertEqual(self.approved(), ["L1", "L4"])  # no source for L3, and L6 is not implemented

    def test_an_approval_of_named_loops_does_not_grow(self):
        env = envprobe.probe()
        envprobe.write({**env, "approval": {"asked_at": clock.stamp(), "approved_at": clock.stamp(), "loops": ["L1"],
                                            "source": {"kind": "conversation", "ref": "session:old"}}})
        self.ROWS = [L1, L4]
        self.tick()
        self.assertEqual(self.approved(), ["L1"])

    def test_an_approval_that_came_back_after_a_no_is_taken_off_again(self):
        self.approve()
        approved = envprobe.read()
        self.cli("decline", "--source-ref", "session:no")
        envprobe.write(approved)  # as a tick that read the file before the owner said no
        self.tick()
        self.assertNotIn("approved_at", envprobe.read()["approval"])

    def test_without_an_approval_nothing_joins_and_nothing_runs(self):
        self.cli("ask")
        self.assertEqual(self.tick(), (0, {"ran": []}))
        self.assertNotIn("loops", envprobe.read()["approval"])

    def test_the_question_names_the_scope(self):
        option = next(o for o in self.cli("ask")[1]["options"] if o["key"] == "A")
        for words in ("L1", "今後増えるもの", "下書きまで"):
            self.assertIn(words, option["label"])

    def test_no_loop_to_start_is_not_an_approval(self):
        self.configure(connector="harness", sources=["mail"])
        self.cli("ask")
        self.assertEqual(self.cli("approve", "--source-ref", "session:setup")[0], 1)
        self.assertNotIn("approved_at", envprobe.read()["approval"])


class StoppedTest(SchedulerCase):
    """The board says in one line that the timer has not worked for more than 30 minutes."""

    def setUp(self):
        super().setUp()
        self.awake = 100_000.0
        patch = mock.patch("time.clock_gettime", lambda _clock: self.awake)
        patch.start()
        self.addCleanup(patch.stop)

    def later(self, day_and_time, awake_minutes):
        self.set_now(f"2027-01-{day_and_time}:00+09:00")
        self.awake += awake_minutes * 60

    def lines(self):
        built = board.build(cos_reader.read({}))
        return [line for line in board.render_markdown(built).splitlines() if "ループ" in line]

    def tick(self, code=0):
        with mock.patch.object(loops_cmd, "main", return_value=code):
            return self.cli("tick")[0]

    def test_a_timer_that_stopped_is_one_line_until_it_works_again(self):
        self.registered()
        self.later("12T10:10", 10)
        self.tick()
        self.later("12T10:40", 30)
        self.assertEqual(self.lines(), [])
        self.later("12T10:41", 1)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("10:10", self.lines()[0])
        self.tick()
        self.assertEqual(self.lines(), [])

    def failing_ticks(self, count):
        with mock.patch.object(loops_cmd, "_session", side_effect=loops_cmd.Failed("no_result")) as session:
            for _ in range(count):
                self.set_now(clock.stamp(clock.now() + timedelta(minutes=10)))
                self.awake += 600
                self.cli("tick")
        return session.call_count

    def test_a_loop_that_keeps_failing_is_told_although_the_timer_runs(self):
        self.registered()
        self.assertGreater(self.failing_ticks(12), 1)
        [line] = self.lines()
        self.assertIn("L1", line)

    def test_a_loop_that_is_off_or_that_works_again_is_not_told(self):
        self.registered()
        self.failing_ticks(12)
        with contextlib.redirect_stdout(io.StringIO()):
            loops_cmd.main(["off", "L1"])
        self.cli("tick")
        self.assertEqual(self.lines(), [])
        self.later("12T12:05", 5)
        with contextlib.redirect_stdout(io.StringIO()):
            loops_cmd.main(["on", "L1"])
        self.later("12T13:00", 60)
        self.tick()  # the failures from before `on` do not count
        self.assertEqual(self.lines(), [])

    def test_a_run_that_was_cut_off_is_not_a_success(self):
        self.registered()
        self.cli("tick")
        lease.acquire("L1", 15)  # nobody ends it
        for _ in range(5):
            self.set_now(clock.stamp(clock.now() + timedelta(minutes=10)))
            self.awake += 600
            with mock.patch.object(loops_cmd, "main", return_value=0):
                self.cli("tick")
        self.assertEqual(len(self.lines()), 1)

    def hand_run(self, state=None):
        """A run that the owner starts. Without `state` nobody ends it."""
        run = lease.acquire("L1", 60)
        if state:
            lease.finish("L1", run["run"], state)

    def assert_quiet_until_the_timer_stops(self, repair):
        """After `repair` of a failing loop nothing is wrong, until the timer itself stops at 12:00."""
        self.registered()
        self.failing_ticks(12)
        self.assertIn("L1", self.lines()[0])
        repair()
        self.assertEqual(self.lines(), [])
        self.later("12T12:31", 31)
        [line] = self.lines()
        self.assertIn("12:00", line)
        self.assertIn("deskstack setup register", line)

    def test_a_loop_that_the_owner_just_repaired_is_not_a_stopped_timer(self):
        self.assert_quiet_until_the_timer_stops(lambda: self.hand_run("succeeded"))

    def test_a_loop_that_the_owner_just_switched_off_is_not_a_stopped_timer(self):
        self.assert_quiet_until_the_timer_stops(lambda: lease.switch("L1", off=True))

    def test_another_try_in_progress_is_not_a_stopped_timer(self):
        self.assert_quiet_until_the_timer_stops(self.hand_run)

    def evening(self, abandoned_at):
        """L1 succeeds at 18:30, and later the owner starts a run that nobody ends."""
        self.registered()
        lease.join("L1")
        self.later("12T18:30", 510)
        self.hand_run("succeeded")
        self.tick()
        self.later(f"12T{abandoned_at}", 20)
        self.hand_run()
        self.later("13T08:50", 840)
        self.tick()
        self.later("13T09:05", 15)

    def test_an_abandoned_run_after_a_success_is_not_told_the_next_morning(self):
        self.evening("18:50")
        self.assertEqual(self.lines(), [])
        self.failing_ticks(2)  # but the run of 09:00 has to succeed
        self.assertIn("L1", self.lines()[0])

    def test_a_success_before_the_owners_own_batch_time_does_not_cover_it(self):
        self.configure(connector="harness", l1={"batch_at": "18:45"})
        self.evening("18:50")
        [line] = self.lines()
        self.assertIn("L1", line)

    def test_a_loop_with_a_schedule_that_cannot_be_followed_is_named(self):
        self.ROWS = [{**L1, "schedule": {"after_event": "meeting_end"}}]
        self.registered()
        self.failing_ticks(4)
        [line] = self.lines()
        self.assertIn("L1", line)

    def test_a_run_in_progress_is_not_a_failure(self):
        self.registered()
        self.cli("tick")
        self.assertTrue(lease.acquire("L1", 15))
        self.later("12T10:10", 10)
        with mock.patch.object(loops_cmd, "main", return_value=0):
            self.cli("tick")
        self.later("12T10:35", 25)
        self.assertEqual(self.lines(), [])

    def test_a_timer_of_an_older_installation_is_told(self):
        self.registered()
        with mock.patch.object(scheduler, "REPO_ROOT", Path("/opt/deskstack/newer")):
            [line] = self.lines()
            self.assertIn("deskstack setup register", line)
            self.assertEqual(self.cli("register")[0], 0)
            self.assertEqual(self.lines(), [])

    def test_the_time_awake_means_the_same_in_every_process(self):
        # Before Python 3.10, time.monotonic starts at zero in each process on a Mac. So it does here.
        script = """if True:
            import sys, time
            sys.path.insert(0, sys.argv[1])
            real, start, later = time.clock_gettime, time.monotonic(), float(sys.argv[2])
            monotonic = time.monotonic
            time.monotonic = lambda: monotonic() - start
            time.clock_gettime = lambda which: real(which) + later
            from deskstack import clock, scheduler
            if later:
                print(scheduler.silent_since(clock.now()))
            else:
                scheduler.beat()
            """
        self.registered()
        for later, moment in ((0, "10:00"), (3600, "11:00")):
            done = subprocess.run([sys.executable, "-c", script, str(REPO_ROOT / "lib"), str(later)], text=True,
                                  capture_output=True, env={**os.environ, "DESKSTACK_NOW": f"2027-01-12T{moment}:00+09:00"})
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "2027-01-12 10:00:00+09:00")

    def test_on_a_mac_the_clock_leaves_out_sleep(self):
        with mock.patch("time.CLOCK_UPTIME_RAW", 8, create=True), \
                mock.patch("time.clock_gettime", {8: self.awake}.__getitem__):
            self.registered()

    def test_a_failed_run_is_not_a_success(self):
        self.registered()
        self.later("12T10:31", 31)
        self.assertEqual(self.tick(code=1), 1)
        self.assertEqual(len(self.lines()), 1)

    def test_a_laptop_that_slept_gets_time_to_catch_up(self):
        self.registered()
        self.later("13T09:30", 5)
        self.assertEqual(self.lines(), [])
        self.later("13T10:00", 30)
        self.assertEqual(len(self.lines()), 1)

    def test_after_a_restart_only_the_time_since_then_counts(self):
        self.registered()
        self.awake = 0.0
        self.later("12T11:00", 5)
        self.assertEqual(self.lines(), [])
        self.later("12T11:30", 30)
        self.assertEqual(len(self.lines()), 1)

    def test_nothing_is_said_outside_working_hours_or_without_a_timer(self):
        self.later("12T12:00", 120)
        self.assertEqual(self.lines(), [])
        self.registered()
        for moment in ("12T20:00", "16T11:00"):  # an evening and a Saturday
            self.later(moment, 480)
            self.assertEqual(self.lines(), [], moment)

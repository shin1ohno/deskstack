"""One run of a loop at a time, and no write from a run that lost its turn (gate GT27)."""

import json
import multiprocessing
import os
import signal
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.b.data import StateDir
from deskstack import clock, contracts, store
from deskstack.loops import lease

FORK = multiprocessing.get_context("fork")
WAIT = 30  # seconds before a stuck process fails the test


def start_together(barrier, results, loop):
    """Child process: ask for the loop at the same moment as the others."""
    barrier.wait(timeout=WAIT)
    try:
        results.put((loop, lease.acquire(loop, 15)["run"]))
    except lease.Refused:
        results.put((loop, None))


def start_and_hang(results):
    """Child process: start a run and never end it."""
    results.put(lease.acquire("L1", 15)["run"])
    signal.pause()


def write_slowly(entered, leave, results):
    """Child process: hold a write of the current run open until told to go on."""
    with lease.writing("L1"):
        entered.set()
        leave.wait(timeout=WAIT)
        results.put("written")


def as_run(number):
    return mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(number)})


class LeaseTest(unittest.TestCase):
    def test_a_run_file_that_a_crash_left_unreadable_counts_as_an_expired_run(self):
        for damage in (b"", b"\0" * 40, b"{}"):
            with self.subTest(damage=damage):
                number = lease.acquire("L1", 15)["run"]
                (self.home / "runs" / "L1" / f"{number}.json").write_bytes(damage)
                self.assertEqual([(r["run"], r["state"]) for r in lease.runs("L1")][:1], [(number, "expired")])
                with as_run(number):
                    self.assert_refused()
                following = lease.acquire("L1", 15)["run"]
                self.assertGreater(following, number)
                lease.finish("L1", following, "failed")

    def test_an_unreadable_counter_still_gives_a_higher_number(self):
        number = lease.acquire("L1", 15)["run"]
        lease.finish("L1", number, "failed")
        (self.home / "runs" / "counter").write_bytes(b"")
        self.assertEqual(lease.acquire("L4", 15)["run"], number + 1)

    def test_every_file_reaches_the_disk_before_it_takes_its_name(self):
        synced, unsynced, sync, replace = set(), [], os.fsync, os.replace

        def note_sync(fd):
            synced.add(os.fstat(fd).st_ino)
            sync(fd)

        def check_replace(source, target):
            if os.stat(source).st_ino not in synced:
                unsynced.append(Path(target).name)
            replace(source, target)

        with mock.patch.object(os, "fsync", note_sync), mock.patch.object(os, "replace", check_replace):
            lease.acquire("L1", 15)
        self.assertTrue(synced)
        self.assertEqual(unsynced, [])

    def setUp(self):
        self.state = StateDir("2027-01-12T10:00:00+09:00")
        self.home = Path(self.state.__enter__())
        self.addCleanup(self.state.__exit__, None, None, None)
        clear = mock.patch.dict(os.environ)
        clear.start()
        self.addCleanup(clear.stop)
        os.environ.pop("DESKSTACK_RUN", None)

    def assert_refused(self, loop="L1", **kwargs):
        with self.assertRaises(lease.Refused) as caught:
            with lease.writing(loop, **kwargs):
                self.fail("the write went ahead")
        return caught.exception

    def test_ten_starts_of_one_loop_give_one_run_and_leave_another_loop_free(self):
        barrier, results = FORK.Barrier(11), FORK.Queue()
        children = [FORK.Process(target=start_together, args=(barrier, results, loop))
                    for loop in ["L1"] * 10 + ["L4"]]
        for child in children:
            child.start()
        got = [results.get(timeout=WAIT) for _ in children]
        for child in children:
            child.join(timeout=WAIT)
        started = [(loop, run) for loop, run in got if run is not None]
        self.assertEqual(sorted(loop for loop, _ in started), ["L1", "L4"])
        self.assertEqual({run for _, run in started}, {1, 2})

    def test_a_run_that_was_killed_gives_way_after_its_deadline(self):
        results = FORK.Queue()
        child = FORK.Process(target=start_and_hang, args=(results,))
        child.start()
        first = results.get(timeout=WAIT)
        os.kill(child.pid, signal.SIGKILL)
        child.join(timeout=WAIT)
        self.state.at("2027-01-12T10:14:59+09:00")
        with self.assertRaises(lease.Refused):
            lease.acquire("L1", 15)
        self.state.at("2027-01-12T10:15:00+09:00")
        second = lease.acquire("L1", 15)["run"]
        self.assertGreater(second, first)
        self.assertEqual({r["run"]: r["state"] for r in lease.runs("L1")}, {first: "expired", second: "running"})
        with as_run(first):
            self.assert_refused()
        with as_run(second), lease.writing("L1") as held:
            self.assertEqual(held.run, second)

    def test_a_write_after_the_deadline_is_refused_even_when_nobody_took_over(self):
        run = lease.acquire("L1", 15)["run"]
        with as_run(run):
            with lease.writing("L1"):
                pass
            self.state.at("2027-01-12T10:15:00+09:00")
            self.assert_refused()

    def test_a_new_run_waits_for_a_write_that_is_under_way(self):
        run = lease.acquire("L1", 15)["run"]
        entered, leave, results = FORK.Event(), FORK.Event(), FORK.Queue()
        with as_run(run):
            writer = FORK.Process(target=write_slowly, args=(entered, leave, results))
            writer.start()
        self.assertTrue(entered.wait(timeout=WAIT))
        self.state.at("2027-01-12T10:20:00+09:00")  # past the deadline while the write is open
        starter = FORK.Process(target=start_together, args=(FORK.Barrier(1), results, "L1"))
        starter.start()
        time.sleep(0.3)
        self.assertTrue(results.empty(), "a new run started in the middle of a write")
        leave.set()
        self.assertEqual([results.get(timeout=WAIT) for _ in range(2)], ["written", ("L1", run + 1)])
        writer.join(timeout=WAIT)
        starter.join(timeout=WAIT)

    def test_a_number_of_another_loop_does_not_open_this_one(self):
        lease.acquire("L1", 15)
        other = lease.acquire("L4", 15)["run"]
        with as_run(other):
            self.assert_refused("L1")
            with lease.writing(None) as held:  # a command of no single loop accepts any current run
                self.assertEqual(held.run, other)

    def test_a_number_that_was_never_given_is_refused(self):
        for value in ("7", "0", "-1", "one"):
            with self.subTest(value=value), as_run(value):
                self.assert_refused("L1")
                self.assert_refused(None)

    def test_a_step_without_a_number_waits_its_turn_and_the_owners_answer_does_not(self):
        with lease.writing("L1") as held:
            self.assertIsNone(held.run)
        run = lease.acquire("L1", 15)["run"]
        self.assert_refused("L1")
        with lease.writing("L1", step=False):
            pass
        lease.finish("L1", run, "succeeded")
        with lease.writing("L1"):
            pass

    def test_an_ended_run_writes_nothing_more_and_keeps_its_result(self):
        run = lease.acquire("L1", 15)["run"]
        with as_run(run):
            with lease.writing("L1") as held:
                held.succeed()
            self.assert_refused()
        self.assertEqual(lease.finish("L1", run, "failed")["state"], "succeeded")
        self.assertEqual(lease.runs("L1")[0]["state"], "succeeded")

    def test_a_run_past_its_deadline_cannot_succeed(self):
        run = lease.acquire("L1", 15)["run"]
        self.state.at("2027-01-12T10:15:00+09:00")
        self.assertEqual(lease.finish("L1", run, "succeeded")["state"], "failed")

    def test_the_condition_is_checked_again_under_the_lock(self):
        self.assertIsNone(lease.acquire("L1", 15, wanted=lambda: False))
        self.assertEqual(lease.runs("L1"), [])

    def test_numbers_only_grow_and_old_runs_are_cleared_except_the_last_success(self):
        numbers = []
        for i in range(lease.KEEP + 5):
            numbers.append(lease.acquire("L1", 15)["run"])
            lease.finish("L1", numbers[-1], "succeeded" if i == 0 else "failed")
        self.assertEqual(numbers, sorted(set(numbers)))
        kept = lease.runs("L1")
        self.assertLessEqual(len(kept), lease.KEEP + 1)
        self.assertEqual(kept[0]["run"], numbers[-1])
        self.assertEqual([r["run"] for r in kept if r["state"] == "succeeded"], numbers[:1])

    def test_a_lost_counter_does_not_reuse_a_number(self):
        first = lease.acquire("L1", 15)["run"]
        (store.home() / "runs" / "counter").unlink()
        self.assertGreater(lease.acquire("L4", 15)["run"], first)

    def test_files_are_private_and_follow_the_contract(self):
        old = os.umask(0)
        try:
            lease.acquire("L1", 15)
        finally:
            os.umask(old)
        modes = {p.relative_to(self.home).as_posix(): stat.S_IMODE(p.stat().st_mode)
                 for p in (self.home / "runs").rglob("*")}
        self.assertTrue(modes)
        for name, mode in modes.items():
            self.assertEqual(mode, 0o700 if (self.home / name).is_dir() else 0o600, name)
        doc = json.loads((self.home / "runs" / "L1" / "1.json").read_text())
        self.assertEqual(contracts.validate(doc, contracts.load_schema("run")), [])
        self.assertEqual(clock.parse(doc["expires_at"]), clock.parse("2027-01-12T10:15:00+09:00"))


class TimetableMembershipTest(unittest.TestCase):
    def test_a_loop_joins_once_and_joins_again_after_it_was_off(self):
        with StateDir("2027-01-12T10:00:00+09:00") as _, mock.patch.dict(os.environ):
            os.environ.pop("DESKSTACK_RUN", None)
            self.assertIsNone(lease.member("L1").since)
            lease.join("L1")
            joined = lease.member("L1").since
            os.environ["DESKSTACK_NOW"] = "2027-01-12T11:00:00+09:00"
            lease.join("L1")
            self.assertEqual(lease.member("L1"), lease.Member(joined, False))
            lease.switch("L1", off=True)
            lease.join("L1")
            self.assertTrue(lease.member("L1").off)
            lease.switch("L1", off=False)
            self.assertEqual(lease.member("L1"), lease.Member(clock.parse("2027-01-12T11:00:00+09:00"), False))

    def test_a_run_that_was_replaced_cannot_switch_the_loop(self):
        for off in (True, False):
            with self.subTest(off=off), StateDir("2027-01-12T10:00:00+09:00") as home, mock.patch.dict(os.environ):
                os.environ.pop("DESKSTACK_RUN", None)
                lease.switch("L1", off=not off)
                old = lease.acquire("L1", 15)["run"]
                lease.finish("L1", old, "failed")
                current = lease.acquire("L1", 15)
                timetable = (Path(home) / "runs" / "L1" / "timetable.json").read_bytes()
                with as_run(old), self.assertRaises(lease.Refused):
                    lease.switch("L1", off=off)
                self.assertEqual(lease.runs("L1")[0], current)
                self.assertEqual((Path(home) / "runs" / "L1" / "timetable.json").read_bytes(), timetable)

    def test_the_current_run_can_switch_its_loop_off(self):
        with StateDir("2027-01-12T10:00:00+09:00"), mock.patch.dict(os.environ):
            os.environ.pop("DESKSTACK_RUN", None)
            with as_run(lease.acquire("L1", 15)["run"]):
                lease.switch("L1", off=True)
            self.assertTrue(lease.member("L1").off)
            self.assertEqual(lease.runs("L1")[0]["state"], "failed")

    def test_switching_a_loop_off_ends_its_run(self):
        with StateDir("2027-01-12T10:00:00+09:00"), mock.patch.dict(os.environ):
            os.environ.pop("DESKSTACK_RUN", None)
            run = lease.acquire("L1", 15)["run"]
            lease.switch("L1", off=True)
            with as_run(run), self.assertRaises(lease.Refused), lease.writing("L1"):
                self.fail("the write went ahead")


class SessionTest(unittest.TestCase):
    """Which session holds a run that `loops begin` started."""

    def setUp(self):
        self.state = StateDir("2027-01-12T10:00:00+09:00")
        self.home = Path(self.state.__enter__())
        self.addCleanup(self.state.__exit__, None, None, None)
        os.environ.pop("DESKSTACK_RUN", None)

    def held(self, session="owner"):
        return lease.held_by(session)

    def binding(self, number):
        return self.home / "sessions" / f"{number}.json"

    def test_a_run_is_held_by_the_session_it_was_started_for(self):
        self.assertEqual(self.held(), (None, False))
        number = lease.acquire("L1", 60, session="owner")["run"]
        self.assertEqual((self.held(), self.held("other")), ((number, False), (None, False)))
        self.assertEqual(stat.S_IMODE(self.binding(number).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.binding(number).parent.stat().st_mode), 0o700)
        lease.finish("L1", number, "succeeded")
        self.assertEqual(self.held(), (None, False))

    def test_a_run_without_a_session_is_held_by_none(self):
        lease.acquire("L1", 15)
        self.assertEqual(self.held(), (None, False))

    def test_it_is_held_past_its_deadline_until_a_new_run_replaces_it(self):
        old = lease.acquire("L1", 60, session="owner")["run"]
        self.state.at("2027-01-12T13:00:00+09:00")
        self.assertEqual(self.held(), (old, False))
        new = lease.acquire("L1", 60, session="next")["run"]
        self.assertEqual((self.held(), self.held("next")), ((None, False), (new, False)))
        self.assertFalse(self.binding(old).exists())

    def test_a_session_can_hold_a_run_beside_that_of_another_loop(self):
        lease.acquire("L4", 60, session="other")
        number = lease.acquire("L1", 60, session="owner")["run"]
        lease.acquire("L3", 15)
        self.assertEqual(self.held(), (number, False))

    def test_a_kill_before_the_run_is_saved_leaves_no_run_without_its_session(self):
        class Killed(BaseException):
            pass

        def killed(*_args):
            raise Killed

        for step in ("_bind", "_save"):
            with self.subTest(step=step), mock.patch.object(lease, step, killed), self.assertRaises(Killed):
                lease.acquire("L1", 60, session="owner")
            self.assertEqual((lease.runs("L1"), self.held()), ([], (None, False)))
        number = lease.acquire("L1", 60, session="next")["run"]
        self.assertEqual((self.held(), self.held("next")), ((None, False), (number, False)))

    def test_a_binding_that_cannot_be_read_is_nobodys_for_sure_until_the_deadline(self):
        number = lease.acquire("L1", 60, session="owner")["run"]
        for text in ("", "{", "[]", '{"session": 7}'):
            self.binding(number).write_text(text)
            with self.subTest(text=text):
                self.assertEqual((self.held(), self.held("other")), ((None, True), (None, True)))
        self.state.at("2027-01-12T13:00:00+09:00")
        self.assertEqual(self.held(), (None, False))
        new = lease.acquire("L1", 60, session="next")["run"]
        self.assertEqual((self.held(), self.held("next")), ((None, False), (new, False)))

    def test_a_run_file_that_cannot_be_read_stays_with_its_session(self):
        number = lease.acquire("L1", 60, session="owner")["run"]
        (self.home / "runs" / "L1" / f"{number}.json").write_text("")
        self.assertEqual((self.held(), self.held("other")), ((number, False), (None, False)))


class WaitTest(unittest.TestCase):
    def test_a_write_waits_for_the_lock_no_longer_than_it_is_told(self):
        with StateDir("2027-01-12T10:00:00+09:00"):
            os.environ.pop("DESKSTACK_RUN", None)
            started = time.monotonic()
            with lease.writing("L1"), self.assertRaises(lease.Refused):
                with lease.writing("L1", wait=0.3):
                    self.fail("the lock was free")
            self.assertGreaterEqual(time.monotonic() - started, 0.3)
            self.assertLess(time.monotonic() - started, WAIT)
            with lease.writing("L1", wait=0.3) as held:
                self.assertIsNone(held.run)


if __name__ == "__main__":
    unittest.main()

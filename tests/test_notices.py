"""GT03: the same notice is delivered once."""

import multiprocessing
import os
import signal
import tempfile
import time
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401
from deskstack import notices, store

FORK = multiprocessing.get_context("fork")
WAIT = 30  # seconds before a stuck process fails the test


def claim_together(barrier, results, key, digest):
    """Child process: claim the notice at the same moment as the others."""
    barrier.wait(timeout=WAIT)
    results.put(notices.claim("L1", key, digest, "on_open", "明日の会議 2 件") is not None)


def hold_lock(ready):
    """Child process: take the notices lock and keep it until killed."""
    with store.lock("notices"):
        ready.set()
        signal.pause()


class NoticesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name,
                                                "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        self.env.start()
        self.key = "l1:calendar:ev-0113-launch"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_same_key_and_hash_is_not_notified_twice(self):
        digest = notices.state_hash({"title": "ローンチ判断", "start": "15:00"})
        self.assertTrue(notices.should_notify(self.key, digest))
        notices.record("L1", self.key, digest, "immediate", "15:00 の会議が増えました")
        self.assertFalse(notices.should_notify(self.key, digest))

    def test_changed_state_is_notified_again(self):
        first = notices.state_hash({"start": "15:00"})
        notices.record("L1", self.key, first, "immediate", "15:00 の会議が増えました")
        self.assertTrue(notices.should_notify(self.key, notices.state_hash({"start": "16:00"})))

    def test_hash_is_independent_of_key_order(self):
        self.assertEqual(notices.state_hash({"a": 1, "b": 2}), notices.state_hash({"b": 2, "a": 1}))

    def test_flushed_queue_entries_leave_pending(self):
        digest = notices.state_hash({"n": 1})
        entry = notices.enqueue("L1", self.key, digest, "on_open", "明日の会議 2 件",
                                {"kind": "event_upcoming", "ref": "calendar:ev-1"})
        other = notices.enqueue("L3", "l3:mail:t-9", notices.state_hash({"n": 2}), "on_open",
                                "返事待ち 1 件", {"kind": "always"})
        self.assertEqual(len(notices.pending()), 2)
        notices.mark_flushed(entry, dropped_reason="resolved")
        self.assertEqual(notices.pending(), [other])

    def test_a_state_that_is_queued_again_after_its_flush_is_pending(self):
        def queue(start):
            return notices.enqueue("L1", self.key, notices.state_hash({"start": start}), "immediate",
                                   f"{start} に変わりました", {"kind": "event_upcoming", "ref": "calendar:ev-1"})

        notices.mark_flushed(queue("15:00"))
        notices.mark_flushed(queue("16:00"))
        back = queue("15:00")
        self.assertEqual(notices.pending(), [back])
        notices.mark_flushed(back)
        self.assertEqual(notices.pending(), [])

    def test_a_state_queued_twice_is_pending_once_at_its_last_place(self):
        recheck = {"kind": "always"}
        states = [notices.state_hash({"start": start}) for start in ("15:00", "16:00", "15:00")]
        for state in states:
            notices.enqueue("L1", self.key, state, "immediate", "時刻が変わりました", recheck)
        self.assertEqual([entry["state_hash"] for entry in notices.pending()], states[1:])

    def test_claim_returns_the_recorded_notice_once_per_state(self):
        first = notices.state_hash({"start": "15:00"})
        claimed = notices.claim("L1", self.key, first, "immediate", "15:00 の会議が増えました")
        self.assertEqual(claimed["line"], "15:00 の会議が増えました")
        self.assertEqual(store.read_all("notices"), [claimed])
        self.assertIsNone(notices.claim("L1", self.key, first, "immediate", "15:00 の会議が増えました"))
        moved = notices.state_hash({"start": "16:00"})
        self.assertIsNotNone(notices.claim("L1", self.key, moved, "immediate", "16:00 に変わりました"))
        self.assertEqual(len(store.read_all("notices")), 2)

    def test_ten_processes_claim_one_notice_and_one_gets_it(self):
        # A slow write keeps the gap between check and record open, so claims that do not
        # exclude each other all pass the check. The forked processes inherit the patch.
        append = store.append

        def slow_append(name, obj):
            time.sleep(0.3)
            return append(name, obj)

        slow = mock.patch.object(store, "append", slow_append)
        slow.start()
        self.addCleanup(slow.stop)
        digest = notices.state_hash({"n": 1})
        barrier, results = FORK.Barrier(10), FORK.Queue()
        workers = [FORK.Process(target=claim_together, args=(barrier, results, self.key, digest))
                   for _ in range(10)]
        for worker in workers:
            worker.start()
        got = [results.get(timeout=WAIT) for _ in workers]
        for worker in workers:
            worker.join(WAIT)
        self.assertEqual(sorted(got), [False] * 9 + [True])
        told = [n for n in store.read_all("notices") if n["subject_key"] == self.key]
        self.assertEqual(len(told), 1)

    def test_claim_waits_for_the_lock_and_gets_it_when_the_holder_is_killed(self):
        ready, barrier, results = FORK.Event(), FORK.Barrier(1), FORK.Queue()
        holder = FORK.Process(target=hold_lock, args=(ready,))
        holder.start()
        self.addCleanup(holder.kill)
        self.assertTrue(ready.wait(WAIT))
        claimer = FORK.Process(target=claim_together,
                               args=(barrier, results, self.key, notices.state_hash({"n": 1})))
        claimer.start()
        self.addCleanup(claimer.kill)
        claimer.join(0.5)
        self.assertTrue(claimer.is_alive())
        self.assertEqual(store.read_all("notices"), [])
        holder.kill()
        self.assertTrue(results.get(timeout=WAIT))
        claimer.join(WAIT)


if __name__ == "__main__":
    unittest.main()

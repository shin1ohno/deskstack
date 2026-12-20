"""GT03: the same notice is delivered once."""

import os
import tempfile
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401
from deskstack import notices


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


if __name__ == "__main__":
    unittest.main()

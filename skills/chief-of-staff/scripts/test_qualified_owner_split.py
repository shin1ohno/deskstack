"""Host-qualified owners (M11) at the places tasks.py splits an owner id at '#'.

The M11 review's "tasks.py:1199 retirable splits an owner at '#'" is `closable` (the legacy Herdr pane
sweep), and `retirable` / `classify_terminal` read owners through hc_owner. Neither is a live bug today:
a host-qualified owner (mac.<name>#<pane> or mac.<name>/<local id>) fails closed in both, before any
herdr or hc call, and is never given a retire command. These tests pin that, with unqualified owners as
the positive controls, so a later change that starts parsing qualified ids there has to do it on purpose
(placement.local_owner) instead of by accident.
"""

import argparse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tasks

QUALIFIED = ("mac.neo#1", "mac.neo/hc:default#t1", "mac.neo//tmp/herdr.sock#w1:p1", "mac.mini/hc:cos#t4x")


class Reached(Exception):
    """The patched subprocess.run was called: the owner got past the guard."""


def no_subprocess(argv, *args, **kwargs):
    raise Reached(argv)


def closable_args(owner):
    return argparse.Namespace(containers=False, adopt=False, herdr_session="cos", machine=None, owner=owner)


class ClosableOwnerSplitTest(unittest.TestCase):
    def test_a_host_qualified_owner_is_refused_before_any_herdr_call(self):
        root = Path(tempfile.mkdtemp())
        for owner in QUALIFIED:
            with self.subTest(owner=owner), patch.object(tasks.subprocess, "run", no_subprocess):
                with self.assertRaisesRegex(ValueError, "closable requires a verified local Herdr socket#pane owner"):
                    tasks.closable(closable_args(owner), root)

    def test_positive_control_an_unqualified_herdr_owner_reaches_herdr(self):
        with patch.object(tasks.subprocess, "run", no_subprocess), self.assertRaises(Reached) as reached:
            tasks.closable(closable_args("/tmp/herdr.sock#w1:p1"), Path(tempfile.mkdtemp()))
        self.assertEqual(reached.exception.args[0][:3], ["herdr", "--session", "cos"])


class RetirableOwnerSplitTest(unittest.TestCase):
    def test_hc_owner_reads_no_qualified_id_as_an_hc_owner(self):
        self.assertEqual(tasks.hc_owner("hc:default#t1"), ("default", "t1"))   # positive control
        for owner in QUALIFIED:
            with self.subTest(owner=owner):
                self.assertIsNone(tasks.hc_owner(owner))

    def test_retirable_for_one_address_refuses_a_qualified_owner_before_any_hc_call(self):
        for owner in QUALIFIED:
            with self.subTest(owner=owner), patch.object(tasks.subprocess, "run", no_subprocess):
                with self.assertRaisesRegex(ValueError, "retirable --address requires an hc owner in --hc-session"):
                    tasks.retirable(owner, "default", address="t4r")

    def test_a_qualified_caller_never_gets_a_retire_command_for_an_outside_worker(self):
        terminal = {"name": "cos-w-outside", "address": "t4r", "keep": False, "state": "finished",
                    "status": "idle", "parent": "t1",
                    "labels": {"cos.ledger": "outside", "cos.task": "x", "cos.outcome": "accepted"}}
        own = tasks.classify_terminal(terminal, "hc:default#t1", "default", "core-1", {"t1": "live"}, None)
        self.assertEqual(own["class"], "retire-outside")   # positive control: the unqualified owner's own worker
        for owner in QUALIFIED:
            with self.subTest(owner=owner):
                row = tasks.classify_terminal(terminal, owner, "default", "core-1", {"t1": "live"}, None)
                self.assertNotIn(row["class"], tasks.RETIRE_CLASSES)
                self.assertNotIn("retire-worker.sh", row["next"] or "")


if __name__ == "__main__":
    unittest.main()

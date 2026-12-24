"""Stream A tests: shared helpers for a temporary DESKSTACK_HOME and a fixed clock."""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import ids

FIXTURE_NOW = "2027-01-12T10:00:00+09:00"


_LOADER = importlib.machinery.SourceFileLoader("deskstack_cli", str(REPO_ROOT / "bin" / "deskstack"))
_DISPATCHER = importlib.util.module_from_spec(importlib.util.spec_from_loader("deskstack_cli", _LOADER))
_LOADER.exec_module(_DISPATCHER)


def deskstack(*argv) -> subprocess.CompletedProcess:
    """Run bin/deskstack in this process. Much faster than a process per command; an uncaught error is raised."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = _DISPATCHER.main(list(argv))
    return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


class HomeTestCase(unittest.TestCase):
    """Runs each test in a fresh DESKSTACK_HOME with the fixture clock and seed."""

    now = FIXTURE_NOW

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self._env = mock.patch.dict(os.environ, {
            "DESKSTACK_HOME": self.home, "DESKSTACK_NOW": self.now, "DESKSTACK_SEED": "1"})
        self._env.start()
        ids.reset()

    def tearDown(self):
        self._env.stop()
        ids.reset()
        self._tmp.cleanup()

    def set_now(self, value: str) -> None:
        os.environ["DESKSTACK_NOW"] = value


def options(recommended="A", keys=("A", "B", "keep")):
    """A valid option list (2 choices plus keep, one recommendation) unless changed."""
    return [{"key": k, "label": f"案{k}", "cost": f"代償{k}", "recommended": k == recommended}
            for k in keys]

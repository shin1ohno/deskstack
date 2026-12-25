"""A first-scope case whose driver module is missing is pending: it fails the run unless pending is allowed.

test_runner.py has the same check, but skips it now that every driver is merged. The case schema allows no other driver
modules, so the import of the real one fails here as it does without its file.
"""

import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from deskstack.commands import eval as eval_cmd

DRIVER = "deskstack.evals.drivers.foundation"


class PendingCaseTest(unittest.TestCase):
    def test_a_case_without_its_driver_module_fails_the_run_unless_pending_is_allowed(self):
        with tempfile.TemporaryDirectory() as folder:
            cases = Path(folder) / "cases"
            cases.mkdir()
            shutil.copy(REPO_ROOT / "evals" / "cases" / "U1-1.json", cases)
            args = ["run", "--tier", "unit", "--cases-dir", str(cases), "--results-dir", str(Path(folder) / "results")]
            errors = io.StringIO()
            # None in sys.modules: the import raises ModuleNotFoundError with the name of the module.
            with mock.patch.dict(sys.modules, {DRIVER: None}), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(errors):
                refused, allowed = eval_cmd.main(args), eval_cmd.main([*args, "--allow-pending"])
        self.assertEqual((refused, allowed), (1, 0), errors.getvalue())
        self.assertEqual(errors.getvalue().count("pending 1"), 2)


if __name__ == "__main__":
    unittest.main()

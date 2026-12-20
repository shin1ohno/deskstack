"""C2, gate GT12: with no judge command a judged check is needs_judge, never pass, and the run fails."""

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.c.test_runner import base_case
from deskstack.commands import eval as eval_cmd
from deskstack.evals import judge

JUDGE_CHECK = {"check": "The answer is plausible", "judge": "judge", "tier": "unit"}


def stub(score) -> str:
    code = f"import json,sys; json.load(sys.stdin); print(json.dumps({{'score': {score}, 'reasons': 'stub'}}))"
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


class JudgeTest(unittest.TestCase):
    def test_unset_command_is_needs_judge(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DESKSTACK_JUDGE_CMD", None)
            self.assertEqual(judge.grade("rubric", "output")["status"], "needs_judge")
        self.assertEqual(judge.grade("rubric", "output", command="  ")["status"], "needs_judge")

    def test_scores_against_the_threshold(self):
        self.assertEqual(judge.grade("r", "o", command=stub(0.9)), {"status": "pass", "score": 0.9, "detail": "stub"})
        self.assertEqual(judge.grade("r", "o", command=stub(0.2))["status"], "fail")

    def test_bad_judge_output_is_error_not_pass(self):
        self.assertEqual(judge.grade("r", "o", command=stub(1.5))["status"], "error")
        bad = f"{shlex.quote(sys.executable)} -c {shlex.quote('print(1)')}"
        self.assertEqual(judge.grade("r", "o", command=bad)["status"], "error")
        missing = f"{shlex.quote(sys.executable)} -c {shlex.quote('import sys; sys.exit(4)')}"
        self.assertEqual(judge.grade("r", "o", command=missing)["status"], "error")

    def test_run_with_a_judged_check_and_no_judge_exits_1(self):
        case = base_case()
        case["pass"].append(JUDGE_CHECK)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DESKSTACK_JUDGE_CMD", None)
            cases = Path(tmp) / "cases"
            cases.mkdir()
            (cases / "U5-1.json").write_text(json.dumps(case), "utf-8")
            out_json = Path(tmp) / "all.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = eval_cmd.main(["run", "--cases-dir", str(cases), "--results-dir", str(Path(tmp) / "r"),
                                      "--json", str(out_json)])
            [result] = json.loads(out_json.read_text("utf-8"))
        self.assertEqual(result["status"], "needs_judge")
        self.assertEqual([c["status"] for c in result["checks"]], ["pass", "needs_judge"])
        self.assertEqual(code, 1)

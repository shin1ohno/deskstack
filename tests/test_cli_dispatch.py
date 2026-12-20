import subprocess
import sys
import unittest

from tests import REPO_ROOT

BIN = REPO_ROOT / "bin" / "deskstack"


def run(*args):
    return subprocess.run([sys.executable, str(BIN), *args], capture_output=True, text=True)


class CliDispatchTest(unittest.TestCase):
    def test_unknown_command_exits_2_and_lists_commands(self):
        result = run("no-such-command")
        self.assertEqual(result.returncode, 2)
        self.assertIn("contracts", result.stderr)

    def test_contracts_check_exits_0(self):
        result = run("contracts", "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"errors": []', result.stdout)

    def test_path_like_command_is_rejected(self):
        self.assertEqual(run("../tools").returncode, 2)


if __name__ == "__main__":
    unittest.main()

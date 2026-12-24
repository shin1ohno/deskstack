"""The mutation runners that copy the setup repository refuse to start anywhere else.

Each of them takes the directory five levels above the skill for the setup checkout. In this repository that is a
directory above the checkout, such as the parent of a home directory. Every checkout here is a small copy in a
temporary directory with enough levels above it, so a runner that does not refuse copies only that directory.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT

SCRIPTS = REPO_ROOT / "skills/chief-of-staff/scripts"
IN_SETUP = Path("cookbooks/claude-code/files/skills/chief-of-staff/scripts")
RECIPE = Path("cookbooks/claude-code/chief-of-staff-skill.rb")
RUNNERS = {"test_mutate_pane_lifecycle.py", "test_mutate_quota_agy.py", "test_mutate_retirement.py",
           "test_mutate_worker_placement.py"}


class SetupLayoutTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()

    def checkout(self, scripts):
        """The runners and the modules they mutate, at this place in the temporary directory."""
        target = self.base / scripts
        target.mkdir(parents=True)
        for path in [*SCRIPTS.glob("test_mutate_*.py"), SCRIPTS / "tasks_impl.py", SCRIPTS / "placement.py"]:
            shutil.copy2(path, target)
        return target

    def run_runner(self, scripts, name):
        """(the finished process, its output directory). The output lies outside every tree a runner may copy."""
        output = self.base / "out" / name
        output.parent.mkdir(exist_ok=True)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(self.base)}
        done = subprocess.run([sys.executable, str(scripts / name), "--output", str(output), "--jobs", "1"],
                              capture_output=True, text=True, env=env, timeout=120)
        return done, output

    def assert_refused(self, scripts):
        before = sorted(self.base.rglob("*"))
        for name in sorted(RUNNERS):
            with self.subTest(runner=name):
                done, output = self.run_runner(scripts, name)
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr[-500:])
                self.assertEqual(len(done.stderr.splitlines()), 1, done.stderr[-500:])
                self.assertIn("setup checkout", done.stderr)
                self.assertFalse(output.exists())
        self.assertEqual([path for path in sorted(self.base.rglob("*")) if path != self.base / "out"], before)

    def test_every_runner_that_reads_setup_files_is_covered(self):
        reads_setup = {path.name for path in SCRIPTS.glob("test_mutate_*.py")
                       if "cookbooks/claude-code" in path.read_text(encoding="utf-8")}
        self.assertEqual(reads_setup, RUNNERS)

    def test_a_plain_checkout_is_refused_before_anything_is_written(self):
        self.assert_refused(self.checkout("one/two/three/deskstack/skills/chief-of-staff/scripts"))

    def test_the_setup_path_without_the_deploy_recipe_is_refused(self):
        self.assert_refused(self.checkout("setup" / IN_SETUP))

    def test_the_recipe_without_the_setup_path_is_refused(self):
        scripts = self.checkout("one/two/three/deskstack/skills/chief-of-staff/scripts")
        recipe = self.base / "one" / RECIPE
        recipe.parent.mkdir(parents=True)
        recipe.write_text("# recipe\n")
        self.assert_refused(scripts)

    def test_a_setup_checkout_is_accepted(self):
        scripts = self.checkout("setup" / IN_SETUP)
        (self.base / "setup" / RECIPE).write_text("# recipe\n")
        for name in sorted(RUNNERS):
            with self.subTest(runner=name):
                done, output = self.run_runner(scripts, name)
                # This checkout holds no tests, so the run ends at its baseline, after the layout check.
                self.assertNotIn("setup checkout", done.stderr)
                self.assertTrue(output.is_dir(), done.stderr[-500:])


if __name__ == "__main__":
    unittest.main()

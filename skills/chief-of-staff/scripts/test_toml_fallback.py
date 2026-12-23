"""placement.py reads a Codex config on a Python without tomllib (before 3.11), from the copy of tomli beside it.

The probe hides tomllib, so these tests cover the fallback on every Python version.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parent
CONFIG = '[projects."/srv/u/repo"]\ntrust_level = "trusted"\n\n[mcp_servers.memory]\nurl = "https://sample.example/"\n'
# argv: tasks.py, the codex plan. Loads tasks.py by path, as the hooks do, with its directory not on sys.path.
PROBE = """
import hashlib, importlib.util, json, sys
sys.modules["tomllib"] = None
spec = importlib.util.spec_from_file_location("tasks_by_path", sys.argv[1])
tasks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tasks)
raw = open(sys.argv[2], "rb").read()
document = {"plans": {"codex": {"path": sys.argv[2], "sha256": hashlib.sha256(raw).hexdigest()}}}
proposal = {"candidates": ["codex"], "profile": "worker", "required_tools": ["mcp:" + sys.argv[3]]}
try:
    answer = tasks.placement.verify_required_tools(None, None, proposal, document)
except ValueError as error:
    answer = "ValueError"
print(json.dumps(answer))
"""


class TomlFallbackTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        codex_home = self.home / ".agents/codex-homes/worker"
        codex_home.mkdir(parents=True)
        self.config = codex_home / "config.toml"
        self.write(CONFIG)
        self.plan = self.home / "plan.json"
        self.plan.write_text(json.dumps({"codex_home": str(codex_home)}))
        self.plan.chmod(0o600)

    def write(self, text):
        self.config.write_text(text)
        self.config.chmod(0o600)

    def declared(self, server):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("COS_", "PYTHON"))}
        done = subprocess.run([sys.executable, "-B", "-c", PROBE, str(SCRIPTS / "tasks.py"), str(self.plan), server],
                              cwd=self.home, env=dict(env, HOME=str(self.home)), capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return json.loads(done.stdout)

    def test_a_declared_server_is_found(self):
        declaration, = self.declared("memory")["declarations"]
        self.assertEqual(declaration["file_sha256"], hashlib.sha256(CONFIG.encode()).hexdigest())
        entry = json.dumps({"url": "https://sample.example/"}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(declaration["declaration_sha256"], hashlib.sha256(entry.encode()).hexdigest())

    def test_an_undeclared_server_is_refused(self):
        self.assertIs(self.declared("other"), False)

    def test_a_broken_config_is_refused(self):
        self.write(CONFIG + "[mcp_servers.memory]\n")   # the same table twice
        self.assertEqual(self.declared("memory"), "ValueError")


if __name__ == "__main__":
    unittest.main()

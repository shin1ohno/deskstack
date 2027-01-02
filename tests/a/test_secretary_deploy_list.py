"""skills/secretary/DEPLOY lists every runtime file needed by deskstack-release for secretary and agy."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT
from deskstack import skills_index

DEPLOY = REPO_ROOT / "skills" / "secretary" / "DEPLOY"
OTHER_DEPLOYS = (
    REPO_ROOT / "skills" / "chief-of-staff" / "DEPLOY",
    REPO_ROOT / "skills" / "retro" / "DEPLOY",
    REPO_ROOT / "vendor" / "pstack" / "DEPLOY",
)
EXCLUDED_PREFIXES = ("lib/deskstack/evals/",)
EXCLUDED_EXACT = frozenset({
    "lib/deskstack/fake_mcp.py",
    "lib/deskstack/connectors/fake.py",
    "lib/deskstack/commands/eval.py",
    "lib/deskstack/commands/fake_mcp.py",
    "lib/deskstack/commands/fixtures.py",
    "lib/deskstack/commands/realrun.py",
    "skills/secretary/DEPLOY",
})


def entries(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")]


def expected_runtime() -> list[str]:
    skill_roots = ["skills/secretary/"] + [f"skills/{entry['name']}/" for entry in skills_index.index()]
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--",
         "bin/", "config/", "contracts/schemas/", "hooks/session_hook.py",
         "lib/deskstack/", "monitors/due_today.py", "settings/guardrails.json", *skill_roots],
        check=True, capture_output=True,
    ).stdout
    tracked = [p for p in out.decode("utf-8").split("\0") if p]
    return sorted(p for p in tracked if p not in EXCLUDED_EXACT and not p.startswith(EXCLUDED_PREFIXES))


class SecretaryDeployListTest(unittest.TestCase):
    def test_deploy_matches_runtime_files_and_does_not_overlap_other_lists(self):
        listed = entries(DEPLOY)
        self.assertEqual(len(listed), len(set(listed)), "duplicate entry in skills/secretary/DEPLOY")
        self.assertEqual(sorted(listed), expected_runtime())
        for other in OTHER_DEPLOYS:
            overlap = set(listed) & set(entries(other))
            self.assertEqual(overlap, set(), f"overlap with {other.relative_to(REPO_ROOT)}: {overlap}")

    def test_extracted_read_only_release_runs_cli_and_agy_hook(self):
        listed = entries(DEPLOY)
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / "release"
            for rel in listed:
                dest = release / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REPO_ROOT / rel, dest)
                os.chmod(dest, 0o444)
            for directory, _, _ in os.walk(release, topdown=False):
                os.chmod(directory, 0o555)
            try:
                home = Path(tmp) / "state"
                env = {**os.environ, "DESKSTACK_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
                cli = [sys.executable, "-B", str(release / "bin" / "deskstack")]
                help_out = subprocess.run(cli + ["--help"], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(help_out.returncode, 0, help_out.stderr)
                contracts_out = subprocess.run(cli + ["contracts", "check"], env=env, capture_output=True, text=True,
                                               timeout=30)
                self.assertEqual(contracts_out.returncode, 0, contracts_out.stderr)
                hook_out = subprocess.run(
                    [sys.executable, "-B", str(release / "hooks" / "session_hook.py")],
                    input=json.dumps({"hookEventName": "SessionStart", "conversationId": "c1"}),
                    env=env, capture_output=True, text=True, timeout=30,
                )
                self.assertEqual((hook_out.returncode, json.loads(hook_out.stdout)), (0, {}), hook_out.stderr)
            finally:
                for directory, _, _ in os.walk(release):
                    os.chmod(directory, 0o755)


if __name__ == "__main__":
    unittest.main()

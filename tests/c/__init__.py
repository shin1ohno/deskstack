"""Stream C tests: fixtures, fake connector, fake MCP server and the eval runner."""

import shutil
import tempfile
from pathlib import Path

from tests import REPO_ROOT

FIXTURES = REPO_ROOT / "fixtures" / "sample-co"


def copy_fixtures() -> tuple[tempfile.TemporaryDirectory, Path]:
    """A throw-away copy of the fixture root for negative controls."""
    holder = tempfile.TemporaryDirectory()
    root = Path(holder.name) / "sample-co"
    shutil.copytree(FIXTURES, root)
    return holder, root

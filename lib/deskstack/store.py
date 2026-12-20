"""Append-only JSON Lines state under DESKSTACK_HOME (contracts/conventions.md).

Gates: GT01 (every line is validated against its schema before it is written)
and GT02 (lines are only appended; this module offers no way to change or
remove one).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from deskstack import contracts

# File name (without .jsonl) -> schema name.
FILES = {
    "ledger": "ledger-item",
    "decisions": "decision",
    "journal": "journal",
    "notices": "notice",
    "queue": "notice",
}


def home() -> Path:
    """The state directory, created with mode 0700 when missing."""
    root = Path(os.environ.get("DESKSTACK_HOME") or Path.home() / ".local" / "state" / "deskstack")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def path(name: str) -> Path:
    if name not in FILES:
        raise KeyError(f"unknown append-only file {name!r}")
    return home() / f"{name}.jsonl"


def _ordered(obj: dict, schema: dict) -> dict:
    order = list(schema.get("properties", {}))
    known = [k for k in order if k in obj]
    rest = [k for k in obj if k not in schema.get("properties", {})]
    return {k: obj[k] for k in known + rest}


def append(name: str, obj: dict) -> dict:
    """Validate `obj` and append it as one line. Raises SchemaError when invalid."""
    schema = contracts.load_schema(FILES[name])
    errors = contracts.validate(obj, schema)
    if errors:
        raise contracts.SchemaError(errors)
    line = json.dumps(_ordered(obj, schema), ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path(name), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    return obj


def read_all(name: str) -> list[dict]:
    """Every line of the file in order; a missing file reads as empty."""
    target = path(name)
    if not target.exists():
        return []
    with target.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]

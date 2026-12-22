"""Read the Chief of Staff (CoS) task records through their one door (contracts/board.md).

Gate GT14: deskstack writes only item records to the unified ledger and reads
its task records only through the Agent Board's JSON export. This module
either runs the configured `board.rb` with `--dump-json --no-gh` (fixed
arguments, no stdin, 30 s timeout) or reads the configured dump file. It has
no function that opens a path under the CoS state directory, runs another CoS
script or writes anything. The dump's own `secretary` section (board.rb's
view of the item records) is dropped: deskstack reads its items itself
(deskstack.ledger), so an item is never shown twice.

config.json:

    {"cos": {"board_rb": "/abs/path/board.rb"}}   # dump_command
    {"cos": {"dump_file": "/abs/path/dump.json"}} # dump_file (fixtures, evals)
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from deskstack import clock

TIMEOUT_SECONDS = 30
# board.rb's top-level key for the item records of the unified ledger.
ITEM_SECTION = "secretary"


@dataclass(frozen=True)
class CosRead:
    mode: str                 # dump_command | dump_file | absent | error
    dump: dict | None
    read_at: str
    error: str | None = None


def _run_board(board_rb: str) -> dict:
    done = subprocess.run(["ruby", board_rb, "--dump-json", "--no-gh"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=TIMEOUT_SECONDS, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"board.rb exited {done.returncode}")
    return json.loads(done.stdout)


def _read_dump_file(dump_file: str) -> dict:
    with open(dump_file, encoding="utf-8") as handle:
        return json.load(handle)


def read(config: dict) -> CosRead:
    """The CoS dump named by config["cos"], or why there is none."""
    cos = config.get("cos") or {}
    read_at = clock.stamp()
    if cos.get("board_rb") and cos.get("dump_file"):
        return CosRead("error", None, read_at, "set only one of cos.board_rb and cos.dump_file")
    try:
        if cos.get("board_rb"):
            dump, mode = _run_board(cos["board_rb"]), "dump_command"
        elif cos.get("dump_file"):
            dump, mode = _read_dump_file(cos["dump_file"]), "dump_file"
        else:
            return CosRead("absent", None, read_at)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return CosRead("error", None, read_at, f"{type(exc).__name__}: {exc}"[:200])
    if not isinstance(dump, dict):
        return CosRead("error", None, read_at, "dump is not a JSON object")
    dump.pop(ITEM_SECTION, None)
    return CosRead(mode, dump, read_at)

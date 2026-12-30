#!/usr/bin/env python3
"""The monitor of the deskstack plugin: prints one line for each ledger item that is due today.

Claude Code starts it in a session that used the secretary skill and hands every line to Claude, also while
the owner is away. Each item is claimed before it is printed (GT03), so several open sessions tell it once.
A due date that moved to another time of today is told again. Everything else waits for the hooks.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from deskstack.digest import due_today  # noqa: E402

SECONDS = float(os.environ.get("DESKSTACK_MONITOR_SECONDS") or 300)


def main() -> None:
    failed = None
    while True:
        try:
            for line in due_today():
                print(line, flush=True)
        except BrokenPipeError:  # the session is gone
            return
        except Exception as exc:  # noqa: BLE001  one bad round must not end the watch
            if type(exc) is not failed:  # said once, not every round
                print(f"deskstack monitor: {type(exc).__name__}", file=sys.stderr, flush=True)
            failed = type(exc)
        else:
            failed = None
        time.sleep(SECONDS)


if __name__ == "__main__":
    main()

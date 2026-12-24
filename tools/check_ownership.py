#!/usr/bin/env python3
"""Gate GT08: every tracked path has exactly one owner.

- No two owners' entries in contracts/ownership.json overlap.
- Every tracked file matches exactly one entry.

The check reads the tracked files only. The branch name, the base branch and
the pull request labels play no part: a branch may change paths of several
owners.

Exit 0 when clean, 1 on any violation, 2 on usage error.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def load(path: Path) -> dict[str, list[str]]:
    return json.loads(path.read_text(encoding="utf-8"))["owners"]


def matches(entry: str, path: str) -> bool:
    return path == entry or (entry.endswith("/") and path.startswith(entry))


def owners_of(owners: dict[str, list[str]], path: str) -> list[str]:
    return sorted(owner for owner, entries in owners.items() if any(matches(e, path) for e in entries))


def overlaps(owners: dict[str, list[str]]) -> list[str]:
    errors: list[str] = []
    flat = [(owner, entry) for owner, entries in owners.items() for entry in entries]
    for i, (owner_a, a) in enumerate(flat):
        for owner_b, b in flat[i + 1:]:
            if owner_a != owner_b and (matches(a, b) or matches(b, a)):
                errors.append(f"overlap: {a!r} ({owner_a}) and {b!r} ({owner_b})")
    return errors


def unowned_or_shared(owners: dict[str, list[str]], files: list[str]) -> list[str]:
    errors: list[str] = []
    for path in files:
        found = owners_of(owners, path)
        if not found:
            errors.append(f"no owner: {path}")
        elif len(found) > 1:
            errors.append(f"two owners {found}: {path}")
    return errors


def tracked_files(repo: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "ls-files"], check=True, capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--ownership", type=Path, help="default: <repo>/contracts/ownership.json")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    owners = load(args.ownership or repo / "contracts" / "ownership.json")
    files = tracked_files(repo)
    errors = overlaps(owners) + unowned_or_shared(owners, files)

    for error in errors:
        print(error)
    print(f"check_ownership: {len(files)} tracked file(s), {len(errors)} violation(s)", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

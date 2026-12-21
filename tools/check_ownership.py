#!/usr/bin/env python3
"""Gate GT08: one owner per path, and a stream branch changes only its own paths.

Structure checks (always):
- no two owners' entries in contracts/ownership.json overlap;
- every tracked file matches exactly one entry.

Branch check (with --branch):
- `bootstrap/*` may change bootstrap paths, `cos/*` cos paths (the Chief of
  Staff skill, retro, agents and the ledger modules), `stream-a/*` A paths,
  `stream-b/*` B paths, `stream-c/*` C paths. `integration` and `main` only
  get the structure checks: they receive merges from every stream.
- Only the branch's own commits count: non-merge commits on the first-parent
  chain from the merge base to the head. A merge of another stream's branch
  is not a violation (controller decision 5).
- With the `contract-change` label a branch may also change contracts/ and tests/.

Base when --base is omitted: stream branches use origin/integration;
bootstrap and cos branches start from main and use origin/main, or the root
commit while main does not exist yet.

Exit 0 when clean, 1 on any violation, 2 on usage error.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

BRANCH_OWNERS = {"bootstrap/": "bootstrap", "cos/": "cos", "stream-a/": "A", "stream-b/": "B",
                 "stream-c/": "C"}
MAIN_BASED_OWNERS = {"bootstrap", "cos"}
SHARED_BRANCHES = {"integration", "main"}
CONTRACT_CHANGE_PATHS = ("contracts/", "tests/")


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


def branch_owner(branch: str) -> str | None:
    for prefix, owner in BRANCH_OWNERS.items():
        if branch.startswith(prefix):
            return owner
    return None


def foreign_changes(owners: dict[str, list[str]], owner: str, paths: list[str],
                    contract_change: bool) -> list[str]:
    errors: list[str] = []
    for path in paths:
        if contract_change and path.startswith(CONTRACT_CHANGE_PATHS):
            continue
        found = owners_of(owners, path)
        if found != [owner]:
            errors.append(f"branch of {owner} changes {path} (owner: {found or 'none'})")
    return errors


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout


def ref_exists(repo: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          capture_output=True).returncode == 0


def default_base(repo: Path, owner: str, head: str) -> str:
    if owner not in MAIN_BASED_OWNERS and ref_exists(repo, "origin/integration"):
        return "origin/integration"
    if ref_exists(repo, "origin/main"):
        return "origin/main"
    return git(repo, "rev-list", "--max-parents=0", head).split()[-1]


def own_changed_paths(repo: Path, base: str, head: str) -> list[str]:
    start = git(repo, "merge-base", base, head).strip()
    out = git(repo, "log", "--first-parent", "--no-merges", "--name-only", "--format=", f"{start}..{head}")
    return sorted({line for line in out.splitlines() if line})


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--ownership", type=Path, help="default: <repo>/contracts/ownership.json")
    parser.add_argument("--branch", default="", help="branch name (pull request head or pushed branch)")
    parser.add_argument("--base", help="base ref; default depends on the branch (see module doc)")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--labels", default="", help="comma-separated pull request labels")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    owners = load(args.ownership or repo / "contracts" / "ownership.json")
    files = [f for f in git(repo, "ls-files").splitlines() if f]
    errors = overlaps(owners) + unowned_or_shared(owners, files)

    if args.branch and args.branch not in SHARED_BRANCHES:
        owner = branch_owner(args.branch)
        if owner is None:
            errors.append(f"branch {args.branch!r} has no owner prefix {sorted(BRANCH_OWNERS)}")
        else:
            base = args.base or default_base(repo, owner, args.head)
            labels = {label.strip() for label in args.labels.split(",") if label.strip()}
            paths = own_changed_paths(repo, base, args.head)
            errors += foreign_changes(owners, owner, paths, "contract-change" in labels)
            print(f"check_ownership: branch {args.branch} ({owner}), base {base}, "
                  f"{len(paths)} changed path(s)", file=sys.stderr)

    for error in errors:
        print(error)
    print(f"check_ownership: {len(files)} tracked file(s), {len(errors)} violation(s)", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

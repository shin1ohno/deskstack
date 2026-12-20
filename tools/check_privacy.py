#!/usr/bin/env python3
"""Gate GT07: keep personal and company information out of this public repository.

Scans every tracked file (or every file under --root) and, with --commits, the
commit messages and author/committer e-mails of a revision range. Findings are
printed as `<where>: <kind> <masked text>` so a CI log never repeats a leak.

In CI, `--ci-event <github.event_name> --pr-head <pull request head sha>` picks
the range. On a pull request the checkout is the merge commit GitHub creates,
authored with the account's own address; that commit never enters the
repository, so the range is the pull request head and its ancestors. Any other
event checks HEAD.

Detected:
- e-mail addresses outside the RFC 2606 example domains (sample.example etc.)
- IPv4 addresses
- home directory paths (/home/<name>, /Users/<name>)
- host names under .local, .lan, .internal, .home.arpa
- URLs whose host is not an example domain
- literals from DESKSTACK_PRIVATE_DENYLIST (a file path, or the literals
  themselves separated by newlines); kept on the operator's machine only

Exit 0 when nothing is found, 1 otherwise, 2 on usage error.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

EXAMPLE_DOMAINS = ("sample.example", "example.com", "example.org", "example.net", "example")
ALLOWED_COMMIT_EMAIL = re.compile(r"^([0-9]+\+)?[A-Za-z0-9-]+@users\.noreply\.github\.com$|^noreply@github\.com$")

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}|[A-Za-z0-9-]+\.example)")
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
HOME_PATH = re.compile(r"/(?:ho" r"me|Us" r"ers)/[A-Za-z0-9_.-]+")
HOST = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:local|lan|internal|home\.arpa)\b")
URL = re.compile(r"\bhttps?://([A-Za-z0-9.-]+(?::[0-9]+)?)")


def is_example_host(host: str) -> bool:
    host = host.lower().split(":")[0].rstrip(".")
    return any(host == d or host.endswith("." + d) for d in EXAMPLE_DOMAINS)


def mask(text: str) -> str:
    return text[:2] + "***" if len(text) > 2 else "***"


def denylist() -> list[str]:
    raw = os.environ.get("DESKSTACK_PRIVATE_DENYLIST", "")
    if not raw:
        return []
    if "\n" not in raw and Path(raw).is_file():
        raw = Path(raw).read_text(encoding="utf-8")
    return [line.strip() for line in raw.splitlines() if line.strip() and not line.startswith("#")]


def scan_text(text: str, terms: list[str]) -> list[tuple[int, str, str]]:
    """(line number, kind, masked match) for every finding in `text`."""
    found: list[tuple[int, str, str]] = []
    lowered_terms = [(i, t.lower()) for i, t in enumerate(terms, 1)]
    for number, line in enumerate(text.splitlines(), 1):
        for match in EMAIL.finditer(line):
            if not is_example_host(match.group(1)):
                found.append((number, "email", mask(match.group(0))))
        for match in IPV4.finditer(line):
            if all(int(part) <= 255 for part in match.group(0).split(".")):
                found.append((number, "ipv4", mask(match.group(0))))
        for match in HOME_PATH.finditer(line):
            found.append((number, "home-path", mask(match.group(0))))
        for match in HOST.finditer(line):
            found.append((number, "host", mask(match.group(0))))
        for match in URL.finditer(line):
            if not is_example_host(match.group(1)):
                found.append((number, "url", mask(match.group(1))))
        lowered = line.lower()
        for index, term in lowered_terms:
            if term in lowered:
                found.append((number, "denylist", f"term #{index}"))
    return found


def tracked_files(root: Path) -> list[Path]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True,
                         capture_output=True).stdout.decode("utf-8")
    return [root / name for name in out.split("\0") if name]


def all_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts)


def scan_files(root: Path, files: list[Path], terms: list[str]) -> list[str]:
    findings: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        rel = path.relative_to(root)
        findings += [f"{rel}:{n}: {kind} {shown}" for n, kind, shown in scan_text(text, terms)]
    return findings


def scan_commits(root: Path, revision_range: str, terms: list[str]) -> list[str]:
    fmt = "%H%x1f%ae%x1f%ce%x1f%B%x1e"
    out = subprocess.run(["git", "-C", str(root), "log", f"--format={fmt}", revision_range],
                         check=True, capture_output=True).stdout.decode("utf-8")
    findings: list[str] = []
    for entry in out.split("\x1e"):
        entry = entry.strip("\n")
        if not entry:
            continue
        sha, author, committer, message = entry.split("\x1f", 3)
        for role, email in (("author", author), ("committer", committer)):
            if not ALLOWED_COMMIT_EMAIL.match(email):
                findings.append(f"commit {sha[:12]}: {role}-email {mask(email)}")
        findings += [f"commit {sha[:12]} message:{n}: {kind} {shown}"
                     for n, kind, shown in scan_text(message, terms)]
    return findings


SHA = re.compile(r"^[0-9a-f]{40}$")


def ci_commit_range(event: str, pr_head: str) -> str:
    """The revision range CI checks: the pull request head (not GitHub's merge commit), else HEAD."""
    if event == "pull_request":
        if not SHA.match(pr_head or ""):
            raise ValueError("--ci-event pull_request needs --pr-head <40-hex head sha>")
        return pr_head
    return "HEAD"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, help="scan every file under this directory instead of tracked files")
    commits = parser.add_mutually_exclusive_group()
    commits.add_argument("--commits", metavar="RANGE", help="also check commits in this revision range (e.g. HEAD)")
    commits.add_argument("--ci-event", metavar="EVENT", help="GitHub event name; the commit range follows from it")
    parser.add_argument("--pr-head", metavar="SHA", default="", help="pull request head sha (with --ci-event)")
    args = parser.parse_args(argv)
    if args.ci_event is not None:
        try:
            args.commits = ci_commit_range(args.ci_event, args.pr_head)
        except ValueError as exc:
            parser.error(str(exc))

    repo = Path(__file__).resolve().parents[1]
    terms = denylist()
    if args.root:
        root = args.root.resolve()
        findings = scan_files(root, all_files(root), terms)
    else:
        root = repo
        findings = scan_files(root, tracked_files(root), terms)
    if args.commits:
        findings += scan_commits(root, args.commits, terms)

    for finding in findings:
        print(finding)
    print(f"check_privacy: {len(findings)} finding(s); denylist terms: {len(terms)}", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Gate GT07: keep personal and company information out of this public repository.

Scans every tracked file (or every file under --root) and, with --commits, the
commit messages of a revision range. Findings are printed as
`<where>: <kind> <masked text>` so a CI log never repeats a leak.

The check skips commit author and committer e-mails. They record the git
identity the owner chose and are not repository content. The merge commit that
GitHub creates for a pull request therefore passes like any other commit. Its
message, `Merge <sha> into <sha>`, holds nothing the patterns match.

A commit message may hold a GitHub no-reply address: the domain
users.noreply.github.com with the local part `<digits>+<login>` or `<login>`.
GitHub writes one into the Co-authored-by trailer of a squash merge. The
address names only a public account. The match is exact: another local part,
another domain or a subdomain stays a finding. Files get no such allowance.

A commit message may also hold the address that Dependabot signs its commits
off with: `support` at github.com. No other address at github.com passes, and
the same address in a file is a finding.

Detected:
- e-mail addresses outside the RFC 2606 example domains (sample.example etc.)
- IPv4 addresses other than 127.0.0.1 and 0.0.0.0
- home directory paths (/home/<name>, /Users/<name>) other than /Users/you
- host names under .local, .lan, .internal, .home.arpa
- URLs whose host is neither an example domain nor on the allow list
- literals from DESKSTACK_PRIVATE_DENYLIST (a file path, or the literals
  themselves separated by newlines); kept on the operator's machine only

The allow list is the four constants PUBLIC_HOSTS, LOOPBACK_HOSTS,
UNSPECIFIED_IPV4 and PLACEHOLDER_HOME. No environment variable or file can
widen it. A URL passes when its host equals a host entry or 0.0.0.0 exactly,
with any port. A subdomain of an entry does not pass. The bare IPv4 addresses
127.0.0.1 and 0.0.0.0 also pass. The check reads only the host of a URL, so a
github.com path that names a person or a private repository passes here. Only
the deny-list run catches such a path. The home path /Users/you passes alone or
with a path below it. A longer name that starts with `you` does not pass, and
neither does a path with a `..` segment.

Exit 0 when nothing is found, 1 otherwise, 2 on usage error.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

EXAMPLE_DOMAINS = ("sample.example", "example.com", "example.org", "example.net", "example")
# URL hosts: exact match, any port, no subdomains. The last three are in the pstack documents (vendor/pstack/).
PUBLIC_HOSTS = ("github.com", "api2.cursor.sh", "tailscale.com", "pele.run")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")  # URL hosts; 127.0.0.1 is also allowed as a bare IPv4 literal
UNSPECIFIED_IPV4 = "0.0.0.0"                 # "every interface"; allowed as a URL host and as a bare literal
PLACEHOLDER_HOME = "/Users/you"              # names nobody; see is_placeholder_home

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}|[A-Za-z0-9-]+\.example)")
# Applied with fullmatch to a whole EMAIL match, in commit messages only.
NOREPLY_EMAIL = re.compile(r"(?:[0-9]+\+)?[A-Za-z0-9-]+@users\.noreply\.github\.com", re.IGNORECASE)
DEPENDABOT_EMAIL = "support" + "@" + "github.com"   # in two parts: this file must not hold the address either
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
HOME_PATH = re.compile(r"/(?:ho" r"me|Us" r"ers)/[A-Za-z0-9_.-]+")
HOST = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:local|lan|internal|home\.arpa)\b")
URL = re.compile(r"\bhttps?://([A-Za-z0-9.-]+(?::[0-9]+)?)")
AUTHORITY_REST = re.compile(r"[^\s/?#]*")
# What may follow an allowed URL host: the end of the line, a space, the path, the query, the fragment, a port
# (also a placeholder, as in :PORT) or a closing delimiter. A comma or semicolon counts only before a space.
HOST_END = re.compile(r"""$|[\s/?#:`"')\]}>]|[,;](?=\s|$)""")
# What may follow PLACEHOLDER_HOME: the end of the line, a path separator, a space or a closing delimiter.
HOME_NAME_END = re.compile(r"""$|[/\s`"'()\[\]{}<>,:;]""")
PARENT_SEGMENT = re.compile(r"/\.\.(?:" + HOME_NAME_END.pattern + ")")
PATH_REST = re.compile(r"\S*")


def host_name(host: str) -> str:
    """The URL host without port or trailing dot, lowercased."""
    return host.lower().split(":")[0].rstrip(".")


def is_example_host(host: str) -> bool:
    host = host_name(host)
    return any(host == d or host.endswith("." + d) for d in EXAMPLE_DOMAINS)


def is_allowed_url(line: str, match: re.Match) -> bool:
    """Whether a URL match names an allow-listed host.

    URL stops at the first character that cannot be in a host name. When a URL
    has a user part, as `github.com` in `<scheme>://github.com@other/`, the
    match is that user part and not the host. An "@" in the rest of the
    authority, written as is or as %40, therefore keeps the URL a finding.
    So does any character that lets the host go on, as `%2e` or `_`.
    """
    if not HOST_END.match(line, match.end()):
        return False
    rest = unquote(AUTHORITY_REST.match(line, match.end()).group(0))
    allowed = (*PUBLIC_HOSTS, *LOOPBACK_HOSTS, UNSPECIFIED_IPV4)
    return host_name(match.group(1)) in allowed and "@" not in rest


def is_placeholder_home(line: str, match: re.Match) -> bool:
    """Whether a home path match is exactly PLACEHOLDER_HOME.

    HOME_PATH stops at the first character outside its set, such as an accented
    letter. The character after the match must therefore also end the name. A
    `..` segment below the path, written as is or percent-encoded, can lead to
    another home and keeps the path a finding.
    """
    if match.group(0) != PLACEHOLDER_HOME or not HOME_NAME_END.match(line, match.end()):
        return False
    return not PARENT_SEGMENT.search(unquote(PATH_REST.match(line, match.end()).group(0)))


def mask(text: str) -> str:
    return text[:2] + "***" if len(text) > 2 else "***"


def denylist() -> list[str]:
    raw = os.environ.get("DESKSTACK_PRIVATE_DENYLIST", "")
    if not raw:
        return []
    if "\n" not in raw and Path(raw).is_file():
        raw = Path(raw).read_text(encoding="utf-8")
    return [line.strip() for line in raw.splitlines() if line.strip() and not line.startswith("#")]


def scan_text(text: str, terms: list[str], *, allow_github: bool = False) -> list[tuple[int, str, str]]:
    """(line number, kind, masked match) for every finding in `text`.

    `allow_github` lets a GitHub no-reply address and Dependabot's sign-off address pass; only commit messages set it.
    """
    found: list[tuple[int, str, str]] = []
    lowered_terms = [(i, t.lower()) for i, t in enumerate(terms, 1)]
    for number, line in enumerate(text.splitlines(), 1):
        for match in EMAIL.finditer(line):
            if is_example_host(match.group(1)):
                continue
            if allow_github and (NOREPLY_EMAIL.fullmatch(match.group(0)) or match.group(0) == DEPENDABOT_EMAIL):
                continue
            found.append((number, "email", mask(match.group(0))))
        for match in IPV4.finditer(line):
            address = match.group(0)
            allowed = address in LOOPBACK_HOSTS or address == UNSPECIFIED_IPV4
            if all(int(part) <= 255 for part in address.split(".")) and not allowed:
                found.append((number, "ipv4", mask(address)))
        for match in HOME_PATH.finditer(line):
            if is_placeholder_home(line, match):
                continue
            found.append((number, "home-path", mask(match.group(0))))
        for match in HOST.finditer(line):
            found.append((number, "host", mask(match.group(0))))
        for match in URL.finditer(line):
            if not (is_example_host(match.group(1)) or is_allowed_url(line, match)):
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
    fmt = "%H%x1f%B%x1e"
    out = subprocess.run(["git", "-C", str(root), "log", f"--format={fmt}", revision_range],
                         check=True, capture_output=True).stdout.decode("utf-8")
    findings: list[str] = []
    for entry in out.split("\x1e"):
        entry = entry.strip("\n")
        if not entry:
            continue
        sha, message = entry.split("\x1f", 1)
        findings += [f"commit {sha[:12]} message:{n}: {kind} {shown}"
                     for n, kind, shown in scan_text(message, terms, allow_github=True)]
    return findings


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, help="scan every file under this directory instead of tracked files")
    parser.add_argument("--commits", metavar="RANGE",
                        help="also check the messages of commits in this revision range (e.g. HEAD)")
    args = parser.parse_args(argv)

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

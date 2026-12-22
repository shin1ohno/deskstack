#!/usr/bin/env python3
"""The values that belong to one owner's hosts, read from host-local files outside the skill tree.

Two files, both in the site directory (DESKSTACK_SITE_DIR, default ~/.config/deskstack). The scripts carry no
host name, session name, repository root or issue key of their own; this module is the only reader of these
files, and it checks their shape once, here.

  site.json                  {"schema": 1, "legacy_session": "<session>", "repo_root": "<dir>",
                              "setup_checkout": "<dir>", "linear": {"team_keys": ["<KEY>", ...]}}
      Every key is optional. repo_root and setup_checkout are absolute, or "~/..." for a path under the owner
      home that the caller names (home_path). An absent file means no site values: no legacy session (an
      unqualified controller id then belongs to no session), no repository root or setup checkout (the
      placement checks that need one refuse), no team keys. A file that cannot be read, is not JSON, or holds
      an unknown key or a value of the wrong type raises SiteError: a broken site file never falls back to
      defaults silently.

  work-hosts.json            {"schema": 1, "work_hosts": ["<short host name>", ...]}
      The work-boundary overlay. boundary_of_this_host() is "personal" only when the file exists, has this
      shape and does not list this host's short name; a missing, unreadable or broken file means "work", so
      a host whose overlay is lost keeps its data on the host (remote reads, the dual mirror and s3 blobs
      stop; files or sqlite keep working). listed_work_host() is true only for a host the file names, which
      is where a personal client config is refused outright.

Standard library only.
"""
import json
import os
from pathlib import Path

SITE_DIR_ENV = "DESKSTACK_SITE_DIR"
DEFAULT_SITE_DIR = "~/.config/deskstack"
SITE_FILE = "site.json"
OVERLAY_FILE = "work-hosts.json"
SCHEMA = 1
SITE_STRINGS = ("legacy_session", "repo_root", "setup_checkout")
SITE_PATHS = ("repo_root", "setup_checkout")
WORK = "work"
PERSONAL = "personal"


class SiteError(ValueError):
    """site.json cannot be read, is not JSON, or does not have the documented shape."""


def site_dir():
    return Path(os.environ.get(SITE_DIR_ENV) or DEFAULT_SITE_DIR).expanduser()


def site_path():
    return site_dir() / SITE_FILE


def overlay_path():
    return site_dir() / OVERLAY_FILE


def short_hostname():
    return os.uname().nodename.split(".")[0].lower()


def read_site(path=None):
    """The checked site values as a dict ({} when the file is absent). Raises SiteError otherwise."""
    path = Path(path) if path is not None else site_path()
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as error:
        raise SiteError(f"site file {path} cannot be read: {type(error).__name__}") from None
    try:
        site = json.loads(raw)
    except ValueError:
        raise SiteError(f"site file {path} is not valid JSON") from None
    if not isinstance(site, dict):
        raise SiteError(f"site file {path} must be a JSON object")
    unknown = sorted(set(site) - {"schema", "linear", *SITE_STRINGS})
    if unknown:
        raise SiteError(f"site file {path} has unknown keys: {', '.join(unknown)}")
    if site.get("schema") != SCHEMA:
        raise SiteError(f"site file {path} must say \"schema\": {SCHEMA}")
    for name in SITE_STRINGS:
        if name in site and (not isinstance(site[name], str) or not site[name]):
            raise SiteError(f"site file {path}: {name} must be a non-empty string")
    for name in SITE_PATHS:
        if name in site and not (site[name].startswith("/") or site[name].startswith("~/")):
            raise SiteError(f"site file {path}: {name} must be an absolute path or start with ~/")
    if "linear" in site:
        linear = site["linear"]
        keys = linear.get("team_keys") if isinstance(linear, dict) else None
        if (not isinstance(linear, dict) or set(linear) - {"team_keys"} or not isinstance(keys, list)
                or not all(isinstance(key, str) and key for key in keys)):
            raise SiteError(f"site file {path}: linear must be {{\"team_keys\": [non-empty strings]}}")
    return site


def value(name, path=None):
    """One string value of site.json (legacy_session, repo_root, setup_checkout), or None when it is unset."""
    if name not in SITE_STRINGS:
        raise KeyError(name)
    return read_site(path).get(name)


def home_path(name, home, path=None):
    """repo_root or setup_checkout as a Path, "~/..." taken under home (the owner home the caller works for, not
    necessarily this process's HOME); None when unset."""
    if name not in SITE_PATHS:
        raise KeyError(name)
    raw = value(name, path)
    if raw is None:
        return None
    return Path(home) / raw[2:] if raw.startswith("~/") else Path(raw)


def team_keys(path=None):
    """The Linear team keys of site.json, () when unset."""
    return tuple(read_site(path).get("linear", {}).get("team_keys", ()))


def read_overlay(path=None):
    """(work hosts, None) for a well-formed overlay, else (None, why it cannot be used)."""
    path = Path(path) if path is not None else overlay_path()
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None, f"work-host overlay {path} is missing"
    except OSError as error:
        return None, f"work-host overlay {path} cannot be read: {type(error).__name__}"
    try:
        overlay = json.loads(raw)
    except ValueError:
        return None, f"work-host overlay {path} is not valid JSON"
    hosts = overlay.get("work_hosts") if isinstance(overlay, dict) else None
    if (not isinstance(overlay, dict) or set(overlay) != {"schema", "work_hosts"} or overlay["schema"] != SCHEMA
            or not isinstance(hosts, list) or not all(isinstance(host, str) and host for host in hosts)):
        return None, (f"work-host overlay {path} must be {{\"schema\": {SCHEMA}, "
                      f"\"work_hosts\": [short host names]}}")
    return frozenset(host.lower() for host in hosts), None


def boundary_of_this_host(host=None, path=None):
    """"personal" when the overlay is well formed and does not list host (default this host), else "work"."""
    hosts, _problem = read_overlay(path)
    host = (host if host is not None else short_hostname()).lower()
    return PERSONAL if hosts is not None and host not in hosts else WORK


def overlay_problem(path=None):
    """Why the overlay makes every host a work host (missing, unreadable, broken), or None when it is usable."""
    return read_overlay(path)[1]


def listed_work_host(host=None, path=None):
    """Whether a well-formed overlay names host (default this host) as a work host."""
    hosts, _problem = read_overlay(path)
    host = (host if host is not None else short_hostname()).lower()
    return hosts is not None and host in hosts

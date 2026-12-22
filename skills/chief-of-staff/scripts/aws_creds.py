#!/usr/bin/env python3
"""Role credentials for the ledger clients, standard library only (ledger design 9.1, 9.2, 11.1).

base_credentials(profile) asks the AWS CLI for the profile's credentials
(`aws configure export-credentials --profile <p> --format process`), so static keys and `aws login`
sessions both work without botocore. assume_role() calls STS AssumeRole over the query API, signed by
sigv4.py, and parses the XML answer with xml.etree. RoleSession caches the role session in a 0600 file
under a 0700 directory and refreshes it five minutes before it expires.

Attempt-scoped worker credentials (design 9.4, step M8): issue_attempt_credentials() assumes cos-ledger-worker
with the session name w.<task16>.<n> and caches the session in <state>/creds/<task>.<n>.json (0600), the file a
worker's COS_LEDGER_CREDS names. AttemptCredentials reads that file on the worker side and never refreshes it: a
worker holds no base credential, so an expired file is CredentialError("credentials_expired") and the worker's
facts wait in its outbox until the controller (or `cosl creds` on a remote worker host) renews the file.

Errors name the profile, the role and the AWS error code, never a secret. Split out of ledger_import.py
(M6); ledger_import.py re-exports these names lazily, so the Lambda bundle, which vendors ledger_import.py
but not this file, never imports it.
"""

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import sigv4

STS_VERSION = "2011-06-15"
REFRESH_MARGIN = 300
SESSION_SECONDS = 3600


class CredentialError(Exception):
    """kind is one of: unconfigured (the CLI or profile is missing), credentials_expired (the base
    credential was refused), denied (STS refused this role or session name), network."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


@dataclass(frozen=True)
class Session:
    credentials: sigv4.Credentials
    expires: float

    def fresh(self, now):
        return self.expires - REFRESH_MARGIN > now


def _epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def base_credentials(profile, run=subprocess.run, *, timeout=60):
    """The profile's credentials as the AWS CLI resolves them; never echoes the CLI's output on error.
    timeout bounds the CLI call (the dual-write mirror passes what is left of its 2 s budget)."""
    try:
        done = run(["aws", "configure", "export-credentials", "--profile", profile, "--format", "process"],
                   capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise CredentialError("unconfigured", "aws CLI not found") from None
    except subprocess.TimeoutExpired:
        raise CredentialError("network", f"export-credentials for profile {profile} timed out") from None
    if done.returncode != 0:
        stderr = done.stderr or ""
        kind = "credentials_expired" if ("expired" in stderr.lower() or "login" in stderr.lower()) else "unconfigured"
        raise CredentialError(kind, f"export-credentials failed for profile {profile} (exit {done.returncode})")
    try:
        data = json.loads(done.stdout)
        return sigv4.Credentials(data["AccessKeyId"], data["SecretAccessKey"], data.get("SessionToken"))
    except (ValueError, KeyError, TypeError):
        raise CredentialError("unconfigured", f"export-credentials for profile {profile} returned no keys") from None


def _sts_error_code(raw):
    try:
        node = ET.fromstring(raw).find(".//{*}Error/{*}Code")
        return node.text if node is not None else ""
    except ET.ParseError:
        return ""


def assume_role(base, role_arn, session_name, *, region, duration=SESSION_SECONDS,
                opener=urllib.request.urlopen, now=time.time, timeout=15):
    """STS AssumeRole signed with the base credentials. Returns a Session; raises CredentialError."""
    host = f"sts.{region}.amazonaws.com"
    url = f"https://{host}/"
    body = urllib.parse.urlencode({"Action": "AssumeRole", "Version": STS_VERSION, "RoleArn": role_arn,
                                   "RoleSessionName": session_name,
                                   "DurationSeconds": str(duration)}).encode("ascii")
    headers = sigv4.sign("POST", url, {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
                         body, region=region, service="sts", credentials=base)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        with error:
            code = _sts_error_code(error.read() or b"")
        if code in {"ExpiredToken", "InvalidClientTokenId", "SignatureDoesNotMatch"}:
            raise CredentialError("credentials_expired", f"{code} assuming {role_arn}") from None
        raise CredentialError("denied", f"{code or error.code} assuming {role_arn} as {session_name}") from None
    except (urllib.error.URLError, OSError) as error:
        raise CredentialError("network", f"STS unreachable: {getattr(error, 'reason', error)}") from None
    root = ET.fromstring(raw)
    found = {name: root.find(f".//{{*}}Credentials/{{*}}{name}") for name in
             ("AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration")}
    if any(node is None or not node.text for node in found.values()):
        raise CredentialError("denied", f"AssumeRole on {role_arn} returned no credentials")
    return Session(sigv4.Credentials(found["AccessKeyId"].text, found["SecretAccessKey"].text,
                                     found["SessionToken"].text), _epoch(found["Expiration"].text))


def _private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


class RoleSession:
    """Role credentials for one (profile, role, session name), cached in cache_path (0600)."""

    def __init__(self, profile, role_arn, session_name, *, region, cache_path=None,
                 base=base_credentials, assume=assume_role, now=time.time):
        self.profile, self.role_arn, self.session_name, self.region = profile, role_arn, session_name, region
        self.cache_path = Path(cache_path) if cache_path else None
        self._base, self._assume, self._now = base, assume, now
        self._session = None

    def _load(self):
        if not self.cache_path or not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if data.get("role") != self.role_arn or data.get("session") != self.session_name:
                return None
            return Session(sigv4.Credentials(data["access_key"], data["secret_key"], data.get("session_token")),
                           float(data["expires"]))
        except (ValueError, KeyError, TypeError, OSError):
            return None

    def _save(self, session):
        if not self.cache_path:
            return
        _private_dir(self.cache_path.parent)
        record = {"role": self.role_arn, "session": self.session_name, "expires": session.expires,
                  "access_key": session.credentials.access_key, "secret_key": session.credentials.secret_key,
                  "session_token": session.credentials.session_token}
        fd, temporary = tempfile.mkstemp(prefix=".creds-", dir=self.cache_path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(record, stream)
        os.replace(temporary, self.cache_path)

    def credentials(self, timeout=None):
        """The role's credentials: this object's, else the cache's, else a new AssumeRole. timeout (seconds)
        bounds the CLI call and the STS request when a refresh is needed; None keeps their own defaults."""
        now = self._now()
        if self._session is None or not self._session.fresh(now):
            cached = self._load()
            if cached is not None and cached.fresh(now):
                self._session = cached
            else:
                bounded = {} if timeout is None else {"timeout": max(0.1, timeout)}
                self._refresh(bounded)
        return self._session.credentials

    def refresh(self, timeout=None):
        """A new role session whatever the cache holds (the base credentials, then AssumeRole), cached like
        any other. ledger_client doctor times it against the mirror's 2 s budget."""
        self._refresh({} if timeout is None else {"timeout": max(0.1, timeout)})
        return self._session.credentials

    def _refresh(self, bounded):
        base = self._base(self.profile, **bounded)
        self._session = self._assume(base, self.role_arn, self.session_name, region=self.region, **bounded)
        self._save(self._session)


# ---------------------------------------------------------------------------------------------------------
# Attempt-scoped worker credentials (design 9.4, step M8)

WORKER_SESSION = re.compile(r"w\.([a-f0-9]{16})\.([1-9][0-9]{0,3})")
WORKER_ROLE = re.compile(r"arn:aws:iam::[0-9]{12}:role/cos-ledger-worker")
EXPIRY_SKEW = 30   # seconds: a file this close to its expiry is treated as expired (clock skew, request time)


def attempt_session_name(task_id, attempt):
    """w.<task16>.<n>: at most 2 + 16 + 1 + 4 = 23 characters (design 9.4 step 2)."""
    name = f"w.{task_id}.{attempt}"
    if type(attempt) is not int or not WORKER_SESSION.fullmatch(name):
        raise CredentialError("unconfigured", "a worker session needs a 16-hex task ID and an attempt from 1 to 9999")
    return name


def attempt_creds_path(state, task_id, attempt):
    """<state>/creds/<task>.<n>.json: outside every work tree (design 9.4 step 3)."""
    attempt_session_name(task_id, attempt)
    return Path(state) / "creds" / f"{task_id}.{attempt}.json"


def issue_attempt_credentials(config, task_id, attempt, *, state, base=base_credentials, assume=assume_role,
                              now=time.time, timeout=None):
    """Assume cos-ledger-worker as w.<task>.<n> from config's source_profile and write the attempt's credential
    file (0600, under a 0700 directory). Run by the controller host at worker-open and every 45 minutes while
    the attempt is live, or by `cosl creds` on a remote worker host from that host's own base credential.
    Returns (path, expires epoch). Raises CredentialError; nothing secret is returned or printed."""
    role = (config.get("roles") or {}).get("worker")
    if not isinstance(role, str) or not WORKER_ROLE.fullmatch(role):
        raise CredentialError("unconfigured", "config has no cos-ledger-worker role")
    for name in ("source_profile", "region"):
        if not isinstance(config.get(name), str) or not config[name]:
            raise CredentialError("unconfigured", f"config has no {name}")
    path = attempt_creds_path(state, task_id, attempt)
    session = RoleSession(config["source_profile"], role, attempt_session_name(task_id, attempt),
                          region=config["region"], cache_path=path, base=base, assume=assume, now=now)
    session.refresh(timeout)
    return path, session._session.expires


def remove_attempt_credentials(state, task_id, attempt):
    """Delete the attempt's credential file (design 9.4 step 7: the controller does it at receive or retry).
    Returns True when a file was removed."""
    try:
        attempt_creds_path(state, task_id, attempt).unlink()
        return True
    except FileNotFoundError:
        return False


class AttemptCredentials:
    """A worker's view of its attempt credential file: read, checked, never refreshed.

    credentials() raises CredentialError: unconfigured for a file that is missing its fields, is not a regular
    private (no group or other access) file or names another session than w.<task>.<n>; credentials_expired for
    a missing file or one at most EXPIRY_SKEW seconds from expiry. The worker's facts then stay queued."""

    def __init__(self, path, task_id, attempt, *, now=time.time):
        self.path, self.now = Path(path), now
        self.session_name = attempt_session_name(task_id, attempt)

    def expires(self):
        """The file's expiry (epoch seconds) or None; reads no key material into the answer."""
        try:
            return float(self._record()["expires"])
        except (CredentialError, KeyError, TypeError, ValueError):
            return None

    def _record(self):
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            raise CredentialError("credentials_expired",
                                  f"no credential file for {self.session_name}; renew it (cosl creds)") from None
        except OSError as error:
            raise CredentialError("unconfigured", f"credential file for {self.session_name}: {error.strerror}") from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise CredentialError("unconfigured", f"credential file for {self.session_name} is not a private file")
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                descriptor = None
                data = json.load(stream)
        except ValueError:
            raise CredentialError("unconfigured", f"credential file for {self.session_name} is not JSON") from None
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if not isinstance(data, dict):
            raise CredentialError("unconfigured", f"credential file for {self.session_name} is not an object")
        if data.get("session") != self.session_name:
            raise CredentialError("unconfigured", f"credential file is not for {self.session_name}")
        return data

    def credentials(self, timeout=None):
        data = self._record()
        try:
            expires = float(data["expires"])
            credentials = sigv4.Credentials(data["access_key"], data["secret_key"], data.get("session_token"))
        except (KeyError, TypeError, ValueError):
            raise CredentialError("unconfigured", f"credential file for {self.session_name} lacks fields") from None
        if expires - EXPIRY_SKEW <= self.now():
            raise CredentialError("credentials_expired",
                                  f"credentials for {self.session_name} expired; renew them (cosl creds or the "
                                  f"controller's watch) and drain")
        return credentials

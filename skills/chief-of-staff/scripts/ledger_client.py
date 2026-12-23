#!/usr/bin/env python3
"""The ledger client for personal hosts (ledger design sections 4.1, 4.4, 9, 11.1, 12; step M6).

Pieces, each usable on its own:

- read_config(): ~/.config/cos-ledger/config.json (COS_LEDGER_CONFIG in tests), rendered by the
  cos-ledger-client cookbook. "backend" is "files" (default; also when the file is absent) or "dual"; "remote",
  a service that is authoritative for the task record (remote_store.py), opens only over the inproc test transport.
  remote_config() fails closed (Unavailable "unconfigured") unless the boundary is personal, the host is
  not a work host and the URLs, roles and region have the deployed shapes.
- RemoteLedger: the function URLs, SigV4-signed as the cos-ledger-controller role (aws_creds.RoleSession).
  Every request is {"op": <name>, "v": 1, ...arguments} (lambda_handler.py). Each call is bounded by a
  deadline (2 s by default): connect, DNS, credentials and the answer all fit in it, or the call raises
  Unavailable("network"). HTTP answers map back to the seam's closed error set (Conflict, Rejected,
  SecretDetected, Unavailable) plus Forbidden.
- Breaker: a 60 s circuit breaker shared by every process of the host (<state>/breaker.json). After a
  failure no request leaves the host until it has elapsed. The remote reads honour it but trip one of their own
  (<state>/read-breaker.json): a slow read never holds back the mirror's writes.
- Outbox: <state>/outbox/<ns>-<pid>-<id>.json, one 0600 file per request, written atomically; drain()
  sends them in name order under flock(<state>/outbox/.lock). A request that the service refuses for good
  (409, 422, or a 403 from the handler) is parked under outbox/parked/ with the reason, so it never blocks the
  ones behind it. So is an entry that the function answered with an internal error (500) or busy BUSY_PARK
  times: it fails on its own content, not because the service is down. A 403 from the function URL's IAM
  layer ({"Message": "Forbidden"}: clock skew, an expired session, IAM propagation) is retryable
  (credentials_expired): it trips the breaker and the queue waits. Requests carry idempotent request ids, so
  a replay after a lost answer changes nothing on the service.
  Ordering assumption: entries of one task must reach the service in the order the files were written. The
  outbox gives that by name (time_ns at queueing, then pid), which holds unless the wall clock steps back
  between two writes or a parked entry is put back by hand. In those cases only a snapshot fallback can land
  late, and the kernel refuses one that its event log has already passed (Conflict "mirror_stale",
  ledger_core.plan_mirror), so the entry is parked and the service is never rolled back.
- Mirror: the dual write (M6). The ledger seam calls mirror.task_saved(before, after) after each files
  write of a task; the files stay authoritative. The mirror queues one request, then drains the outbox
  within what is left of the process's 2 s network budget. It never raises and never prints: a service
  failure only leaves the request queued and is reported in status-<controller>.json and by doctor.
- Skills records: the main points of a received attempt's skills report (ledger_model.skills_record_problem).
  skills_record() builds one, Mirror.skills_received() queues it for the control function, and
  RemoteLedger.skills_records() reads a month back, by the UTC month in which the attempts were created. With backend
  "remote", RemoteStore.skills_record() writes to the service directly. Nothing is queued or sent unless the config
  sets "skills_records": "on" on a personal host (skills_record_refusal); the key is a ConfigError beside another
  boundary, or a backend other than "dual" and "remote" (ledger_store.check_boundary). A record names no path, but
  the free text of an entry's reason, situation and note is sent as written. The service orders the receives of one
  attempt by received_at, to the millisecond: an earlier one changes nothing, and one time with two bodies is a 409
  that is final, so its entry stays parked and is never sent again.
- RemoteReads (M7): the read commands' task records from the read function through a read cache that the
  change feed keeps current, with the files as the fallback; selected by the config's "reads" (see the
  "Remote reads" section below).
- Blobs (M10): RemoteBlobStore keeps content-addressed blobs in the S3 bucket through the ledger service, for a
  personal host whose client config sets "blobs": {"store": "s3"} (ledger_store.blob_settings; without the option
  nothing here runs). put() asks the service to presign a PUT (blob_prepare), uploads with x-amz-checksum-sha256,
  then commits BLOB#<sha256> (blob_commit); get() asks for a presigned GET (blob_get) and refuses bytes that exceed
  the limit or do not hash to the key. blob_prepare and blob_get are not in lambda_handler.py yet (the change is
  outside this module); the inproc transport answers them with InprocS3, a test stand-in for them and the bucket.
- CLI: drain, status, doctor, refresh (the controller's session) and reads (snapshot, warm, parity, feed).

The state directory is ~/.local/state/cos-ledger (COS_LEDGER_STATE). Standard library only.
"""

import argparse
import contextlib
import gc
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import weakref

import ledger_model as model

# urllib.request (with http.client, ssl and email) and uuid are loaded by what uses them: they took 30 ms of every
# command, also of a list that sends nothing. A command that mirrors its write has them before it takes the ledger
# lock (tasks_impl.MIRROR_MODULES; urllib.request comes with aws_creds).

CONFIG_ENV = "COS_LEDGER_CONFIG"
DEFAULT_CONFIG = "~/.config/cos-ledger/config.json"
STATE_ENV = "COS_LEDGER_STATE"
DEFAULT_STATE = "~/.local/state/cos-ledger"
BACKENDS = ("files", "dual", "remote")   # remote: ledger_store.check_boundary refuses it outside the tests
PROTOCOL = 1
TIMEOUT = 2.0                 # design 12: 2 s connect timeout; here it bounds the whole call
BREAKER_SECONDS = 60          # design 12: 60 s circuit breaker
BUSY_PARK = 5                 # an entry the kernel answers busy this many times is parked
PROCESS_BUDGET = 2.0          # a command is never slowed by more than this, however many writes it makes
# design 4.4: the work hosts are named by the host-local work-host overlay that cos_site.py reads
# (~/.config/deskstack/work-hosts.json); a missing, unreadable or broken overlay makes every host a work
# host for the service (remote_config), and a host the overlay lists may hold only a work config (check_boundary).
REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")
FUNCTION_URL_HOST = r"[a-z0-9]{32}\.lambda-url\.{region}\.on\.aws"
ROLE_ARN = r"arn:aws:iam::[0-9]{12}:role/cos-ledger-{name}"
FUNCTIONS = {"control": "controller", "read": "controller"}       # function -> client role (design 9.2)
CLAIM_TRIES = 4               # claims of a lease at the epoch just learnt, while others keep claiming it
RETRYABLE = {"busy", "throttled", "network", "region", "credentials_expired", "unconfigured"}


class ConfigError(ValueError):
    """The client config cannot be read as a JSON object, or names a backend this build cannot run."""


class Forbidden(Exception):
    """HTTP 403 from the handler ({"error": "forbidden"}): the role may not call this function or operation."""


class InternalError(model.Unavailable):
    """HTTP 500 {"error": "internal"}: the handler failed on this request. Retryable like any network failure,
    but drain() counts it per entry and parks an entry that keeps failing (a poison entry)."""

    def __init__(self, detail="HTTP 500 internal"):
        super().__init__("network", detail)


def config_path():
    return Path(os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).expanduser()


def state_dir():
    return Path(os.environ.get(STATE_ENV) or DEFAULT_STATE).expanduser()


def read_config(path=None, *, host=None):
    """The client config; {"backend": "files"} when the file is absent. Raises ConfigError for a file that
    cannot be read or parsed, is not an object, or names a backend this build does not run (a host that
    a later step has moved elsewhere never silently falls back to files), and for a boundary the config or
    the host may not use (check_boundary, which also refuses backend remote outside the tests). host defaults to
    this host's short name."""
    path = Path(path) if path is not None else config_path()
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return {"backend": "files"}
    except OSError as error:
        raise ConfigError(f"ledger client config {path} cannot be read: {type(error).__name__}") from None
    try:
        config = json.loads(raw)
    except ValueError:
        raise ConfigError(f"ledger client config {path} is not valid JSON") from None
    if not isinstance(config, dict):
        raise ConfigError(f"ledger client config {path} must be a JSON object")
    backend = config.get("backend", "files")
    if backend not in BACKENDS:
        raise ConfigError(f"ledger backend {json.dumps(backend)} in {path} is not supported by this build; "
                          f"it runs {', '.join(BACKENDS)}")
    reads_mode(config, path)
    check_boundary(config, path, host)
    return config


def check_boundary(config, path, host=None):
    """The work boundary guard, shared with ledger_store.open() (ledger_store.check_boundary: an unknown
    boundary, boundary "work" with a non-local backend or any personal AWS field), then the host's own
    boundary: a host the work-host overlay lists may only use boundary "work", whatever the file says (review
    M4w N3)."""
    import ledger_store
    try:
        ledger_store.check_boundary(config, path)
    except ledger_store.ConfigError as error:
        raise ConfigError(str(error)) from None
    host = host if host is not None else hostname()
    if config.get("boundary") != "work" and site_module().listed_work_host(host):
        raise ConfigError(f"ledger client config {path}: {host} is a work host, so its boundary must be \"work\", "
                          f"not {json.dumps(config.get('boundary'))}")
    return config


def hostname():
    return os.uname().nodename.split(".")[0].lower()


def site_module():
    """scripts/cos_site.py: the work-host overlay and site.json."""
    import cos_site
    return cos_site


def remote_config(config, host=None):
    """config, checked before any credential is read or any request leaves the host (design 4.4, 9.7).
    Raises Unavailable("unconfigured") naming the first problem."""
    def refuse(reason):
        raise model.Unavailable("unconfigured", reason)

    if config.get("boundary") != "personal":
        refuse("the ledger service needs boundary personal")
    site = site_module()
    if site.boundary_of_this_host(host if host is not None else hostname()) != site.PERSONAL:
        refuse("a work host never reaches the personal ledger (%s)"
               % (site.overlay_problem() or "the work-host overlay lists this host"))
    for name in ("region", "source_profile", "session_name"):
        if not isinstance(config.get(name), str) or not config[name]:
            refuse(f"config has no {name}")
    region = config["region"]
    if not REGION.fullmatch(region):
        refuse("config region is not an AWS region name")
    urls, roles = config.get("urls"), config.get("roles")
    if not isinstance(urls, dict) or not isinstance(roles, dict):
        refuse("config has no urls or roles")
    host_pattern = FUNCTION_URL_HOST.replace("{region}", re.escape(region))
    for function in FUNCTIONS:
        url = urls.get(function)
        parts = urllib.parse.urlsplit(url if isinstance(url, str) else "")
        try:
            port = parts.port
        except ValueError:
            port = "bad"
        if (parts.scheme != "https" or parts.username or parts.password or port or parts.query
                or parts.fragment or parts.path not in ("", "/") or not re.fullmatch(host_pattern, parts.hostname or "")):
            refuse(f"{function} URL is not an https Lambda function URL in the region")
    if not re.fullmatch(ROLE_ARN.replace("{name}", "controller"), str(roles.get("controller") or "")):
        refuse("controller role is not cos-ledger-controller")
    return config


# ---------------------------------------------------------------------------------------------------------
# Transport

def _bounded(work, seconds):
    """work() in a daemon thread, waited for at most seconds. A call still running then is abandoned (every
    request is idempotent, so a late success changes nothing) and reported as Unavailable("network")."""
    box = {}

    def run():
        try:
            box["value"] = work()
        except BaseException as error:   # noqa: BLE001 - re-raised in the caller's thread
            box["error"] = error

    thread = threading.Thread(target=run, name="cos-ledger-call", daemon=True)
    thread.start()
    thread.join(max(0.0, seconds))
    if thread.is_alive():
        raise model.Unavailable("network", f"no answer within {seconds:.1f} s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _error_for(status, body):
    """The seam's error for a non-200 function URL answer (lambda_handler.py's table)."""
    kind = body.get("error") if isinstance(body, dict) else None
    if status == 403 and kind == "forbidden":
        return Forbidden(body.get("detail") or "forbidden")
    if status == 403:
        # Not the handler's answer: the function URL's IAM layer refused the signature ({"Message":
        # "Forbidden"}) - clock skew, an expired or not yet propagated session. Design 12: queue and retry.
        return model.Unavailable("credentials_expired", "HTTP 403 from the function URL")
    if status == 500 and kind == "internal":
        return InternalError()
    if status == 409:
        return model.Conflict(body.get("current_seq"), body.get("reason") or "conflict")
    if status == 422 and kind == "secret":
        return model.SecretDetected(body.get("field") or "payload")
    if status in (422, 400, 405, 413, 426):
        return model.Rejected(f"HTTP {status}: {body.get('detail') or kind or ''}".rstrip(": "))
    if status == 429 or (status == 503 and body.get("kind") == "throttled"):
        return model.Unavailable("throttled", f"HTTP {status}")
    if status == 503 and body.get("kind") in {"busy", "unconfigured", "region", "network"}:
        return model.Unavailable(body["kind"], f"HTTP {status}")
    return model.Unavailable("network", f"HTTP {status}")


def new_request_id(prefix):
    import uuid
    return f"{prefix}-{uuid.uuid4().hex}"


class RemoteLedger:
    """Operations on the function URLs (lambda_handler.py's wire format).

    credentials: an object with .credentials(timeout=None) -> sigv4.Credentials (aws_creds.RoleSession).
    opener: urllib.request.urlopen (the default) or a fake with the same (request, timeout) signature."""

    def __init__(self, config, credentials, *, opener=None, timeout=TIMEOUT, clock=time.monotonic):
        import urllib.request   # here, not in call(): that runs in a thread of its own, against a deadline
        opener = opener or urllib.request.urlopen
        self.urls, self.region = config["urls"], config["region"]
        self.credentials, self.opener, self.timeout, self.clock = credentials, opener, timeout, clock

    def call(self, function, op, *, deadline=None, **arguments):
        """POST {"op", "v": 1, ...arguments} to the function and return its result. deadline: a clock()
        value after which the call must have ended (default now + timeout)."""
        import sigv4
        if function not in self.urls:
            raise model.Unavailable("unconfigured", f"no URL for the {function} function")
        url = self.urls[function]
        payload = {"op": op, "v": PROTOCOL, **arguments}
        model.scan_secrets(arguments, "request")   # design 9.5: a blocked value never leaves the host
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        deadline = self.clock() + self.timeout if deadline is None else deadline

        def left():
            return deadline - self.clock()

        def work():
            try:
                credentials = self.credentials.credentials(timeout=left())
            except Exception as error:   # aws_creds.CredentialError; imported lazily with the session
                kind = getattr(error, "kind", None)
                if kind is None:
                    raise
                raise credential_unavailable(error) from None
            headers = sigv4.sign("POST", url, {"Content-Type": "application/json"}, data, region=self.region,
                                 service="lambda", credentials=credentials)
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with self.opener(request, timeout=max(0.05, left())) as response:
                    raw = response.read()
            except urllib.error.HTTPError as error:
                try:
                    body = json.loads(error.read() or b"{}")
                except ValueError:
                    body = {}
                finally:
                    error.close()
                raise _error_for(error.code, body if isinstance(body, dict) else {}) from None
            except (urllib.error.URLError, OSError, ValueError) as error:
                raise model.Unavailable("network", type(error).__name__) from None
            try:
                answer = json.loads(raw or b"{}")
            except ValueError:
                raise model.Unavailable("network", "the answer is not JSON") from None
            if not isinstance(answer, dict) or "result" not in answer:
                raise model.Unavailable("network", "the answer has no result")
            return answer["result"]

        if left() <= 0:
            raise model.Unavailable("network", "no time left for the call")
        return _bounded(work, left())

    # The seam's operations, as their callers need them.
    def submit(self, command, deadline=None):
        return self.call("control", "submit", command=command, deadline=deadline)

    def save(self, task_id, *, request_id, actor, lease_epoch, expected_seq, payload, deadline=None):
        """Commit one files write (files_write's payload) to a service that is authoritative for the task:
        {"task_id", "seq", "response", "replayed"}. Conflict when the seq or the lease has moved on. A resend with
        the same request_id gets the first answer."""
        return self.submit({"type": "save", "task_id": task_id, "request_id": request_id, "actor": actor,
                            "lease_epoch": lease_epoch, "expected_seq": expected_seq, "payload": payload}, deadline)

    def claim_lease(self, controller, holder="", expected_epoch=None, deadline=None, request_id=None):
        """Take the controller's lease from expected_epoch; returns the new epoch. A resend with the same request_id
        and expected_epoch gets the same epoch while that claim holds the lease, and Conflict ever after.

        Every request names both. Without expected_epoch a claim that is resent late could take back a lease that
        others have held since. A caller that names no epoch wants the lease whoever holds it: a claim from 0,
        which succeeds only for a lease never held, tells the epoch, and a new claim is made from there."""
        if expected_epoch is not None:
            return self._claim(controller, holder, expected_epoch, deadline, request_id)
        if request_id is not None:
            raise ValueError("a request_id to resend needs the expected_epoch it was sent with")
        expected = 0
        for _ in range(CLAIM_TRIES):
            try:
                return self._claim(controller, holder, expected, deadline, None)
            except model.Conflict as error:
                if error.reason != "lease_superseded" or type(error.current_seq) is not int:
                    raise
                refused, expected = error, error.current_seq
        raise refused

    def _claim(self, controller, holder, expected_epoch, deadline, request_id):
        return self.call("control", "lease", deadline=deadline, controller=controller, holder=holder,
                         expected_epoch=expected_epoch, request_id=request_id or new_request_id("lease"))["epoch"]

    def record(self, task_id, deadline=None):
        """{"task_id", "seq", "sha256", "task"}: the task with the seq it is at, the expected_seq of a save."""
        return self.call("read", "record", task_id=task_id, deadline=deadline)

    def task_list(self, after=None, limit=None, deadline=None):
        """One page of every task id, ascending: {"tasks", "next"}; next is the `after` of the next page."""
        wanted = {"after": after, "limit": limit}
        return self.call("read", "task_list", deadline=deadline,
                         **{name: value for name, value in wanted.items() if value is not None})

    def live(self, owner, deadline=None):
        """The index rows of owner's unfinished or unreported tasks, each with its task, state and seq."""
        return self.call("read", "live", owner=owner, deadline=deadline)

    def changes(self, cursor=None, deadline=None):
        """One page of the change feed from cursor: {"changes", "cursor"}."""
        return self.call("read", "changes", deadline=deadline, **({} if cursor is None else {"cursor": cursor}))

    def skills_record(self, controller, record, deadline=None):
        """Store one skills record of a task that controller owns: {"key", "existing", "applied"}. applied is false
        when a record of the attempt received at the same time or later is stored, so a resend changes nothing.
        Conflict when one receive time has two bodies; that answer is final."""
        return self.call("control", SKILLS_RECORD_OP, controller=controller, record=record, deadline=deadline)

    def skills_records(self, month, after=None, limit=None, deadline=None):
        """One page of the skills records of the attempts created in month (YYYY-MM, UTC): {"records", "next"}; next
        is the `after` of the next page, None on the last one."""
        wanted = {"after": after, "limit": limit}
        return self.call("read", "skills_records", month=month, deadline=deadline,
                         **{name: value for name, value in wanted.items() if value is not None})

    def task(self, task_id, deadline=None):
        return self.call("read", "task", task_id=task_id, deadline=deadline)

    def head(self, task_id, deadline=None):
        return self.call("read", "head", task_id=task_id, deadline=deadline)


def session_path():
    return state_dir() / "creds" / "controller.json"


def role_session(config, **options):
    """The controller role's session, cached under the state dir; its credentials() refreshes a stale one."""
    import aws_creds
    return aws_creds.RoleSession(config["source_profile"], config["roles"]["controller"], config["session_name"],
                                 region=config["region"], cache_path=session_path(), **options)


def open_remote(config, *, opener=None, host=None, session=role_session):
    """RemoteLedger for a checked config; session(config) holds its credentials."""
    if config.get("transport") == "inproc":
        return open_inproc(config)
    remote_config(config, host)
    return RemoteLedger(config, session(config), opener=opener)


# A refresh of the session (the AWS CLI, then AssumeRole) took 1.4-4.6 s on the controller host, more than a
# whole read may take. So a read only uses the cached session, and `ledger_client.py refresh` renews it in a
# process of its own, which a read starts when the session has less than REFRESH_AHEAD left.
# <state>/refresh.json (a Breaker) keeps the last start or failure and spaces the attempts BREAKER_SECONDS apart.

REFRESH_AHEAD = 900.0         # RoleSession calls a session stale 300 s before its end: 600 s to renew it unnoticed
REFRESH_SECONDS = 30.0        # the bound of the CLI call and of the STS request in a refresh outside the read path


def refresh_due():
    record = read_json(session_path())
    expires = record.get("expires") if isinstance(record, dict) else None
    return not isinstance(expires, (int, float)) or expires - time.time() < REFRESH_AHEAD


def refresh_record():
    return Breaker(state_dir() / "refresh.json")


def refresh_session(config):
    """Renew the cached session if it is due; a second caller waits for the first and finds it renewed. Returns
    whether this call renewed it; raises Unavailable when it could not."""
    import aws_creds
    if config.get("transport") == "inproc":
        return False
    remote_config(config)
    with directory_lock(session_path().parent, blocking=True):
        if not refresh_due():
            return False
        try:
            role_session(config).refresh(timeout=REFRESH_SECONDS)
        except aws_creds.CredentialError as error:
            refresh_record().trip(error.kind)
            raise credential_unavailable(error) from None
        refresh_record().reset()
        return True


def detached(*argv):
    """Run this program with argv on its own: its own session and no shared pipe, so it outlives this process,
    and whoever captures this process's output does not wait for it."""
    subprocess.Popen([sys.executable, os.path.abspath(__file__), *argv], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


class ReadSession:
    """role_session for the read path: the cached session or, at once, ReadFallback("credentials")."""

    def __init__(self, config):
        self.session = role_session(config, base=self.refuse)

    @staticmethod
    def refuse(_profile, **_options):
        raise ReadFallback("credentials", "no fresh controller session is cached; a refresh runs on its own")

    def credentials(self, timeout=None):
        if refresh_due() and refresh_record().allows():
            refresh_record().trip("started")
            detached("refresh")
        return self.session.credentials(timeout)


# ---------------------------------------------------------------------------------------------------------
# remote-inproc (design 4.6): the function URLs answered in this process by lambda_handler over a local SQLite
# store. Test-only: honoured only when COS_LEDGER_CONFIG names the config, never from the default path, so a
# host's real config cannot select it. The requests are SigV4-signed with fixed test credentials and the
# signature is verified before the handler runs, so the signing and the event parsing are exercised.
#   "transport": "inproc", "inproc_store": <sqlite path>,
#   "inproc_fail": <path>: while that file exists, every request fails as its first word says:
#                  503 (the default), 500, 429, refused (no connection) or hang (no answer).

INPROC_ACCOUNT = "123456789012"
INPROC_CALLER = None   # a test may pin the caller ARN here; None: the ARN of the config's session (inproc_caller)


def inproc_caller(config):
    """The caller ARN the function URL's IAM layer would pass for this config: aws_creds.RoleSession assumes the
    controller role with RoleSessionName = session_name, so the legacy host calls as .../<its user name> and a Mac as
    .../mac.<name> (M11). Read per request, so a test that patches INPROC_CALLER still pins it."""
    if INPROC_CALLER is not None:
        return INPROC_CALLER
    session = config.get("session_name")
    if not isinstance(session, str) or not session:
        raise model.Unavailable("unconfigured", "config has no session_name")
    return f"arn:aws:sts::{INPROC_ACCOUNT}:assumed-role/cos-ledger-controller/{session}"


class _Static:
    def __init__(self, credentials):
        self.value = credentials

    def credentials(self, timeout=None):
        return self.value


class _Reply:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def open_inproc(config):
    import io
    import sigv4
    if not os.environ.get(CONFIG_ENV):
        raise model.Unavailable("unconfigured", "the inproc transport is for tests (COS_LEDGER_CONFIG) only")
    inproc_caller(config)   # a config without a session cannot call, as remote_config refuses it
    import lambda_handler
    from item_store import SqliteItemStore
    store = SqliteItemStore(config["inproc_store"])
    credentials = sigv4.Credentials("AKIDINPROCTEST01", "inproc-test-secret", "inproc-test-token")
    functions = {url: name for name, url in config["urls"].items()}
    fail = Path(config["inproc_fail"]) if config.get("inproc_fail") else None
    legacy = site_module().value("legacy_session")   # the deployed function's CONTROLLER_LEGACY_SESSION

    def opener(request, timeout=None):
        if fail is not None and fail.exists():
            mode = (fail.read_text().split() or ["503"])[0]
            if mode == "refused":
                raise urllib.error.URLError("connection refused (inproc_fail)")
            if mode == "hang":
                time.sleep((timeout or TIMEOUT) + 1)
                raise urllib.error.URLError("timed out (inproc_fail)")
            raise urllib.error.HTTPError(request.full_url, int(mode), "inproc_fail", {},
                                         io.BytesIO(b'{"error": "unavailable", "kind": "network"}'))
        headers = {name.lower(): value for name, value in request.header_items()}
        moment = datetime_from_amz(headers["x-amz-date"])
        resigned = sigv4.sign("POST", request.full_url, {"Content-Type": headers["content-type"]}, request.data,
                              region=config["region"], service="lambda", credentials=credentials, now=moment)
        if resigned["Authorization"] != headers.get("authorization"):
            raise urllib.error.HTTPError(request.full_url, 403, "signature", {}, io.BytesIO(b'{"Message": "Forbidden"}'))
        event = {"version": "2.0", "rawPath": "/", "body": request.data.decode("utf-8"), "isBase64Encoded": False,
                 "requestContext": {"http": {"method": request.get_method()},
                                    "authorizer": {"iam": {"userArn": inproc_caller(config),
                                                           "accountId": INPROC_ACCOUNT}}}}
        answer = lambda_handler.handle(event, role=functions[request.full_url], store=store, log=lambda _line: None,
                                       account=INPROC_ACCOUNT, legacy_session=legacy)
        if answer["statusCode"] != 200:
            raise urllib.error.HTTPError(request.full_url, answer["statusCode"], "error", {},
                                         io.BytesIO(answer["body"].encode("utf-8")))
        return _Reply(answer["body"].encode("utf-8"))

    remote = RemoteLedger(config, _Static(credentials), opener=opener)
    remote.store = store
    weakref.finalize(remote, store.close)   # no caller closes a client; the real one holds nothing open
    return remote


# ---------------------------------------------------------------------------------------------------------
# Blobs (step M10; design 5.2: blobs/sha256/<aa>/<sha256>, uploaded with a presigned PUT carrying
# x-amz-checksum-sha256, which S3 checks [W21]).

BLOB_TIMEOUT = 30.0           # one transfer to or from S3; the service calls keep their 2 s bound
INPROC_S3 = "https://inproc-s3.example/"


def blob_object_key(sha256):
    return f"blobs/sha256/{sha256[:2]}/{sha256}"


def blob_checksum(sha256):
    """The x-amz-checksum-sha256 header value: the base64 of the 32-byte digest."""
    import base64
    return base64.b64encode(bytes.fromhex(sha256)).decode("ascii")


class ServicePresigner:
    """The service half of the S3 store: blob_prepare on the writing function returns {"exists": true} or
    {"url", "headers"} (a presigned PUT); blob_get on the read function returns {"url", "size"} (a presigned
    GET) or 422 "unknown blob". Both are the lambda_handler.py change M10 needs (see the task's open questions)."""

    def __init__(self, remote, write_function="control", read_function="read"):
        self.remote, self.write_function, self.read_function = remote, write_function, read_function

    def prepare(self, sha256, size):
        return self.remote.call(self.write_function, "blob_prepare", sha256=sha256, size=size)

    def locate(self, sha256):
        import ledger_store
        try:
            return self.remote.call(self.read_function, "blob_get", sha256=sha256)
        except model.Rejected as error:
            if "unknown blob" in str(error):
                raise ledger_store.BlobMissing("no blob " + sha256) from None
            raise


class RemoteBlobStore:
    """Blobs in S3 through the ledger service. Errors: ledger_store.BlobError (refused), BlobMissing,
    model.SecretDetected (a text blob with a secret-shaped string never leaves the host, design 9.5), and
    model.Unavailable (the service or S3 cannot be reached; nothing is committed)."""

    kind = "s3"

    def __init__(self, remote, presigner, *, transfer=None, write_function="control",
                 limit=None, timeout=BLOB_TIMEOUT):
        import urllib.request
        import ledger_store
        self.remote, self.presigner, self.transfer = remote, presigner, transfer or urllib.request.urlopen
        self.write_function, self.timeout = write_function, timeout
        self.limit = ledger_store.BLOB_LIMIT if limit is None else limit

    def _send(self, request):
        import ledger_store
        try:
            with self.transfer(request, timeout=self.timeout) as response:
                return _read_limited(response, self.limit + 1)
        except urllib.error.HTTPError as error:
            error.close()
            if request.get_method() == "GET" and error.code == 404:
                raise ledger_store.BlobMissing("no blob object " + request.full_url.split("?")[0]) from None
            if error.code == 400:
                raise ledger_store.BlobError(f"S3 refused the blob {request.get_method()} (HTTP 400)") from None
            raise model.Unavailable("network", f"blob {request.get_method()} HTTP {error.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise model.Unavailable("network", f"blob {request.get_method()} {type(error).__name__}") from None

    def put(self, data):
        import ledger_store
        data = bytes(data)
        ledger_store.blob_within_limit(len(data), self.limit)
        sha256 = hashlib.sha256(data).hexdigest()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None   # binary blobs are not scanned [推測 residual, design 9.5]
        if text is not None:
            model.scan_secrets(text, "blob")
        ticket = self.presigner.prepare(sha256, len(data))
        if not isinstance(ticket, dict):
            raise model.Unavailable("network", "blob_prepare answered no ticket")
        if not ticket.get("exists"):
            url, headers = ticket.get("url"), dict(ticket.get("headers") or {})
            if not isinstance(url, str) or not url.startswith("https://"):
                raise model.Unavailable("network", "blob_prepare answered no https URL")
            checksum = blob_checksum(sha256)
            if {k.lower(): v for k, v in headers.items()}.get("x-amz-checksum-sha256", checksum) != checksum:
                raise ledger_store.BlobError("blob_prepare signed another checksum")
            headers["x-amz-checksum-sha256"] = checksum
            self._send(urllib.request.Request(url, data=data, headers=headers, method="PUT"))
        self.remote.call(self.write_function, "blob_commit", sha256=sha256, size=len(data),
                         location=blob_object_key(sha256))
        return sha256

    def put_file(self, path):
        import ledger_store
        return self.put(ledger_store.read_regular(path, self.limit))

    def get(self, sha256):
        import ledger_store
        sha256 = ledger_store.blob_key(sha256)
        ticket = self.presigner.locate(sha256)
        url = ticket.get("url") if isinstance(ticket, dict) else None
        if not isinstance(url, str) or not url.startswith("https://"):
            # As put requires of blob_prepare (M10 review N6): a presigned GET is never sent in the clear.
            raise model.Unavailable("network", "blob_get answered no https URL")
        if type(ticket.get("size")) is int:
            ledger_store.blob_within_limit(ticket["size"], self.limit)
        data = self._send(urllib.request.Request(url, method="GET"))
        ledger_store.blob_within_limit(len(data), self.limit)
        return ledger_store.blob_verified(data, sha256)

    def exists(self, sha256):
        import ledger_store
        try:
            self.get(sha256)
        except ledger_store.BlobMissing:
            return False
        return True


def _read_limited(response, count):
    chunks, left = [], count
    while left > 0:
        chunk = response.read(min(left, 1 << 20))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


class InprocS3:
    """Test-only (transport inproc): stands in for the two pieces of the S3 store outside this repository, the
    service's blob_prepare/blob_get and the bucket. Objects live under config["inproc_bucket"]/<object key>. As
    S3 does [W21], a PUT whose x-amz-checksum-sha256 does not match its body is refused (400 BadDigest).
    blob_get answers only for a blob whose BLOB#<sha256> META the in-process handler has committed. blob_commit
    itself goes to the real lambda_handler through the RemoteLedger."""

    def __init__(self, bucket, store):
        self.bucket, self.store = Path(bucket), store

    def _url(self, sha256):
        return INPROC_S3 + blob_object_key(sha256) + "?X-Amz-Expires=300"

    def prepare(self, sha256, size):
        if self.store.get(*model.blob_key(sha256)) is not None and (self.bucket / blob_object_key(sha256)).is_file():
            return {"exists": True}
        return {"url": self._url(sha256), "headers": {"x-amz-checksum-sha256": blob_checksum(sha256)}}

    def locate(self, sha256):
        import ledger_store
        meta = self.store.get(*model.blob_key(sha256))
        if meta is None:
            raise ledger_store.BlobMissing("no blob " + sha256)
        return {"url": self._url(sha256), "size": meta["size"]}

    def transfer(self, request, timeout=None):
        import io
        key = urllib.parse.urlsplit(request.full_url).path.lstrip("/")
        path = self.bucket / key
        if request.get_method() == "PUT":
            body = request.data or b""
            headers = {name.lower(): value for name, value in request.header_items()}
            import base64
            if headers.get("x-amz-checksum-sha256") != base64.b64encode(hashlib.sha256(body).digest()).decode():
                raise urllib.error.HTTPError(request.full_url, 400, "BadDigest", {}, io.BytesIO(b"BadDigest"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            return _Stream(b"")
        if not path.is_file():
            raise urllib.error.HTTPError(request.full_url, 404, "NoSuchKey", {}, io.BytesIO(b"NoSuchKey"))
        return _Stream(path.read_bytes())


class _Stream(_Reply):
    def __init__(self, body):
        super().__init__(body)
        self.offset = 0

    def read(self, count=-1):
        end = len(self.body) if count is None or count < 0 else self.offset + count
        chunk = self.body[self.offset:end]
        self.offset += len(chunk)
        return chunk


def credential_unavailable(error):
    """model.Unavailable for an aws_creds.CredentialError, naming its kind once (M10 review N11: the error's own
    text already starts with the kind). "denied" maps to "unconfigured" and keeps its own word in the detail."""
    kind = {"denied": "unconfigured"}.get(error.kind, error.kind)
    return model.Unavailable(kind, getattr(error, "detail", str(error)) if kind == error.kind else str(error))


def open_blob_store(config, *, remote=None, write_function="control", read_function="read"):
    """The blob store the client config's "blobs" option selects, or None when it is unset. The s3 store needs a
    RemoteLedger (open_remote(config) when none is given: the controller's session); a worker passes its
    work-function RemoteLedger and write_function "work"."""
    import ledger_store
    settings = ledger_store.blob_settings(config)
    if settings is None:
        return None
    if settings["store"] == "local":
        return ledger_store.LocalBlobStore(settings["dir"], settings["limit"])
    if remote is None:
        remote = open_remote(config)
    if config.get("transport") == "inproc":
        if not os.environ.get(CONFIG_ENV):
            raise model.Unavailable("unconfigured", "the inproc transport is for tests (COS_LEDGER_CONFIG) only")
        shim = InprocS3(config["inproc_bucket"], remote.store)
        return RemoteBlobStore(remote, shim, transfer=shim.transfer, write_function=write_function,
                               limit=settings["limit"])
    return RemoteBlobStore(remote, ServicePresigner(remote, write_function, read_function),
                           write_function=write_function, limit=settings["limit"])


def datetime_from_amz(stamp):
    from datetime import datetime, timezone
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------------------------------------
# Local state: private files, the breaker, the outbox, the status file

def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_private(path, data, sort_keys=True):
    """Atomic 0600 JSON write (temporary file beside path, fsync, rename). Outbox entries keep their key
    order (sort_keys=False): a task snapshot's key order is part of the task.json bytes it mirrors."""
    path = Path(path)
    private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, sort_keys=sort_keys)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class Breaker:
    """A circuit breaker shared by the host's processes: after a failure, no request for `seconds`."""

    def __init__(self, path, *, seconds=BREAKER_SECONDS, now=time.time):
        self.path, self.seconds, self.now = Path(path), seconds, now

    def state(self):
        data = read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def open_until(self):
        value = self.state().get("open_until", 0)
        return value if isinstance(value, (int, float)) else 0

    def allows(self):
        return self.now() >= self.open_until()

    def trip(self, kind):
        write_private(self.path, {"open_until": self.now() + self.seconds, "kind": kind,
                                  "tripped_at": self.now()})

    def reset(self):
        if self.open_until() or self.path.exists():
            write_private(self.path, {"open_until": 0, "kind": None, "tripped_at": None})


@contextlib.contextmanager
def directory_lock(directory, blocking):
    """flock on <directory>/.lock; yields False instead of waiting when another process holds it."""
    import fcntl
    private_dir(directory)
    descriptor = os.open(Path(directory) / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


class Outbox:
    """One 0600 JSON file per queued request, sent in name order (time of queueing, then pid)."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.parked_dir = self.dir / "parked"

    def put(self, entry):
        private_dir(self.dir)
        digest = hashlib.sha256(entry["request_id"].encode()).hexdigest()[:12]
        name = f"{time.time_ns():020d}-{os.getpid():07d}-{digest}.json"
        write_private(self.dir / name, entry, sort_keys=False)
        return name

    def names(self):
        try:
            return sorted(name for name in os.listdir(self.dir) if name.endswith(".json") and not name.startswith("."))
        except FileNotFoundError:
            return []

    def parked(self):
        try:
            return sorted(name for name in os.listdir(self.parked_dir) if name.endswith(".json"))
        except FileNotFoundError:
            return []

    def read(self, name):
        return read_json(self.dir / name)

    def rewrite(self, name, entry):
        """Replace a queued entry in place (same name, so it keeps its place in the queue)."""
        write_private(self.dir / name, entry, sort_keys=False)

    def remove(self, name):
        with contextlib.suppress(FileNotFoundError):
            (self.dir / name).unlink()

    def park(self, name, reason):
        entry = self.read(name) or {}
        write_private(self.parked_dir / name, {**entry, "parked": reason}, sort_keys=False)
        self.remove(name)

    def lock(self, blocking=False):
        """flock on <outbox>/.lock; yields False instead of waiting when another drain holds it."""
        return directory_lock(self.dir, blocking)


def controller_file_name(owner):
    return "status-" + (re.sub(r"[^A-Za-z0-9._-]", "_", owner or "unknown") or "unknown") + ".json"


def drain(outbox, remote, breaker, *, deadline=None, blocking=False, clock=time.monotonic):
    """Send queued requests in order until the outbox is empty, the deadline passes, the breaker is open
    or the service fails. Returns a summary dict; never raises for a service failure."""
    summary = {"sent": 0, "replayed": 0, "parked": 0, "stopped": None}
    with outbox.lock(blocking) as held:
        if not held:
            summary.update(stopped="busy", left=len(outbox.names()))
            return summary
        for name in outbox.names():
            if deadline is not None and clock() >= deadline:
                summary["stopped"] = "budget"
                break
            if not breaker.allows():
                summary["stopped"] = "breaker"
                break
            entry = outbox.read(name)
            if not isinstance(entry, dict) or not isinstance(entry.get("arguments"), dict):
                outbox.park(name, "unreadable outbox entry")
                summary["parked"] += 1
                continue
            try:
                try:
                    result = remote.call(entry["function"], entry["op"], deadline=deadline, **entry["arguments"])
                except (model.Conflict, model.Rejected) as error:
                    if not (isinstance(entry.get("fallback"), dict) and _wants_snapshot(error)):
                        raise
                    result = remote.call(entry["function"], entry["op"], deadline=deadline, **entry["fallback"])
                    summary["resynced"] = summary.get("resynced", 0) + 1
            except model.Unavailable as error:
                breaker.trip(error.kind)
                summary["stopped"] = "unavailable:" + error.kind
                # The kernel answers busy when a write kept failing its conditions, and the handler 500 when
                # it failed on this request; either may fail every time for this entry (an index item the plan
                # does not expect, a task the kernel cannot index), and such an entry must not hold the queue.
                counter = "internal" if isinstance(error, InternalError) else "busy" if error.kind == "busy" else None
                if counter:
                    entry[counter] = entry.get(counter, 0) + 1
                    if entry[counter] >= BUSY_PARK:
                        outbox.park(name, f"Unavailable: {counter} {entry[counter]} times")
                        summary["parked"] += 1
                    else:
                        outbox.rewrite(name, entry)
                break
            except (model.LedgerError, Forbidden) as error:
                outbox.park(name, f"{type(error).__name__}: {error}")
                summary["parked"] += 1
                continue
            outbox.remove(name)
            breaker.reset()
            summary["sent"] += 1
            summary["replayed"] += bool(isinstance(result, dict) and result.get("replayed"))
    summary["left"] = len(outbox.names())
    return summary


def write_status(state, owner, backend, outbox, breaker, summary, now=time.time):
    """<state>/status-<controller>.json: what the hooks and the board read (design 11.1)."""
    path = Path(state) / controller_file_name(owner)
    previous = read_json(path, {}) or {}
    status = {"controller": owner, "backend": backend, "updated_at": now(), "outbox": len(outbox.names()),
              "parked": len(outbox.parked()), "breaker_open_until": breaker.open_until() or None,
              "last_ok": previous.get("last_ok"), "last_error": previous.get("last_error")}
    if summary.get("sent"):
        status["last_ok"] = now()
    if summary.get("stopped") and summary["stopped"] not in {"budget", "busy"}:
        status["last_error"] = {"at": now(), "kind": summary["stopped"]}
    write_private(path, status)
    return status


# ---------------------------------------------------------------------------------------------------------
# Dual write (M6)

_SPENT = {"seconds": 0.0}   # network time this process has spent on the mirror


def files_write(before, after, source):
    """(payload, snapshot payload) of one files write of a task, for the kernel's mirror and save commands
    (ledger_core._files_write): the tasks.py command's name in source, the digests of the task before ({} for a new
    one) and after, and the change model.mirror_changes finds. The second payload carries the whole task instead."""
    common = {"source": source, "before_sha256": model.task_digest(before) if before else None,
              "after_sha256": model.task_digest(after)}
    whole = {**common, "snapshot": after}
    if not before:
        return whole, whole
    try:
        changes, history = model.mirror_changes(before, after)
    except model.Rejected:   # e.g. history rewritten: let the kernel judge the whole task
        return whole, whole
    return {**common, "event": {"at": after.get("updated_at") or "", "changes": changes, "history": history}}, whole


def mirror_request(before_raw, after_raw, command):
    """The outbox entry that mirrors one files write of a task (design 13 M6), or None when the bytes did not
    change. The request is the kernel's `mirror` command (ledger_core.plan_mirror) over the control
    function's submit: the change the files write made (model.mirror_changes of the parsed before and after
    task.json), the tasks.py command's name and the before and after digests. The request id is fixed when
    the entry is queued, so every resend of the entry is idempotent (REQ#). The actor is the task's owner
    before the write (the controller that wrote it); the control function accepts it only from that
    controller's own session. `fallback` carries the whole task instead of the change; drain() sends it when
    the service lacks the task or holds it in another state."""
    if before_raw == after_raw:
        return None
    after = json.loads(after_raw)
    before = json.loads(before_raw) if before_raw else {}
    task_id, owner = after["id"], (before or after).get("owner") or ""
    request_id = new_request_id("m6")
    payload, whole = files_write(before, after, command or "unknown")

    def command_for(body, rid):
        return {"command": {"type": "mirror", "task_id": task_id, "request_id": rid, "actor": owner,
                            "payload": body}}
    entry = {"v": 1, "function": "control", "op": "submit", "request_id": request_id, "task_id": task_id,
             "owner": owner, "arguments": command_for(payload, request_id)}
    if before:
        # Its own request id: a replay of the event after a committed snapshot must not meet the snapshot's
        # REQ# digest (it finds the service already at after_sha256 and is a no-op instead).
        entry["fallback"] = command_for(whole, request_id + "-s")
    return entry


ITEM_MIRROR_OP = "item_mirror"   # the control function's operation for item metadata (home-monitor H1 adds it)
ITEM_STATUS_OWNER = "items"      # the item mirror's status file: <state>/status-items.json


def item_mirror_refusal(config, host=None):
    """None when this host may send item metadata under config, else why not (decision 18, the decision 21 guard,
    plan sections 3.2 and 4.6). The config must set "items": "metadata" with backend "dual" and boundary
    "personal", and the work-host overlay must count this host as personal: a work host, or any host whose overlay
    is missing, unreadable or broken, never sends an item, whatever the config says."""
    import ledger_store
    if config.get("items") not in ledger_store.ITEM_MIRROR_MODES:
        return "the client config does not enable the item mirror"
    if config.get("backend") != "dual" or config.get("boundary") != "personal":
        return "the item mirror needs backend dual and boundary personal"
    site = site_module()
    if site.boundary_of_this_host(host if host is not None else hostname()) != site.PERSONAL:
        return "a work host never mirrors an item (%s)" % (site.overlay_problem() or "the work-host overlay lists this host")
    return None


def item_mirror_request(event, projection):
    """The outbox entry that mirrors one item event: the control function's item_mirror operation with
    model.item_metadata, exactly the keys of model.ITEM_MIRROR_FIELDS and no text of the item."""
    request_id = new_request_id("it")
    return {"v": 1, "function": "control", "op": ITEM_MIRROR_OP, "request_id": request_id,
            "item_id": event["item_id"], "owner": ITEM_STATUS_OWNER,
            "arguments": {"request_id": request_id, "item": model.item_metadata(event, projection)}}


SKILLS_RECORD_OP = "skills_record"   # the control function's operation (lambda_handler.op_skills_record)


def skills_record_refusal(config, host=None):
    """None when this host may send skills records under config, else why not. The rule is item_mirror_refusal's, with
    "skills_records": "on" as the switch and backend "remote" beside "dual"."""
    import ledger_store
    if config.get("skills_records") not in ledger_store.SKILLS_RECORDS_MODES:
        return "the client config does not enable skills records"
    if config.get("backend") not in ledger_store.SKILLS_RECORDS_BACKENDS or config.get("boundary") != "personal":
        return "skills records need backend dual or remote and boundary personal"
    site = site_module()
    if site.boundary_of_this_host(host if host is not None else hostname()) != site.PERSONAL:
        return "a work host never sends a skills record (%s)" % (site.overlay_problem()
                                                                 or "the work-host overlay lists this host")
    return None


def skills_record(task, attempt, report, counts, received_at=None, host=None):
    """The skills-record-v1 of one received attempt of task (ledger_model.skills_record_problem).

    attempt is its record in task["attempts"], report the parsed skills-report-<n>.json (None without one) and counts
    what the report's validation returned (None when it did not pass). received_at is a datetime, now by default; the
    service orders the receives of one attempt by it, so it is written to the millisecond. What names a path stays
    out: an entry's `path`, the directory of its `question`, a waiver's `owner` and `refused`."""
    from datetime import datetime, timezone
    gate = attempt.get("skills_gate") or {}
    report = report if isinstance(report, dict) else {}
    line_sha, entries = report.get("line_sha"), report.get("entries")
    return {"schema": model.SKILLS_RECORD_SCHEMA, "task_id": task["id"], "attempt": attempt["number"],
            "attempt_created_at": attempt["created_at"],
            "received_at": (received_at or datetime.now(timezone.utc)).isoformat(timespec="milliseconds"),
            "line_sha": line_sha if isinstance(line_sha, str) and model.SHA256.fullmatch(line_sha) else None,
            "host": host if host is not None else hostname(), "gate": gate.get("state"),
            "waivers": [{key: waiver[key] for key in model.SKILLS_WAIVER_KEYS} for waiver in gate.get("waivers") or []],
            "counts": counts,
            "entries": [_skills_entry(entry) for entry in entries] if isinstance(entries, list) else []}


def _skills_entry(entry):
    if not isinstance(entry, dict):
        return entry   # skills_record_request refuses the record
    kept = {key: value for key, value in entry.items() if key in model.SKILLS_ENTRY_KEYS}
    if isinstance(kept.get("question"), str):
        kept["question"] = os.path.basename(kept["question"])
    return kept


def skills_record_request(controller, record):
    """The outbox entry that stores record for controller, the task's owner. Raises Rejected or SecretDetected for a
    record that the service would refuse: a refused request is parked, and a parked one sends every remote read of
    this host to the files."""
    model.skills_record_item(record)
    return {"v": 1, "function": "control", "op": SKILLS_RECORD_OP, "request_id": new_request_id("sk"),
            "task_id": record["task_id"], "owner": controller,
            "arguments": {"controller": controller, "record": record}}


def _wants_snapshot(error):
    if isinstance(error, model.Conflict):
        return error.reason == "mirror_diverged"
    return isinstance(error, model.Rejected) and "unknown task" in str(error)


class Mirror:
    """The dual write behind the ledger seam: files first (the caller already wrote them), then the service.

    task_saved() never raises and never prints; every failure ends in the outbox and the status file."""

    def __init__(self, config, *, state=None, remote_factory=None, clock=time.monotonic, now=time.time,
                 budget=PROCESS_BUDGET, spent=None):
        self.config = config
        self.state = Path(state) if state is not None else state_dir()
        self.outbox = Outbox(self.state / "outbox")
        self.breaker = Breaker(self.state / "breaker.json", now=now)
        self.remote_factory = remote_factory or (lambda: open_remote(config))
        self.clock, self.now, self.budget = clock, now, budget
        self.spent = _SPENT if spent is None else spent
        self.last = None

    def task_saved(self, before_raw, after_raw, command=None):
        try:
            request = mirror_request(before_raw, after_raw, command)
            if request is None:
                return None
            self.outbox.put(request)
            self.last = self._drain(request.get("owner"))
            return self.last
        except Exception as error:   # noqa: BLE001 - files are authoritative; the mirror never fails a command
            self.last = {"stopped": "error:" + type(error).__name__}
            with contextlib.suppress(Exception):
                write_private(self.state / "mirror-error.json", {"at": self.now(), "error": type(error).__name__})
            return self.last

    def item_saved(self, event, projection, host=None):
        """Mirror the metadata of one item write (plan section 4.6): queue item_mirror_request and drain, as
        task_saved does. Sends nothing, and returns {"stopped": "refused", ...}, unless item_mirror_refusal finds
        nothing wrong for this config on this host. Never raises and never prints."""
        try:
            refusal = item_mirror_refusal(self.config, host)
            if refusal is not None:
                self.last = {"stopped": "refused", "reason": refusal}
                return self.last
            self.outbox.put(item_mirror_request(event, projection))
            self.last = self._drain(ITEM_STATUS_OWNER)
            return self.last
        except Exception as error:   # noqa: BLE001 - the local item log is authoritative; the mirror never fails a write
            self.last = {"stopped": "error:" + type(error).__name__}
            with contextlib.suppress(Exception):
                write_private(self.state / "mirror-error.json", {"at": self.now(), "error": type(error).__name__})
            return self.last

    def skills_received(self, controller, record, host=None):
        """Queue the skills record of an attempt that controller has just received. Call it after the task's write, so
        that the service knows the attempt when the record arrives. Sends no request: the next drain takes the record
        along. Queues nothing, and returns {"stopped": "refused", ...}, unless skills_record_refusal finds nothing
        wrong for this config on this host. Never raises and never prints."""
        try:
            refusal = skills_record_refusal(self.config, host)
            if refusal is not None:
                self.last = {"stopped": "refused", "reason": refusal}
                return self.last
            self.outbox.put(skills_record_request(controller, record))
            self.last = {"stopped": "queued", "left": len(self.outbox.names())}
            return self.last
        except Exception as error:   # noqa: BLE001 - the task's record is written; this one never fails a receive
            self.last = {"stopped": "error:" + type(error).__name__, "reason": str(error)}
            with contextlib.suppress(Exception):
                write_private(self.state / "mirror-error.json", {"at": self.now(), "error": type(error).__name__})
            return self.last

    def _drain(self, owner):
        left = self.budget - self.spent["seconds"]
        summary = {"sent": 0, "replayed": 0, "parked": 0, "stopped": "budget"}
        if left > 0 and self.breaker.allows():
            started = self.clock()
            try:
                remote = self.remote_factory()
            except model.Unavailable as error:
                remote = None
                summary["stopped"] = "unavailable:" + error.kind
            if remote is not None:
                summary = drain(self.outbox, remote, self.breaker, deadline=started + left, clock=self.clock)
            self.spent["seconds"] += self.clock() - started
        elif not self.breaker.allows():
            summary["stopped"] = "breaker"
        summary.setdefault("left", len(self.outbox.names()))
        write_status(self.state, owner, self.config.get("backend"), self.outbox, self.breaker, summary, self.now)
        return summary


# ---------------------------------------------------------------------------------------------------------
# Remote reads (M7, design 13 and 7.2)
#
# The client config's "reads" selects where the read commands (tasks.py list, prs and linear-audit,
# reconcile-scan.py, pr_gate.py sweep, board.rb and watch.py run) take their task records from:
#   "files"  (default, also when absent): the files, as before M7;
#   "remote": the read function, for the ledger root the config names; allowed only with backend "dual", so
#             the files stay authoritative and every read can fall back to them. Rollback: drop "reads".
# A remote read answers from a read cache, one file <state>/read-cache/cache.jsonl (CacheFile below), that the
# change feed keeps current: each read first asks `changes` since its cursor and drops the cached tasks the feed
# names, then fetches every requested task the cache lacks with `task`. The `changes` request is sent first and
# answered while the cache file is parsed and the task files are lstat-ed, so a read costs the longer of the two,
# not their sum. (Earlier the cache was one file per task: parsing 1,102 of them took 366 ms at p50, one
# file of the same records 128 ms.)
# A read for one owner (RemoteReads.only; tasks.py list) parses only that owner's records, and while every cached
# record still has its file's fingerprint it sends no request at all before it answers: the files have decided
# the answer, whatever the feed would say. Its `changes` request follows in a process of its own (feed_later,
# `reads feed`) once the caller has printed the answer, and brings the cache up to the feed for the next read. If
# any record has to be fetched, the request goes out before the answer, as for every other read.
# Such a read does not even open the cache while ledger_store's owner index decides whose each task is: the owner's
# files answer (reads.json: source "files", reason "index"), also with a breaker open or the outbox filled, and the
# `changes` request follows as above unless one of those would stop it (answered_by_index).
# The files answer instead (RemoteReads raises ReadFallback) when:
#   - the host's breaker is open (a recent failure of the mirror) or the reads' own (READ_BREAKER: a recent failure
#     of a read);
#   - the outbox holds a request or a parked one: the service is behind the files;
#   - a request fails, or the read's first request is not answered: this trips the reads' breaker. That request may
#     take twice READ_CALL_TIMEOUT: a function that was idle took 570 ms and more, the others 120;
#   - the whole read exceeds READ_BUDGET, also when that cuts a request short ("budget"): no breaker trips, and
#     what was fetched stays cached for the next read;
#   - no fresh controller session is cached ("credentials"): ReadSession starts its refresh and the read goes on
#     without it;
#   - the feed cursor is older than the feed keeps (2 days: `changes` answers refresh): the cache is dropped;
#   - the cache file is torn or corrupt ("corrupt"): it is replaced by an empty cache, which the next read fills;
#   - the service answers anything unexpected.
# Every record is checked against its task.json before it is served (the files are authoritative, and the
# service can be behind them with an empty outbox: a process killed between the files write and Outbox.put, a
# mirror error that Mirror.task_saved swallows, an out-of-band edit or restore; or ahead of them). A record
# fetched from the service is cached only when it equals the file's parsed content, together with the file's
# fingerprint (dev, inode, size, mtime_ns, ctime_ns, from fstat of the descriptor that read it); a cached record
# is served only while a no-follow lstat of task.json still gives that fingerprint, else it is fetched and
# compared again. A task whose file differs from the service, cannot be parsed or is not a regular file is left
# out of the answer and listed in RemoteReads.missing (and .diverged); so is a task the service does not know
# (never mirrored: the kernel refuses an ownerless task, for one). The callers read those tasks from their
# files, so every answer equals the files' answer.
# A task that is not answered within READ_CALL_TIMEOUT, by a service that did answer this read before, is slow,
# and no sign of an outage: the service projects a task from all its events, so a task with a long history always
# takes longer (125 events: 520 ms; it stopped every remote read of 2026-12-15 on the controller host, 60 s at a
# time). Its file answers, no breaker trips, and the cache keeps that for SLOW_TTL, so the next reads do not wait
# for it.
# `reads warm` gives such a task WARM_CALL_TIMEOUT; once cached it is served like any other until it changes.
# That the service does not know a task is cached too, or each read would ask for every such task again (285 of
# them on the controller host). The feed drops the entry when the mirror registers the task.
# ledger_import registers tasks without a feed item, so an entry older than UNKNOWN_TTL is asked again: one per
# read, since entries written together also expire together, and the file answers for the others meanwhile.
# The same goes for a slow task, and neither is asked again by a read that has less than READ_CALL_TIMEOUT left.
# `reads warm` fills the cache in one go: it asks again for what a slow or failed request left out, until
# everything is cached, its time is over or WARM_GIVE_UP requests in a row have failed.
# The cache directory is a plain 0700 directory checked with lstat: a link or other file there makes the
# read fall back (reason "cache") and nothing is removed, created or chmodded through it. The cache file is
# opened with O_NOFOLLOW (a link there counts as no cache, and the next write replaces the link itself), and
# written whole, 0600, to a temporary file renamed over it, under the cache's flock: a reader sees the old file
# or the new one, and two reads never write at once. A read that changed nothing writes nothing.
# The cache of one file per task (read-cache/tasks/ and read-cache/cursor.json) is migrated by the first read
# that finds no cache file: its entries and cursor move into the file, and only then are the old names of the
# cache's own shape removed. An old tasks/ that is not a plain directory is left alone, never followed.
# Each read records its source in <state>/reads.json ({"last": ..., "commands": {<command>: ...}}). watch.py
# run also writes feed-<controller>.json, which the hooks read (hooks/cos-watch-status.rb) without starting a
# process or touching the network.

READ_MODES = ("files", "remote")
READ_CALL_TIMEOUT = 0.5       # one read request: answered within this or abandoned
WARM_CALL_TIMEOUT = 2.0       # the same for `reads warm`, which nobody waits for
READ_BUDGET = 1.0             # one read, all of its requests: within this or the files answer it
READ_CACHE = "read-cache"
CACHE_FILE = "cache.jsonl"
CACHE_VERSION = 1
CACHE_FILE_LIMIT = 256 * 1024 * 1024   # a cache file larger than this counts as no cache (1,111 tasks: 10.4 MB)
FEED_SWITCH = 0.0005          # the switch interval while the feed's request and the cache parse share the GIL
WARM_SAVE_SECONDS = 10.0      # `reads warm` saves what it fetched this often, so a killed warm keeps most of it
READ_BREAKER = "read-breaker.json"
UNKNOWN_TTL = 86400           # how long the service's "unknown task" is good for
SLOW_TTL = 3600               # how long a task stays with its file after a read waited for it in vain
WARM_GIVE_UP = 10             # failed requests in a row that end `reads warm`
FEED_PAGES = 4                # `changes` calls per read before it gives up catching up
READ_ENTRY_LIMIT = 4 * 1024 * 1024   # a cache entry or task.json larger than this is not read here
# A cached line's kind (a service record, or the file's own under "local"), id and top-level owner. The lines are
# json.dumps output of records that start with id, perhaps slug, and owner; any other line is parsed instead.
CACHED_OWNER = re.compile(rb'\{("(?:unknown_at|slow_at)": [0-9.]+, "local": \{)?"task": \{"id": "([0-9a-f]{16})", '
                          rb'(?:"slug": "[^"\\]*", )?"owner": ("(?:[^"\\]|\\.)*")')
LINEAR_KEY = b'"linear": '
LINEAR_PAIR = re.compile(rb'"linear": (?:null|\{"child": "[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*", '
                         rb'"parent": "[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*")')
CACHE_NAME = re.compile(r"\.?[0-9a-f]{16}\.json(\.[A-Za-z0-9_]+)?")   # an old entry or its _write_cache temp file


class ReadFallback(Exception):
    """The service cannot answer this read now; the caller reads the files. reason is one word."""

    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


class SlowAnswer(model.Unavailable):
    """No answer in time to one request, from a service that has answered this read before."""


def reads_mode(config, path="the client config"):
    """config's "reads": "files" (default) or "remote", which needs backend "dual"; else ConfigError."""
    mode = config.get("reads", "files")
    if mode not in READ_MODES:
        raise ConfigError(f"ledger reads {json.dumps(mode)} in {path} is neither \"files\" nor \"remote\"")
    if mode == "remote" and config.get("backend", "files") != "dual":
        raise ConfigError(f"ledger reads \"remote\" in {path} needs backend \"dual\" (the files stay authoritative)")
    return mode


def service_identity(config):
    """Names the service and the ledger root of a config: what one service said is never used for another."""
    basis = {"urls": config.get("urls"), "region": config.get("region"), "transport": config.get("transport"),
             "inproc_store": config.get("inproc_store"), "ledger_root": str(ledger_root(config))}
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()[:16]


def ledger_root(config):
    """The ledger root config names (ledger_store.ledger_root_of: its "ledger_root", else the default place)."""
    import ledger_store
    return ledger_store.ledger_root_of(config)


def task_ids(root):
    """The ids of the tasks the files hold, in the order FileStore.iter_tasks reads them."""
    import ledger_store
    return sorted(ledger_store.task_dir_names(root))


def feed_file_name(owner):
    return "feed-" + controller_file_name(owner)[len("status-"):]


def plain_private_dir(path):
    """path as a plain 0700 directory, created if absent; ReadFallback("cache") when it is a link or anything
    else. Checked with lstat, so nothing is created or chmodded through a link."""
    path = Path(path)
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ReadFallback("cache", f"{path} is not a plain directory")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)   # a real directory (lstat above), not a link target
    return path


def read_plain(path, limit=READ_ENTRY_LIMIT):
    """(bytes, fingerprint) of a regular file opened without following a link; None for anything else."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(data) > limit:
        return None
    return data, fingerprint(after)


def fingerprint(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def linear_is_plain(line):
    """Whether every "linear" object in a cached line has two well-formed identifiers. tasks.py refuses a ledger
    in which one has not, also another owner's, so such a record is never left out unparsed."""
    at = line.find(LINEAR_KEY)
    while at >= 0:
        if not LINEAR_PAIR.match(line, at):
            return False
        at = line.find(LINEAR_KEY, at + 1)
    return True


def lstat_fingerprint(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return fingerprint(info) if stat.S_ISREG(info.st_mode) else None


def read_plain_json(path, default=None):
    found = read_plain(path)
    if found is None:
        return default
    try:
        return json.loads(found[0].decode("utf-8"))
    except ValueError:
        return default


def _write_cache(path, data):
    """Atomic 0600 write without fsync: a torn cache file is only re-fetched."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_bytes(path, data):
    """Atomic 0600 write of data without fsync (_write_cache for bytes)."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class CacheCorrupt(ValueError):
    """The cache file is not one CacheFile.dump wrote whole."""


class CacheFile:
    """The read cache in one file of lines, each `<key>\\t<JSON>\\n`:

        head\\t{"version": 1, "identity": ..., "cursor": ...}
        <task id>\\t{"task": {...}, "file": [fingerprint]} | {"unknown_at": t} | {"slow_at": t}   (any number)
        end\\t<the number of task lines>

    A file without its end line, with another count, a line that is not of this shape or a task id twice is
    torn or corrupt (load raises CacheCorrupt). The task lines are kept as the bytes read and parsed only when
    asked for (entry), so a write reuses the bytes of every entry it did not change."""

    def __init__(self, head=None, raw=None):
        self.head = head or {}
        self.raw = raw if raw is not None else {}   # task id -> the entry's JSON bytes
        self.parsed = {}                            # task id -> the entry, once parsed

    @classmethod
    def load(cls, data):
        lines = data.split(b"\n")
        if len(lines) < 3 or lines.pop() != b"":
            raise CacheCorrupt("no end line")
        key, tab, value = lines[0].partition(b"\t")
        try:
            head = json.loads(value) if key == b"head" and tab else None
            key, tab, value = lines[-1].partition(b"\t")
            count = json.loads(value) if key == b"end" and tab else None
        except ValueError:
            raise CacheCorrupt("the head or end line is not JSON") from None
        if not isinstance(head, dict) or head.get("version") != CACHE_VERSION:
            raise CacheCorrupt("no head line of this version")
        if count != len(lines) - 2:
            raise CacheCorrupt(f"the end line counts {count!r} entries, the file holds {len(lines) - 2}")
        raw = {}
        for line in lines[1:-1]:
            key, tab, value = line.partition(b"\t")
            name = key.decode("ascii", "replace")
            if not tab or not TASK_ID.fullmatch(name) or name in raw:
                raise CacheCorrupt("a line that is no entry")
            raw[name] = value
        return cls(head, raw)

    @staticmethod
    def peek(data):
        """The head of a cache file from its first line alone; None when that is no head of this version."""
        key, tab, value = data[:data.find(b"\n")].partition(b"\t")
        try:
            head = json.loads(value) if key == b"head" and tab else None
        except ValueError:
            return None
        return head if isinstance(head, dict) and head.get("version") == CACHE_VERSION else None

    def dump(self):
        parts = [b"head\t", json.dumps(self.head, ensure_ascii=False).encode("utf-8"), b"\n"]
        for name, value in self.raw.items():
            parts += (name.encode("ascii"), b"\t", value, b"\n")
        parts += (b"end\t", str(len(self.raw)).encode("ascii"), b"\n")
        return b"".join(parts)

    def entry(self, task_id):
        """The entry of task_id as a dict; {} when absent or not a JSON object."""
        if task_id in self.parsed:
            return self.parsed[task_id]
        value = self.raw.get(task_id)
        if value is None:
            return {}
        try:
            entry = json.loads(value)
        except ValueError:
            entry = None
        if not isinstance(entry, dict):   # the read fetches it again and replaces the line
            return {}
        self.parsed[task_id] = entry
        return entry

    def put(self, task_id, entry):
        self.raw[task_id] = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        self.parsed[task_id] = entry

    def drop(self, task_id):
        found = self.raw.pop(task_id, None) is not None
        self.parsed.pop(task_id, None)
        return found


class RemoteReads:
    """Task records from the read function, through the feed-kept read cache (see above)."""

    Fallback = ReadFallback

    def __init__(self, config, *, state=None, remote_factory=None, clock=time.monotonic, now=time.time,
                 budget=READ_BUDGET, call_timeout=READ_CALL_TIMEOUT):
        self.config = config
        self.state = Path(state) if state is not None else state_dir()
        self.cache = self.state / READ_CACHE
        self.file = self.cache / CACHE_FILE
        self.fresh = False   # `reads warm --fresh`: start from an empty cache
        self.outbox = Outbox(self.state / "outbox")
        self.breaker = Breaker(self.state / "breaker.json", now=now)
        self.read_breaker = Breaker(self.state / READ_BREAKER, now=now)
        self.remote_factory = remote_factory or (lambda: open_remote(config, session=ReadSession))
        self.remote = None
        self.clock, self.now, self.budget, self.call_timeout = clock, now, budget, call_timeout
        self.root = ledger_root(config)
        self.calls = 0
        self.missing, self.diverged, self.slow = [], [], []
        # task id -> its task.json's record, for missing tasks whose file the cache holds parsed
        self.local_records = {}
        self.stats = {}   # task id -> the lstat of its task.json that found it (ledger_store.task_dir_stats)
        self.last = None
        self.owner = None    # see only()
        self.later = False   # whether the last read left its feed request to feed_later()

    def identity(self):
        """What the cache was filled from: another service or ledger root starts an empty cache."""
        return service_identity(self.config)

    # --- the reads --------------------------------------------------------------------------------------

    def tasks(self, ids, command=None, stats=None, scan=None):
        """{id: task} for every id the service knows (the others are in self.missing, and in self.local_records when the
        cache holds their file's record); raises ReadFallback. stats: {id: os.lstat of its task.json} from the
        scan that found the ids, so they are not lstat-ed twice. scan: instead of ids and stats, a function that
        returns such stats (ledger_store.task_dir_stats), called while the feed's request is answered; the ids
        are then its keys in order. Within only(owner), the tasks left out are also removed from that mapping."""
        self.stats = stats or {}
        try:
            return self._read(command, lambda deadline: self._tasks(None if scan else list(ids), deadline, scan))
        finally:
            self.stats = {}

    @contextlib.contextmanager
    def only(self, owner):
        """tasks(scan=...) in here may leave out tasks whose top-level owner is another; some may still come back."""
        self.owner = json.dumps(owner, ensure_ascii=False).encode("utf-8", "surrogatepass")
        try:
            yield self
        finally:
            self.owner = None

    def feed_later(self):
        """Send the feed request that the last read left out, in a process of its own. Call it once the answer is
        out and the ledger lock is released."""
        if self.later:
            self.later = False
            with contextlib.suppress(OSError):   # the next read that needs the feed asks for it itself
                detached("reads", "feed", "--root", str(self.root))

    def answered_by_index(self, command, count):
        """Record a read that the owner's task files answered without this reader, and leave its feed request to
        feed_later(), which is the only one to bring the cache up to the feed then."""
        self.later = (self.breaker.allows() and self.read_breaker.allows()
                      and not self.outbox.names() and not self.outbox.parked())
        outcome = {"command": command, "source": "files", "reason": "index", "detail": None, "count": count,
                   "calls": 0}
        if self.later:
            outcome["feed"] = "later"
        self._note(command, outcome)

    def feed(self, command=None):
        """What feed_later runs: bring the cache up to the feed and to the files. Returns the tasks fetched."""
        return self._read(command, self._catch_up)

    def warm(self, ids, command=None):
        """tasks() for filling the cache: slow and failed requests are asked again, and every old "unknown task"."""
        return self._read(command, lambda deadline: self._fill(list(ids), deadline), filling=True)

    def record_feed(self, owner):
        """feed-<controller>.json in the client state: the source of the last read, for the hooks."""
        last = self.last or {}
        record = {"controller": owner, "at": self.now(), "source": last.get("source"), "reason": last.get("reason"),
                  "stale": last.get("source") != "remote"}
        with contextlib.suppress(Exception):
            self._state_dir()
            _write_cache(self.state / feed_file_name(owner), record)
        return record

    # --- machinery --------------------------------------------------------------------------------------

    def _call(self, op, deadline, **arguments):
        if self.remote is None:   # made on the first request (_tasks makes it before its thread starts)
            self.remote = self.remote_factory()
        left = deadline - self.clock()
        if left <= 0:
            raise ReadFallback("budget", f"no time left before {op}")
        self.calls += 1
        self.asking = f"{op} {arguments.get('task_id', '')}".strip()
        first = not self.answered and not self.filling   # it may have to start an idle function
        given = min(self.patience * (2 if first else 1), left)
        ends = self.clock() + given
        try:
            answer = self.remote.call("read", op, deadline=ends, **arguments)
        except model.Unavailable as error:
            late = self.clock() >= ends
            if late and given < self.patience:   # cut short by this read's budget: no fault of the service
                raise ReadFallback("budget", f"no answer to {op} in the {left:.1f} s left") from None
            self.failures += 1
            if late and self.answered:
                raise SlowAnswer(error.kind, f"no answer within {given:.1f} s") from None
            raise
        except model.Rejected:
            self.failures = 0
            raise
        self.failures, self.answered = 0, True
        return answer

    def _read(self, command, work, filling=False):
        started = self.clock()
        deadline = started + self.budget
        self.calls, self.missing, self.diverged, self.slow, self.local_records = 0, [], [], [], {}
        self.failures, self.answered = 0, False   # requests since the last answer; whether there was any
        self.asking = None
        self.patience = WARM_CALL_TIMEOUT if filling else self.call_timeout
        self.filling, self.rechecked, self.later = filling, False, False
        outcome = {"command": command, "source": "remote", "reason": None, "detail": None}
        try:
            for breaker in (self.breaker,) if filling else (self.breaker, self.read_breaker):
                if not breaker.allows():
                    raise ReadFallback("breaker", f"{breaker.path.name} open until {breaker.open_until():.0f}")
            if self.outbox.names() or self.outbox.parked():
                raise ReadFallback("outbox", "the service is behind the files")
            with self._locked(deadline):
                try:
                    result = work(deadline)
                finally:
                    with contextlib.suppress(OSError):   # the answer stands; the next read fetches again
                        self._save()   # also what a read that falls back fetched, for the next read
                    # The next read loads the file again. Holding the parsed cache past the read only made the
                    # interpreter's exit slower: it tore the 1,111 parsed records down at shutdown (100 ms).
                    self.store, self.seen = None, {}
            outcome.update(count=len(result), missing=len(self.missing), missing_ids=self.missing[:20],
                           diverged=len(self.diverged), diverged_ids=self.diverged[:20], slow_ids=self.slow[:20])
            if self.later:
                outcome["feed"] = "later"
            return result
        except ReadFallback as fallback:
            outcome.update(source="files", reason=fallback.reason, detail=fallback.detail)
            raise
        except model.Unavailable as error:
            # A slow answer stops `reads warm` only after WARM_GIVE_UP in a row: then the service is silent.
            reason = "slow" if isinstance(error, SlowAnswer) and not filling else "unavailable"
            if reason == "unavailable":
                self.read_breaker.trip(error.kind)
            outcome.update(source="files", reason=reason, detail=f"{error} ({self.asking})"[:200])
            raise ReadFallback(reason, error.kind) from None
        except model.Rejected as error:
            reason = "missing" if "unknown task" in str(error) else "refused"
            outcome.update(source="files", reason=reason, detail=str(error)[:200])
            raise ReadFallback(reason, str(error)) from None
        except Exception as error:   # noqa: BLE001 - the files answer whatever the service did
            outcome.update(source="files", reason="error", detail=type(error).__name__)
            raise ReadFallback("error", type(error).__name__) from None
        finally:
            outcome.update(ms=round((self.clock() - started) * 1000, 1), calls=self.calls)
            self._note(command, outcome)

    def _note(self, command, outcome):
        """Keep outcome as the last read, here and in reads.json."""
        outcome["at"] = self.now()
        self.last = outcome
        with contextlib.suppress(Exception):
            self._state_dir()
            record = read_plain_json(self.state / "reads.json", {}) or {}
            commands = record.get("commands") if isinstance(record.get("commands"), dict) else {}
            commands[str(command)] = outcome
            _write_cache(self.state / "reads.json", {"last": outcome, "commands": commands})

    @contextlib.contextmanager
    def _locked(self, deadline):
        """flock on the cache; ReadFallback("busy") when another read holds it past the deadline. The cache file
        is loaded under it (_load) and written under it (_save)."""
        import fcntl
        self._state_dir()
        plain_private_dir(self.cache)
        descriptor = os.open(self.cache / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        self.store, self.cursor, self.changed, self.migrated, self.seen = None, None, False, None, {}
        try:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if self.clock() >= deadline:
                        raise ReadFallback("busy", "another read holds the read cache") from None
                    time.sleep(0.005)
            yield
        finally:
            os.close(descriptor)

    def _state_dir(self):
        """The client state directory: created 0700 like the mirror's (private_dir) when absent, and a link
        there is refused rather than followed."""
        if not os.path.lexists(self.state):
            private_dir(self.state)
        if os.path.islink(self.state) or not self.state.is_dir():
            raise ReadFallback("cache", f"{self.state} is not a plain directory")
        return self.state

    def _load(self, found=False):
        """The cache file (found: its read_plain result, when already read) into self.store; the cursor is None
        when the cache is empty or another service's. A missing file is migrated from the old one-file-per-task
        cache when there is one. A torn or corrupt file is replaced by an empty cache and this read falls back
        (reason "corrupt")."""
        if found is False:
            found = read_plain(self.file, CACHE_FILE_LIMIT)
        if found is None:   # absent, a link or not a regular file: no cache
            self.store = self._migrate() or CacheFile()
        else:
            try:
                self.store = CacheFile.load(found[0])
            except CacheCorrupt as error:
                self.store, self.changed = CacheFile(), True
                raise ReadFallback("corrupt", f"{CACHE_FILE}: {error}") from None
        self.cursor = self._cursor_of(self.store.head)

    def _cursor_of(self, head):
        return head.get("cursor") if head.get("identity") == self.identity() and not self.fresh else None

    def _migrate(self):
        """The old cache (read-cache/tasks/<id>.json and read-cache/cursor.json) as a CacheFile, None when there
        is none. Its names are removed by _save once the file holds them."""
        old = self.cache / "tasks"
        try:
            info = os.lstat(old)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):   # a link or anything else: never followed, left as it is
            return None
        store = CacheFile(read_plain_json(self.cache / "cursor.json", {}) or {})
        store.head = {"version": CACHE_VERSION, "identity": store.head.get("identity"),
                      "cursor": store.head.get("cursor")}
        for name in sorted(os.listdir(old)):
            if name.endswith(".json") and TASK_ID.fullmatch(name[:-5]):
                entry = read_plain_json(old / name)
                if isinstance(entry, dict):
                    store.put(name[:-5], entry)
        self.changed, self.migrated = True, old
        return store

    def _save(self):
        """Write the cache file when this read changed it: whole, 0600, renamed over the old one."""
        if self.store is None or not self.changed:
            return
        self.store.head = {"version": CACHE_VERSION, "identity": self.identity(), "cursor": self.cursor}
        _write_bytes(self.file, self.store.dump())
        self.changed = False
        if self.migrated is not None:
            self._remove_old(self.migrated)
            self.migrated = None

    def _remove_old(self, old):
        """The old cache's names: only those of its own shape, never through a link (unlink removes the link)."""
        for name in os.listdir(old):
            if CACHE_NAME.fullmatch(name):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(old / name)
        with contextlib.suppress(OSError):
            os.rmdir(old)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.cache / "cursor.json")

    def _put(self, task_id, entry):
        self.store.put(task_id, entry)
        self.changed = True

    def _drop(self, task_id):
        if self.store.drop(task_id):
            self.changed = True

    def _drop_all(self):
        """Empty the cache."""
        if self.store.raw:
            self.store, self.changed = CacheFile(), True

    def _set_cursor(self, cursor):
        if cursor != self.cursor:
            self.cursor, self.changed = cursor, True

    def _ask_feed(self, cursor, deadline):
        """The `changes` requests from cursor: (the new cursor, the task ids named, more pages, refresh)."""
        if cursor is None:
            return self._call("changes", deadline)["cursor"], set(), False, False
        dirty, more = set(), True
        for _ in range(FEED_PAGES):
            answer = self._call("changes", deadline, cursor=cursor)
            found, cursor = answer["changes"], answer["cursor"]
            if cursor.get("refresh"):
                return cursor, dirty, False, True
            dirty.update(item["task"] for item in found if isinstance(item.get("task"), str))
            more = bool(cursor.get("more"))
            if not more:
                break
        return cursor, dirty, more, False

    def _apply_feed(self, asked):
        """Bring the cache up to the feed: drop the tasks it names, then keep the cursor."""
        cursor, dirty, more, refresh = asked
        if self.cursor is None:
            # An empty cache: the cursor was started before any task is fetched, so a change made meanwhile is seen.
            self._drop_all()
        elif refresh:
            # The feed no longer reaches back to the cursor: nothing cached can be trusted.
            self._drop_all()
            self._set_cursor({key: value for key, value in cursor.items() if key != "refresh"})
            raise ReadFallback("stale-feed", "the cursor is older than the feed keeps")
        for task_id in dirty:
            if TASK_ID.fullmatch(task_id):
                self._drop(task_id)
        self._set_cursor(cursor)
        if more:
            raise ReadFallback("feed-behind", f"more than {FEED_PAGES} feed pages to catch up")

    def _feed(self, deadline):
        self._apply_feed(self._ask_feed(self.cursor, deadline))

    def _tasks(self, ids, deadline, scan=None):
        """The feed's request goes out first, on the cursor of the cache file's head line; the rest of the file is
        parsed, and the tasks are found (scan) and their files lstat-ed, while it is answered. Within only(), the
        file is loaded and checked first, and there may be no request (_owned)."""
        found = read_plain(self.file, CACHE_FILE_LIMIT)
        head = CacheFile.peek(found[0]) if found is not None else None
        everyone = None
        if self.owner is not None and scan is not None and head is not None and self._cursor_of(head) is not None:
            self._load(found)
            self.stats = scan()
            everyone = list(self.stats)
            answer = self._owned()
            if answer is not None:
                self.later = True
                return answer
        elif head is None:   # no file (perhaps the old cache to migrate) or a damaged one: load it before asking
            self._load(found)
        asked, box = self._cursor_of(head) if head is not None else self.cursor, {}

        def ask():
            try:
                box["answer"] = self._ask_feed(asked, deadline)
            except BaseException as error:   # noqa: BLE001 - re-raised in the read's thread
                box["error"] = error

        # Only the request's waits overlap the parse: its Python work shares the GIL. So the remote (imports, the
        # session) is made here first (in the thread it took 127 ms against 19), and the thread, which needs the
        # GIL for each step of its connection, gets it sooner than the default 5 ms switch interval lets it (at
        # that interval the request took 302 ms instead of 130).
        if self.remote is None:
            self.remote = self.remote_factory()
        switch = sys.getswitchinterval()
        sys.setswitchinterval(FEED_SWITCH)
        thread = threading.Thread(target=ask, name="cos-ledger-feed", daemon=True)
        thread.start()
        collecting = gc.isenabled()
        gc.disable()   # the parse makes some 100,000 objects and frees none: collecting meanwhile only costs (40 ms)
        try:
            if head is not None and everyone is None:
                self._load(found)   # a torn body behind a whole head line still falls back here
            if scan is not None:
                if everyone is None:
                    self.stats = scan()
                ids = sorted(self.stats)
            self.seen = {task_id: (self.store.entry(task_id), self._fingerprint(task_id))
                         for task_id in ids if TASK_ID.fullmatch(task_id)}
        finally:
            if collecting:
                gc.enable()
            thread.join()   # every request is bounded by its own deadline (RemoteLedger.call)
            sys.setswitchinterval(switch)
        if "error" in box:
            raise box["error"]
        self._apply_feed(box["answer"])
        found = {}
        for task_id in ids:
            task = self._record(task_id, deadline)
            if task is not None:
                found[task_id] = task
        self._forget_gone(ids if everyone is None else everyone)
        return found

    def _settled(self, task_id):
        """CACHED_OWNER's match of task_id's cached line when that line ends with the fingerprint its file has now:
        its record was checked equal to this very file when it was cached. Else None. Nothing is parsed."""
        info, line = self.stats[task_id], self.store.raw.get(task_id)
        found = CACHED_OWNER.match(line) if line is not None and stat.S_ISREG(info.st_mode) else None
        if found is None or found[2] != task_id.encode("ascii"):
            return None
        tail = b'"file": [%d, %d, %d, %d, %d]}' % tuple(fingerprint(info))
        return found if line.endswith(tail + b"}" if found[1] else tail) else None

    def _owned(self):
        """The owner's tasks when the cached lines of all tasks are settled, else None. Either way self.stats
        loses the settled tasks of other owners: the file decides what a task is and whose, so neither the
        service nor the parser is needed to leave those out."""
        settled, mine = True, []
        for task_id in sorted(self.stats):
            line = self._settled(task_id)
            if line is None:
                settled = False
            elif line[3] == self.owner or not linear_is_plain(line.string):
                mine.append((task_id, line[1]))
            else:
                del self.stats[task_id]
        if not settled:
            return None
        answer, missing, local = {}, [], {}
        for task_id, own in mine:
            entry = self.store.entry(task_id)
            if not entry:   # no JSON behind a whole start and end
                return None
            if own:   # the file's own record, for a task the service does not know or is slow with
                missing.append(task_id)
                local[task_id] = entry["local"]["task"]
            else:
                answer[task_id] = entry["task"]
        self.missing, self.local_records = missing, local
        return answer

    def _catch_up(self, deadline):
        """Apply the feed, then ask for each task whose cached record is gone or not its file's, as _tasks does."""
        import ledger_store
        self._load()
        self._feed(deadline)
        self.stats = ledger_store.task_dir_stats(self.root)
        found = {}
        for task_id in sorted(self.stats):
            line = self._settled(task_id)
            if line is None or line[1]:   # _record also asks again for an old "unknown task" or slow answer
                task = self._record(task_id, deadline)
                if task is not None:
                    found[task_id] = task
        self._forget_gone(self.stats)
        return found

    def _fill(self, ids, deadline):
        """_tasks, going on past failed requests: such a task is asked again after all the others."""
        self._load()
        self.seen = {}
        while True:
            try:
                self._feed(deadline)
                break
            except model.Unavailable:
                if self.failures >= WARM_GIVE_UP:
                    raise
        found, waiting = {}, list(ids)
        saved = self.clock()
        for task_id in waiting:   # the loop also reaches what it appends
            if self.clock() - saved >= WARM_SAVE_SECONDS:
                self._save()
                saved = self.clock()
            try:
                task = self._record(task_id, deadline)
            except model.Unavailable:
                if self.failures >= WARM_GIVE_UP:
                    raise
                waiting.append(task_id)
                continue
            if task is not None:
                found[task_id] = task
        self._forget_gone(ids)
        return found

    def _forget_gone(self, ids):
        """Drop the entries of tasks that were not asked for and whose task.json is gone (pruned tasks), so the
        file does not keep every task the ledger ever had."""
        asked = set(ids)
        for task_id in [name for name in self.store.raw if name not in asked]:
            if not os.path.lexists(self.root / task_id / "task.json"):
                self._drop(task_id)

    def _fingerprint(self, task_id):
        """The fingerprint of task_id's task.json: from the scan's lstat when there is one, else lstat now."""
        info = self.stats.get(task_id)
        if info is not None:
            return fingerprint(info) if stat.S_ISREG(info.st_mode) else None
        return lstat_fingerprint(self.root / task_id / "task.json")

    def _file_answers(self, task_id, entry, current):
        """task_id is answered by its file: keep entry (an "unknown task" or slow answer), and with it the file's
        parsed record and fingerprint, so the next reads parse it from the cache file instead of opening the task
        file (285 such tasks on the controller host took 122 ms). The record is served (self.local_records)
        only while the file keeps that fingerprint, as a cached service record is; a file that cannot be read here is
        left to the caller."""
        self.missing.append(task_id)
        local = entry.get("local")
        if (isinstance(local, dict) and isinstance(local.get("task"), dict) and local.get("file") is not None
                and local.get("file") == current):
            self.local_records[task_id] = local["task"]
            return
        found = read_plain(self.root / task_id / "task.json")
        try:
            task = json.loads(found[0].decode("utf-8")) if found is not None else None
        except ValueError:
            task = None
        kept = {key: value for key, value in entry.items() if key != "local"}
        if isinstance(task, dict):
            self.local_records[task_id] = task
            kept["local"] = {"task": task, "file": found[1]}
        if kept != self.store.entry(task_id):   # a new answer, or the file's record changed
            self._put(task_id, kept)

    def _record(self, task_id, deadline):
        """The task as the cache or the service has it; None, with its id in missing, when its file answers."""
        if not TASK_ID.fullmatch(task_id):   # a directory the files list but no task id names
            self.missing.append(task_id)
            return None
        path = self.root / task_id / "task.json"
        if task_id in self.seen and task_id in self.store.raw:   # parsed and lstat-ed while the feed answered
            entry, current = self.seen.pop(task_id)
        else:
            self.seen.pop(task_id, None)
            entry, current = self.store.entry(task_id), self._fingerprint(task_id)
        task = entry.get("task")
        if (isinstance(task, dict) and task.get("id") == task_id and entry.get("file") is not None
                and entry.get("file") == current):
            return task   # verified equal to this very file when cached
        for field, ttl in (("unknown_at", UNKNOWN_TTL), ("slow_at", 0 if self.filling else SLOW_TTL)):
            at = entry.get(field)
            if isinstance(at, (int, float)):
                if (0 <= self.now() - at < ttl or self.rechecked
                        or not self.filling and deadline - self.clock() < self.patience):
                    self._file_answers(task_id, entry, current)
                    return None
                self.rechecked = not self.filling
        try:
            task = self._call("task", deadline, task_id=task_id)
        except model.Rejected as error:
            if "unknown task" not in str(error):
                raise
            self._file_answers(task_id, {"unknown_at": self.now()}, current)
            return None
        except SlowAnswer:
            first = task_id not in self.slow
            if first:
                self.slow.append(task_id)
            if self.filling and (first or self.failures >= WARM_GIVE_UP):
                raise   # _fill asks for it once more, after all the others, or gives up
            self._file_answers(task_id, {"slow_at": self.now()}, current)
            return None
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise ReadFallback("error", "the service answered another task")
        local = read_plain(path)
        try:
            parsed = json.loads(local[0].decode("utf-8")) if local is not None else None
            # Equal content and key order: the readers print records as they parse them.
            same = parsed == task and json.dumps(parsed, ensure_ascii=False) == json.dumps(task, ensure_ascii=False)
        except ValueError:
            same = False
        if not same:
            # The files and the service disagree (or the file is not a readable task): the file answers.
            self._drop(task_id)
            self.missing.append(task_id)
            self.diverged.append(task_id)
            return None
        self._put(task_id, {"task": task, "file": local[1]})
        return task

TASK_ID = re.compile(r"[0-9a-f]{16}")


def open_reads(path=None, root=None):
    """RemoteReads for the client config at path when it selects remote reads for root; else None."""
    config = read_config(path)
    if reads_mode(config) != "remote":
        return None
    if root is not None and Path(root).resolve() != ledger_root(config):
        return None
    return RemoteReads(config)


def reads_cli(args):
    """`reads snapshot|warm|parity|feed --root R`: board.rb's records, a cache fill, the parity check, and the
    feed request that `tasks.py list` left until after its answer."""
    root = Path(args.root).expanduser().resolve()
    reads = open_reads(root=root)
    if reads is None:
        return {"source": "files", "reason": "not-configured"}, 0 if args.action == "snapshot" else 2
    reads.fresh = args.fresh
    if args.seconds is not None:
        reads.budget = args.seconds
    if args.action == "feed":
        try:
            found = reads.feed(command="reads-feed")
        except ReadFallback as fallback:
            return {"source": "files", "reason": fallback.reason, "detail": fallback.detail}, 2
        return {"source": "remote", "tasks": len(found), "calls": reads.calls}, 0
    ids = task_ids(root)
    read = reads.tasks
    if args.action == "warm":
        read = reads.warm
        with contextlib.suppress(model.Unavailable):   # refresh.json has the reason; the cached session may still do
            refresh_session(reads.config)
    try:
        found = read(ids, command="reads-" + args.action)
    except ReadFallback as fallback:
        return {"source": "files", "reason": fallback.reason, "detail": fallback.detail}, \
            0 if args.action == "snapshot" else 2
    if args.action == "snapshot":
        return {"source": "remote", "tasks": found, "missing": reads.missing}, 0
    if args.action == "warm":
        return {"source": "remote", "tasks": len(found), "calls": reads.calls}, 0
    report = parity(root, found, reads.diverged)
    report["missing"] = reads.missing
    return report, 0 if report["equal"] else 1


def parity(root, found, diverged=()):
    """The parity check of M7: the remote records of every task equal its task.json (parsed, key order too).
    diverged: the tasks whose service record the read itself found unequal to the file (never served)."""
    differ = []
    diverged = set(diverged)
    for task_id in task_ids(root):
        path = Path(root) / task_id / "task.json"
        if path.is_symlink() or not path.is_file():   # never open a FIFO or follow a link
            differ.append({"task": task_id, "why": "not a regular file"})
            continue
        try:
            text = path.read_text(encoding="utf-8")
            local = json.loads(text)
        except (OSError, ValueError):
            differ.append({"task": task_id, "why": "unreadable file"})
            continue
        if task_id in diverged:
            differ.append({"task": task_id, "why": "diverged"})
            continue
        if task_id not in found:
            differ.append({"task": task_id, "why": "missing"})
            continue
        remote = found[task_id]
        if remote != local:
            differ.append({"task": task_id, "why": "content"})
        elif json.dumps(remote, ensure_ascii=False) != json.dumps(local, ensure_ascii=False):
            differ.append({"task": task_id, "why": "key order"})
    return {"source": "remote", "tasks": len(found), "equal": not differ, "differ": differ[:50]}


# ---------------------------------------------------------------------------------------------------------
# CLI

def doctor(config_file=None, *, opener=None, host=None, remote_factory=None, now=time.time,
           clock=time.monotonic):
    """A report of the client's state; probes the read function when the backend is dual.

    In dual mode it also times a full credential refresh (the AWS CLI's export-credentials, then STS
    AssumeRole: what the first mirror of each hour pays) and the read, and reports them against the mirror's
    PROCESS_BUDGET in "timing" (review N6). Credentials without a refresh (the inproc transport) report none."""
    report = {"config": str(config_file or config_path()), "state": str(state_dir())}
    try:
        config = read_config(config_file)
    except ConfigError as error:
        return {**report, "ok": False, "error": str(error)}
    report.update({"backend": config.get("backend", "files"), "boundary": config.get("boundary"),
                   "host": host if host is not None else hostname()})
    outbox, breaker = Outbox(state_dir() / "outbox"), Breaker(state_dir() / "breaker.json", now=now)
    report.update({"outbox": len(outbox.names()), "parked": len(outbox.parked()),
                   "breaker_open_until": breaker.open_until() or None})
    if report["backend"] == "files":
        return {**report, "ok": True}
    try:
        remote_config(config, host)
        remote = (remote_factory or (lambda: open_remote(config, opener=opener, host=host)))()
        refresh = getattr(getattr(remote, "credentials", None), "refresh", None)
        refresh_ms = None
        if callable(refresh):
            started = clock()
            try:
                refresh(timeout=REFRESH_PROBE_SECONDS)
            except Exception as error:   # aws_creds.CredentialError, mapped as RemoteLedger.call maps it
                kind = getattr(error, "kind", None)
                if kind is None:
                    raise
                raise credential_unavailable(error) from None
            finally:
                refresh_ms = round((clock() - started) * 1000)
                report["credential_refresh_ms"] = refresh_ms
        started = clock()
        remote.head("0" * 16)
        report.update({"reachable": True, "latency_ms": round((clock() - started) * 1000)})
        report["timing"] = timing_line(refresh_ms, report["latency_ms"])
    except model.Unavailable as error:
        # str(error) already starts with the kind (M10 review N11).
        return {**report, "ok": False, "reachable": False, "error": f"unavailable:{error}"}
    except (model.LedgerError, Forbidden) as error:
        return {**report, "ok": False, "reachable": True, "error": f"{type(error).__name__}: {error}"}
    report["ok"] = report["parked"] == 0
    return report


REFRESH_PROBE_SECONDS = 30.0   # doctor measures the refresh unbounded by the mirror's budget, up to this


def timing_line(refresh_ms, read_ms, budget_ms=int(PROCESS_BUDGET * 1000)):
    """doctor's one-line verdict: does a credential refresh plus one request fit the mirror's budget?"""
    if refresh_ms is None:
        return f"credential refresh: none (fixed credentials); read {read_ms} ms of the {budget_ms} ms mirror budget"
    total = refresh_ms + read_ms
    verdict = "within" if total <= budget_ms else "OVER"
    return (f"credential refresh {refresh_ms} ms + read {read_ms} ms = {total} ms: {verdict} the {budget_ms} ms "
            f"mirror budget")


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = cli.add_subparsers(dest="command", required=True)
    drain_cli = sub.add_parser("drain", help="send queued requests (flock; waits for another drain)")
    drain_cli.add_argument("--seconds", type=float, default=60.0, help="stop starting requests after this long")
    sub.add_parser("status", help="print the outbox, breaker and status files")
    sub.add_parser("doctor", help="check the config, the boundary and the read function")
    sub.add_parser("refresh", help="renew the controller's cached session when it is due (the reads start this)")
    reads_parser = sub.add_parser("reads", help="remote reads: snapshot (board.rb), warm (fill the cache), "
                                  "parity (remote records equal the files), feed (bring the cache up to the feed; "
                                  "tasks.py list starts this)")
    reads_parser.add_argument("action", choices=("snapshot", "warm", "parity", "feed"))
    reads_parser.add_argument("--root", required=True, help="the ledger root (the config's ledger_root)")
    reads_parser.add_argument("--seconds", type=float, help="the read budget (default READ_BUDGET)")
    reads_parser.add_argument("--fresh", action="store_true", help="drop the read cache first")
    args = cli.parse_args(argv)
    try:
        if args.command == "reads":
            report, code = reads_cli(args)
            print(json.dumps(report, ensure_ascii=False))
            return code
        if args.command == "doctor":
            report = doctor()
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 0 if report.get("ok") else 1
        config = read_config()
        if args.command == "refresh":
            print(json.dumps({"refreshed": refresh_session(config)}))
            return 0
        outbox, breaker = Outbox(state_dir() / "outbox"), Breaker(state_dir() / "breaker.json")
        if args.command == "status":
            statuses = {path.name: read_json(path) for path in sorted(state_dir().glob("status-*.json"))}
            print(json.dumps({"backend": config.get("backend", "files"), "outbox": len(outbox.names()),
                              "parked": outbox.parked(), "breaker_open_until": breaker.open_until() or None,
                              "read_breaker_open_until": Breaker(state_dir() / READ_BREAKER).open_until() or None,
                              "refresh": refresh_record().state(),
                              "status": statuses}, ensure_ascii=False, sort_keys=True))
            return 0
        if config.get("backend", "files") == "files" and not outbox.names():
            print(json.dumps({"sent": 0, "left": 0, "stopped": None}))
            return 0
        remote = open_remote(config)
        # An explicit drain is the recovery step (design 12): it tries now, whatever the breaker says; a
        # failure trips the breaker again for the commands that follow.
        breaker.reset()
        summary = drain(outbox, remote, breaker, deadline=time.monotonic() + args.seconds, blocking=True)
        print(json.dumps(summary, sort_keys=True))
        return 0 if summary["left"] == 0 else 2
    except (ConfigError, model.Unavailable) as error:
        print(json.dumps({"error": type(error).__name__, "detail": str(error)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

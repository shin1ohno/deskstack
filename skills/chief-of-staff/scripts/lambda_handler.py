#!/usr/bin/env python3
"""The cos-ledger Lambda functions: control, work and read (ledger design sections 3.3, 4.1, 9, 10).

One file, vendored with ledger_model.py, ledger_core.py, item_store.py, sigv4.py and ledger_import.py into
home-monitor lambda/cos-ledger/ and deployed as three functions from one zip. ROLE (control | work | read)
and TABLE come from the function's environment; the AWS runtime supplies AWS_REGION and the execution
role's credentials. Standard library only: no boto3 (design 11.2).

Each request is a function URL event (payload v2.0) behind AWS_IAM auth. The caller is
requestContext.authorizer.iam.userArn, set by Lambda after it checked the SigV4 signature, never anything
in the body. The handler enforces the role's table below on top of IAM (which already limits who may
invoke which function and what each execution role may write), then runs ledger_core.LocalLedger over
DynamoItemStore on TABLE.

Function  Callers (client role)        Operations
control   cos-ledger-controller        submit, lease, inbox_ack, journal, blob_commit, skills_record, and the
                                       import route
work      cos-ledger-worker w.<t>.<n>  post, put_state, publish_envelope, hook_event, blob_commit; only for
                                       the attempt <t>/<n> its session name carries (design 9.4)
read      controller or reader         task, record, task_list, head, live, done, open_prs, facts, inbox,
                                       journal_lines, changes, skills_records

The operations of the M9 contract (a service that is authoritative for the task record):
- lease with a request_id ([A-Za-z0-9_-]{8,64}) answers {"epoch", "replayed"}; a resend of the claim that holds
  the lease answers the same epoch, a resend of a replaced one is 409 lease_superseded. Without a request_id
  it answers {"epoch"}, as before.
- submit of a `save` command needs lease_epoch and expected_seq (0 for a new task): 422 without either
  (ledger_core.plan_save).
- record answers {"task_id", "seq", "sha256", "task"}; sha256 is ledger_model.task_digest of the task.
- task_list answers {"tasks": [id, ...], "next": id or null}: the ids after `after` in ascending order, at most
  `limit` of them (1 to TASK_LIST_MAX, default TASK_LIST_DEFAULT); next is the `after` of the next page.

The skills records (one per received attempt, ledger_model.skills_record_problem):
- skills_record {"controller", "record"} answers {"key", "existing", "applied"}. The controller must own the task,
  and the task must have the record's attempt.
  applied is false when a record received at the same time or later is stored; one receive time with another body is
  409.
- skills_records {"month": "YYYY-MM", "after", "limit"} answers {"records": [...], "next": key or null}, by task and
  attempt; limit is 1 to ledger_model.SKILLS_PAGE_MAX.

The caller must be a role session of this function's own AWS account (taken from the invoked function ARN in
the Lambda context, or requestContext.accountId). A controller session acts only as the controllers its
session name owns (design 9.1-9.2: the legacy host's session name is its fleet user name, a Mac's is
mac.<host>). A
controller id `<endpoint>#<pane>` is host-qualified when its endpoint is `<session>` or `<session>/...`
(M11's host-qualified owner ids); it then belongs to that session only. An unqualified id (today's
`hc:<name>#<pane>` or `/socket/path#<pane>`) belongs to the legacy controller host, CONTROLLER_LEGACY_SESSION
(no default: the deployment sets it; unset, an unqualified id belongs to no session). So the lease controller,
the inbox_ack controller and a command's actor must be the caller's; a body naming another controller is 403.
The import route writes items of any controller, so it serves only the importer's sessions: IMPORT_SESSIONS
(comma-separated), default CONTROLLER_LEGACY_SESSION, which is the importer's session on the legacy host
(ledger_import.py); any other controller session, and every session when neither is set, gets 403 on import.

Request body: a JSON object {"op": <operation>, "v": 1, ...arguments}; "v" may be omitted. The import route
keeps the contract of ledger_import.RemoteSink: {"type": "import", "items": [...], "guard": {...}} with no
"op", answered by ledger_import.function_url_event itself, so client and server cannot drift. Limits per
request: REQUEST_LIMIT bytes (IMPORT_REQUEST_LIMIT for the import route, above the importer's own 3 MiB
chunks), MAX_DEPTH levels of nesting, no NaN or Infinity, every string valid UTF-8, and no secret-shaped
string in any field (design 9.5). changes reads at most CHANGES_MAX_HOURS hourly feed partitions per call.

Responses: 200 with the operation's result; 403 caller or operation not allowed for this function, a caller
of another account, a worker naming another attempt or a controller session naming another controller; 405
not POST; 409 Conflict (stale expected_seq, superseded lease, fact or journal key reused with another body);
422 Rejected or SecretDetected (the field is named, never the value) or a malformed or oversized request;
426 a request protocol version this function does not speak; 503 Unavailable, with Retry-After for
retryable kinds (also on the import route), and unconfigured when ROLE, TABLE, the runtime credentials or the
function's account are missing; 500 an unexpected error.

DynamoDB calls are bounded by CALL_TIMEOUT seconds each and by the invocation's remaining time less
DEADLINE_RESERVE, so a stuck call ends as 503 network with its log line before Lambda's own timeout.

One JSON line per request goes to stdout (CloudWatch Logs): role, op, outcome, status, caller ARN, task id
and seq when known, latency. Never the body, the headers or an error message that could quote the body
(design 9.5). An unexpected error is logged with outcome internal_error and the exception class only, for a
metric filter on that outcome; the caller gets 500 {"error": "internal"}.
"""

import base64
import json
import os
import re
import time

import ledger_model as model
from ledger_core import Command, Fact, LocalLedger
from item_store import Cancelled, DynamoItemStore

PROTOCOL = 1
FUNCTION_ROLES = ("control", "work", "read")
CALLER = re.compile(r"arn:aws:sts::([0-9]{12}):assumed-role/cos-ledger-(controller|worker|reader)/"
                    r"([A-Za-z0-9+=,.@_-]{2,64})")
QUALIFIED_ENDPOINT = re.compile(r"([A-Za-z0-9+=,.@_-]{2,64})(?:/.*)?", re.S)   # <session> or <session>/...
LEGACY_CONTROLLER_SESSION = None          # the deployment names it (CONTROLLER_LEGACY_SESSION)
REQUEST_LIMIT = 256 * 1024                 # a command payload is at most 64 KiB (ledger_model.EVENT_PAYLOAD_LIMIT)
IMPORT_REQUEST_LIMIT = 4 * 1024 * 1024     # ledger_import.REQUEST_BYTES is 3 MiB of items plus the envelope
MAX_DEPTH = 32
CALL_TIMEOUT = 3.0                         # seconds per DynamoDB call; the functions time out at 10 s
DEADLINE_RESERVE = 1.5                     # seconds kept to answer 503 and log before the invocation ends
CHANGES_MAX_HOURS = 6
TASK_LIST_DEFAULT = 500
TASK_LIST_MAX = 1000
TASK_LIST_AFTER_LIMIT = 128                # bytes; a task id is 16
WORKER_SESSION = re.compile(r"w\.([a-f0-9]{16})\.([1-9][0-9]{0,3})")   # design 9.4: w.<task16>.<n>
RETRY_AFTER = {"busy": "1", "throttled": "2", "network": "1"}
CONTROL_OPS = frozenset({"submit", "lease", "inbox_ack", "journal", "blob_commit", "skills_record", "import"})
WORK_OPS = frozenset({"post", "put_state", "publish_envelope", "hook_event", "blob_commit"})
READ_OPS = frozenset({"task", "record", "task_list", "head", "live", "done", "open_prs", "facts", "inbox",
                      "journal_lines", "changes", "skills_records"})
AUTHZ = {
    "control": ({"controller"}, CONTROL_OPS),
    "work": ({"worker"}, WORK_OPS),
    "read": ({"controller", "reader"}, READ_OPS),
}
KNOWN_OPS = CONTROL_OPS | WORK_OPS | READ_OPS


class Denied(Exception):
    """HTTP 403. The detail is fixed text, never caller input."""


class Malformed(Exception):
    """HTTP 422 for a request whose shape is wrong. The detail is fixed text, never caller input."""


class Unsupported(Exception):
    """HTTP 426: the request names a protocol version this function does not speak."""


class Unconfigured(Exception):
    """HTTP 503 unconfigured: the function lacks what it needs to judge or serve a request."""


def response(status, payload, headers=None):
    return {"statusCode": status, "headers": {"content-type": "application/json", **(headers or {})},
            "body": json.dumps(payload, ensure_ascii=False)}


# ---------------------------------------------------------------------------------------------------------
# Arguments

def _arg(request, name, kinds, *, required=True, default=None):
    if name not in request or request[name] is None:
        if required:
            raise Malformed(f"{name} is required")
        return default
    value = request[name]
    if type(value) not in kinds:
        raise Malformed(f"{name} has the wrong type")
    return value


def _text(request, name, **kwargs):
    return _arg(request, name, (str,), **kwargs)


def _int(request, name, **kwargs):
    return _arg(request, name, (int,), **kwargs)   # type() excludes bool


def _task_id(request, name="task_id"):
    value = _text(request, name)
    if not model.TASK_ID.fullmatch(value):
        raise Malformed(f"{name} is not a task ID")
    return value


def _strings(request, name):
    value = _arg(request, name, (list,), required=False, default=[])
    if not all(type(item) is str for item in value):
        raise Malformed(f"{name} is a list of strings")
    return value


# ---------------------------------------------------------------------------------------------------------
# Operations: (ledger, request, caller) -> result. caller.scope is (task_id, attempt) for a worker session.

class Caller:
    """The verified caller: role (controller | worker | reader), session name, worker scope, and the session
    that owns unqualified controller ids."""

    def __init__(self, role, session, scope=None, legacy_session=LEGACY_CONTROLLER_SESSION):
        self.role, self.session, self.scope, self.legacy_session = role, session, scope, legacy_session

    def owns(self, controller):
        endpoint = controller.rpartition("#")[0] or controller
        qualified = QUALIFIED_ENDPOINT.fullmatch(endpoint)
        if qualified:
            return qualified.group(1) == self.session
        return self.legacy_session is not None and self.session == self.legacy_session


def _own(caller, controller):
    """A controller id from the body must be one the caller's session owns (N1)."""
    if not caller.owns(controller):
        raise Denied("this session may act only as its own controllers")
    return controller


def _posted(posted):
    return {"key": list(posted.key), "existing": posted.existing, "applied": posted.applied}


def op_submit(ledger, request, caller):
    command = _arg(request, "command", (dict,))
    cmd = Command(type=_text(command, "type"), task_id=_task_id(command), request_id=_text(command, "request_id"),
                  actor=_own(caller, _text(command, "actor")), lease_epoch=_int(command, "lease_epoch", required=False),
                  expected_seq=_int(command, "expected_seq", required=False),
                  payload=_arg(command, "payload", (dict,), required=False, default={}))
    committed = ledger.submit(cmd)
    return {"task_id": committed.task_id, "seq": committed.seq, "response": committed.response,
            "replayed": committed.replayed}


def op_lease(ledger, request, caller):
    request_id = _text(request, "request_id", required=False)
    taken = ledger.lease(_own(caller, _text(request, "controller")),
                         _text(request, "holder", required=False, default=""),
                         _int(request, "expected_epoch", required=False), request_id)
    if request_id is None:
        return {"epoch": taken.epoch}   # the answer clients without a claim already parse
    return {"epoch": taken.epoch, "replayed": taken.replayed}


def op_inbox_ack(ledger, request, caller):
    return _posted(ledger.inbox_ack(_own(caller, _text(request, "controller")), _int(request, "lease_epoch"),
                                    _task_id(request), _int(request, "attempt"), _text(request, "message")))


def op_journal(ledger, request, _caller):
    return _posted(ledger.journal(_text(request, "day"), _text(request, "text"),
                                  _text(request, "key", required=False)))


def op_blob_commit(ledger, request, _caller):
    return _posted(ledger.blob_commit(_text(request, "sha256"), _int(request, "size"),
                                      _text(request, "location", required=False, default="")))


def op_skills_record(ledger, request, caller):
    return _posted(ledger.skills_record(_own(caller, _text(request, "controller")), _arg(request, "record", (dict,))))


def _scoped(request, caller):
    """The worker's (task, attempt) comes from its session name; a body that names another one is refused."""
    task_id, attempt = caller.scope
    if request.get("task_id", task_id) != task_id or request.get("attempt", attempt) != attempt:
        raise Denied("a worker session may write only its own attempt's facts")
    return task_id, attempt


def _fact(request, caller, kinds):
    task_id, attempt = _scoped(request, caller)
    kind = _text(request, "kind")
    if kind not in kinds:
        raise Malformed("kind is not allowed for this operation")
    return Fact(task_id, attempt, _text(request, "nonce"), kind, _text(request, "key", required=False, default=""),
                _text(request, "body"), _int(request, "seq", required=False, default=0))


def op_post(ledger, request, caller):
    return _posted(ledger.post(_fact(request, caller, {"MSG"})))


def op_put_state(ledger, request, caller):
    return _posted(ledger.put_state(_fact(request, caller, {"CHK", "HOOK", "DIG"})))


def op_publish_envelope(ledger, request, caller):
    task_id, attempt = _scoped(request, caller)
    return _posted(ledger.publish_envelope(task_id, attempt, _text(request, "nonce"), _text(request, "body"),
                                           _strings(request, "artifacts")))


def op_hook_event(ledger, request, caller):
    task_id, attempt = _scoped(request, caller)
    key = _text(request, "key")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key):
        raise Malformed("key must be a file-name-safe identifier")
    return _posted(ledger.hook_event(task_id, attempt, key, _text(request, "line"),
                                     _text(request, "nonce", required=False)))


def op_task(ledger, request, _caller):
    return ledger.task(_task_id(request))


def op_record(ledger, request, _caller):
    return ledger.record(_task_id(request))


def op_task_list(ledger, request, _caller):
    after = _text(request, "after", required=False)
    if after is not None and not 0 < len(after.encode("utf-8")) <= TASK_LIST_AFTER_LIMIT:
        raise Malformed(f"after is 1 to {TASK_LIST_AFTER_LIMIT} bytes")
    limit = _int(request, "limit", required=False, default=TASK_LIST_DEFAULT)
    if not 1 <= limit <= TASK_LIST_MAX:
        raise Malformed(f"limit is 1 to {TASK_LIST_MAX}")
    return ledger.task_list(after, limit)


def op_head(ledger, request, _caller):
    return ledger.head(_task_id(request))


def op_live(ledger, request, _caller):
    return ledger.live(_text(request, "owner"))


def op_done(ledger, request, _caller):
    return ledger.done(_text(request, "month"), _text(request, "after", required=False))


def op_open_prs(ledger, request, _caller):
    return ledger.open_prs(_text(request, "repo", required=False))


def op_facts(ledger, request, _caller):
    return ledger.facts(_task_id(request), _int(request, "attempt"), _text(request, "kind", required=False, default=""),
                        _text(request, "after", required=False))


def op_inbox(ledger, request, _caller):
    return ledger.inbox(_task_id(request), _int(request, "attempt"))


def op_journal_lines(ledger, request, _caller):
    return ledger.journal_lines(_text(request, "day"))


def op_changes(ledger, request, _caller):
    found, cursor = ledger.changes(_arg(request, "cursor", (dict,), required=False), max_hours=CHANGES_MAX_HOURS)
    return {"changes": found, "cursor": cursor}


def op_skills_records(ledger, request, _caller):
    return ledger.skills_records(_text(request, "month"), _text(request, "after", required=False),
                                 _int(request, "limit", required=False, default=model.SKILLS_PAGE_DEFAULT))


OPERATIONS = {name[3:]: value for name, value in globals().items() if name.startswith("op_")}
assert set(OPERATIONS) == KNOWN_OPS - {"import"}, "every operation in the authz table has a function"


# ---------------------------------------------------------------------------------------------------------
# Entry point


def runtime_store(environ, remaining=None):
    """DynamoItemStore on TABLE with the execution role's credentials, or None when unconfigured. Each call
    is bounded by CALL_TIMEOUT and, given remaining (seconds left in the invocation), by that less
    DEADLINE_RESERVE."""
    import sigv4
    table, region = environ.get("TABLE"), environ.get("AWS_REGION")
    access, secret = environ.get("AWS_ACCESS_KEY_ID"), environ.get("AWS_SECRET_ACCESS_KEY")
    if not (table and region and access and secret):
        return None
    credentials = sigv4.Credentials(access, secret, environ.get("AWS_SESSION_TOKEN"))
    host = f"dynamodb.{region}.amazonaws.com"
    return DynamoItemStore(table, endpoint=f"https://{host}", region=region,
                           credentials=credentials, timeout=CALL_TIMEOUT, remaining=remaining,
                           reserve=DEADLINE_RESERVE)


def _reject_constant(_name):
    raise ValueError("NaN and Infinity are not JSON")


def _check_shape(value):
    """At most MAX_DEPTH levels of nesting and only strings that encode as UTF-8 (no lone surrogates)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise Malformed(f"the body nests deeper than {MAX_DEPTH} levels")
        if isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, dict):
            for key, inner in item.items():
                key.encode("utf-8")
                stack.append((inner, depth + 1))
        elif isinstance(item, list):
            stack.extend((inner, depth + 1) for inner in item)


def _body(event):
    """-> (request, size in bytes). Every decoding failure is Malformed (422), never an unexpected error."""
    raw = event.get("body") or ""
    if not isinstance(raw, str) or len(raw) > IMPORT_REQUEST_LIMIT * 4 // 3 + 4:
        raise Malformed(f"the body exceeds {IMPORT_REQUEST_LIMIT} bytes")
    try:
        data = base64.b64decode(raw, validate=True) if event.get("isBase64Encoded") else raw.encode("utf-8")
        if len(data) > IMPORT_REQUEST_LIMIT:
            raise Malformed(f"the body exceeds {IMPORT_REQUEST_LIMIT} bytes")
        request = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(request, dict):
            raise Malformed("the body is a JSON object")
        _check_shape(request)
    except (ValueError, RecursionError):   # binascii.Error, UnicodeError and JSONDecodeError are ValueErrors
        raise Malformed("the body is a JSON object") from None
    return request, len(data)


def _scan(request):
    """design 9.5: no secret-shaped string in any field. A command's payload is named as the kernel names it."""
    for key, value in request.items():
        if key == "command" and isinstance(value, dict):
            for name, inner in value.items():
                model.scan_secrets(inner, "payload" if name == "payload" else "command." + name)
        else:
            model.scan_secrets(value, key)


def own_account(event, context):
    """The function's own AWS account: from the invoked function ARN, else requestContext.accountId."""
    arn = getattr(context, "invoked_function_arn", None)
    if isinstance(arn, str) and arn.count(":") >= 5:
        return arn.split(":")[4]
    account = (event.get("requestContext") or {}).get("accountId")
    return account if isinstance(account, str) else None


def _dispatch(event, role, caller_arn, store, ledger_factory, note, account, legacy_session, import_sessions):
    """-> (status, payload, headers). Raises Denied, Malformed, Unsupported or a ledger error."""
    if (((event.get("requestContext") or {}).get("http") or {}).get("method")) != "POST":
        return 405, {"error": "method"}, None
    if role not in AUTHZ:
        raise Unconfigured()
    if not (isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)):
        raise Unconfigured()
    match = CALLER.fullmatch(caller_arn)
    callers, allowed = AUTHZ[role]
    if match is None or match.group(2) not in callers:
        raise Denied(f"the {role} function does not serve this caller")
    if match.group(1) != account:
        raise Denied("the caller belongs to another account")
    request, size = _body(event)
    if "v" in request and not (type(request["v"]) is int and request["v"] == PROTOCOL):
        raise Unsupported()
    op = request.get("op")
    if op is None and request.get("type") == "import":
        op = "import"
    known = type(op) is str and op in KNOWN_OPS
    note["op"] = op if known else "unknown"
    if not known:
        raise Malformed("unknown op")
    if op not in allowed:
        raise Denied(f"the {role} function does not run {op}")
    if op == "import" and match.group(3) not in import_sessions:
        raise Denied("this session may not import")   # import writes items of any controller
    if op != "import" and size > REQUEST_LIMIT:
        raise Malformed(f"the body exceeds {REQUEST_LIMIT} bytes")
    if store is None:
        raise Unconfigured()
    if op == "import":
        import ledger_import   # only the control function's import route needs it
        answer = ledger_import.function_url_event(store, event)
        payload = json.loads(answer["body"])
        headers = None
        if answer["statusCode"] == 503 and payload.get("kind") in RETRY_AFTER:
            headers = {"retry-after": RETRY_AFTER[payload["kind"]]}
        return answer["statusCode"], payload, headers
    _scan(request)
    caller = Caller(match.group(2), match.group(3), legacy_session=legacy_session)
    if role == "work":
        session = WORKER_SESSION.fullmatch(match.group(3))
        if session is None:
            raise Denied("a worker session name is w.<task>.<attempt>")
        caller.scope = (session.group(1), int(session.group(2)))
    command = request.get("command", request.get("record"))   # a skills record names its task inside, as a command does
    task_id = command.get("task_id") if isinstance(command, dict) else request.get("task_id")
    if isinstance(task_id, str) and model.TASK_ID.fullmatch(task_id):
        note["task_id"] = task_id
    elif caller.scope:
        note["task_id"] = caller.scope[0]
    result = OPERATIONS[op](ledger_factory(store), request, caller)
    if isinstance(result, dict) and type(result.get("seq")) is int:
        note["seq"] = result["seq"]
    return 200, {"result": result}, None


def handle(event, *, role, store, ledger_factory=LocalLedger, log=print, clock=time.monotonic, account=None,
           legacy_session=LEGACY_CONTROLLER_SESSION, import_sessions=None):
    """One function URL event -> the function URL response. store is None when the runtime is unconfigured;
    account is the function's own AWS account (None: unconfigured); import_sessions defaults to
    (legacy_session,), and to no session when legacy_session is None."""
    import_sessions = frozenset(import_sessions or ((legacy_session,) if legacy_session else ()))
    started = clock()
    context = event.get("requestContext") or {}
    caller = ((context.get("authorizer") or {}).get("iam") or {}).get("userArn") or ""
    if not isinstance(caller, str):
        caller = ""
    note = {"op": None}
    headers = None
    try:
        status, payload, headers = _dispatch(event, role, caller, store, ledger_factory, note, account,
                                             legacy_session, import_sessions)
    except Denied as error:
        status, payload = 403, {"error": "forbidden", "detail": str(error)}
    except Malformed as error:
        status, payload = 422, {"error": "rejected", "detail": str(error)}
    except Unsupported:
        status, payload = 426, {"error": "upgrade", "supported": [PROTOCOL]}
    except Unconfigured:
        status, payload = 503, {"error": "unavailable", "kind": "unconfigured"}
    except model.SecretDetected as error:
        status, payload = 422, {"error": "secret", "field": error.field}
    except model.Rejected as error:
        status, payload = 422, {"error": "rejected", "detail": error.reason}
    except model.Conflict as error:
        status, payload = 409, {"error": "conflict", "reason": error.reason, "current_seq": error.current_seq}
    except Cancelled:
        status, payload = 409, {"error": "conflict", "reason": "cancelled", "current_seq": None}
    except model.Unavailable as error:
        status, payload = 503, {"error": "unavailable", "kind": error.kind}
        if error.kind in RETRY_AFTER:
            headers = {"retry-after": RETRY_AFTER[error.kind]}
    except Exception as error:   # noqa: BLE001 - the boundary: log the class, never the message
        status, payload = 500, {"error": "internal"}
        note["exception"] = type(error).__name__
    if status == 200:
        outcome = "ok"
    elif status == 500:
        outcome = "internal_error"
    elif status == 503 and payload.get("kind"):
        outcome = "unavailable:" + payload["kind"]
    else:
        outcome = payload.get("error", "error")
    line = {"role": role, "op": note["op"], "outcome": outcome, "status": status, "caller": caller,
            "latency_ms": int((clock() - started) * 1000)}
    for key in ("task_id", "seq", "exception"):
        if key in note:
            line[key] = note[key]
    log(json.dumps(line, sort_keys=True))
    return response(status, payload, headers)


def lambda_handler(event, context, *, environ=None, store=None):
    """The AWS Lambda entry point (handler = lambda_handler.lambda_handler). Tests pass environ and store."""
    environ = os.environ if environ is None else environ
    role = environ.get("ROLE", "")
    if store is None:
        remaining = getattr(context, "get_remaining_time_in_millis", None)
        store = runtime_store(environ, (lambda: remaining() / 1000) if callable(remaining) else None)
    legacy = environ.get("CONTROLLER_LEGACY_SESSION") or LEGACY_CONTROLLER_SESSION
    imports = [name.strip() for name in (environ.get("IMPORT_SESSIONS") or "").split(",") if name.strip()]
    return handle(event, role=role, store=store, account=own_account(event, context), legacy_session=legacy,
                  import_sessions=imports or None)

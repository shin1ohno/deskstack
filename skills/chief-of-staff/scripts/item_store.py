#!/usr/bin/env python3
"""The ItemStore seam (ledger design section 4.2) and its two backends.

ItemStore is the lower seam under ledger_core.LocalLedger: strongly consistent get and query on one
table of (pk, sk) items, an all-or-nothing transact of conditional operations, and a single conditional
put. SqliteItemStore runs every transact inside BEGIN IMMEDIATE (section 4.3); DynamoItemStore sends the
same operations as one TransactWriteItems with the same conditions (section 6.1) over stdlib HTTPS and
SigV4. Both enforce the same limits and treat an item whose ttl has passed as absent, in reads and in
conditions, so a WriteSet behaves the same on either backend.

Item values are restricted to str, int, bool, None and lists of str. Nested documents travel as a JSON
string attribute (`doc`), so both backends store byte-identical values and no DynamoDB number or nesting
normalisation can change them.

sqlite3 is imported only when a SqliteItemStore is opened: the Lambda functions use DynamoItemStore alone
and must not depend on the runtime shipping the sqlite3 module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from ledger_model import Rejected, Unavailable, canonical

MAX_OPERATIONS = 100            # TransactWriteItems [W1]
MAX_ITEM_BYTES = 400 * 1024     # 400 KB per item [W1]
MAX_TRANSACTION_BYTES = 4 * 1024 * 1024
RESERVED = ("pk", "sk")


# ---------------------------------------------------------------------------------------------------------
# Conditions (closed language) and operations

@dataclass(frozen=True)
class Always:
    pass


@dataclass(frozen=True)
class Absent:
    """The item (attr=None) or one attribute does not exist."""
    attr: str | None = None


@dataclass(frozen=True)
class Present:
    attr: str | None = None


@dataclass(frozen=True)
class Eq:
    attr: str
    value: object


@dataclass(frozen=True)
class In:
    attr: str
    values: tuple


@dataclass(frozen=True)
class Lt:
    """Monotonic advance: the attribute is missing (or the item is), or it is below value."""
    attr: str
    value: int


@dataclass(frozen=True)
class All:
    conds: tuple


@dataclass(frozen=True)
class Put:
    item: dict
    cond: object = Always()

    @property
    def key(self):
        return (self.item["pk"], self.item["sk"])


@dataclass(frozen=True)
class Update:
    key: tuple
    set_attrs: dict = field(default_factory=dict)
    remove_attrs: tuple = ()
    cond: object = Always()


@dataclass(frozen=True)
class Delete:
    key: tuple
    cond: object = Present()


@dataclass(frozen=True)
class Check:
    key: tuple
    cond: object


def op_key(op):
    return op.key


class Cancelled(Exception):
    """The transaction did not commit. reasons has one entry per operation: None, 'ConditionalCheckFailed'
    or 'TransactionConflict', in the shape of DynamoDB's CancellationReasons."""

    def __init__(self, reasons):
        super().__init__("transaction cancelled: " + ", ".join(str(r) for r in reasons))
        self.reasons = list(reasons)

    def failed(self, ops):
        return [op for op, reason in zip(ops, self.reasons) if reason == "ConditionalCheckFailed"]


class TooLarge(Rejected):
    """A WriteSet or item over the DynamoDB limits; refused by both backends before any write."""


def evaluate(cond, item):
    """Evaluate a condition against an item (None = absent). Expired items are passed in as None."""
    if isinstance(cond, Always):
        return True
    if isinstance(cond, Absent):
        return item is None if cond.attr is None else (item is None or cond.attr not in item)
    if isinstance(cond, Present):
        return item is not None if cond.attr is None else (item is not None and cond.attr in item)
    if isinstance(cond, Eq):
        return item is not None and cond.attr in item and item[cond.attr] == cond.value
    if isinstance(cond, In):
        return item is not None and cond.attr in item and item[cond.attr] in cond.values
    if isinstance(cond, Lt):
        return item is None or cond.attr not in item or item[cond.attr] < cond.value
    if isinstance(cond, All):
        return all(evaluate(inner, item) for inner in cond.conds)
    raise TypeError(f"unknown condition {cond!r}")


def validate_value(name, value):
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        if abs(value) >= 10 ** 38:
            raise Rejected(f"attribute {name} exceeds the number range")
        return
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return
    raise Rejected(f"attribute {name} must be str, int, bool, None or a list of str")


def item_size(item):
    return len(canonical(item).encode("utf-8"))


def validate_item(item):
    if not isinstance(item.get("pk"), str) or not isinstance(item.get("sk"), str) or not item["pk"] or not item["sk"]:
        raise Rejected("an item needs non-empty string pk and sk")
    for name, value in item.items():
        validate_value(name, value)
    if "ttl" in item and item["ttl"] is not None and type(item["ttl"]) is not int:
        raise Rejected("ttl must be epoch seconds")
    size = item_size(item)
    if size > MAX_ITEM_BYTES:
        raise TooLarge(f"item {item['pk']}/{item['sk']} is {size} bytes; the limit is {MAX_ITEM_BYTES}")
    return size


def validate_transaction(ops):
    """The limits of design 4.2, enforced identically before either backend writes."""
    if not ops:
        raise Rejected("empty transaction")
    if len(ops) > MAX_OPERATIONS:
        raise TooLarge(f"transaction has {len(ops)} operations; the limit is {MAX_OPERATIONS}")
    keys = [op_key(op) for op in ops]
    if len(set(keys)) != len(keys):
        raise Rejected("a transaction names each item at most once")
    total = 0
    for op in ops:
        if isinstance(op, Put):
            total += validate_item(op.item)
        elif isinstance(op, Update):
            if any(name in RESERVED for name in op.set_attrs) or any(name in RESERVED for name in op.remove_attrs):
                raise Rejected("pk and sk cannot be updated")
            for name, value in op.set_attrs.items():
                validate_value(name, value)
            total += item_size({"pk": op.key[0], "sk": op.key[1], **op.set_attrs})
        else:
            total += len(op.key[0]) + len(op.key[1])
    if total > MAX_TRANSACTION_BYTES:
        raise TooLarge(f"transaction is {total} bytes; the limit is {MAX_TRANSACTION_BYTES}")


def applied(op, current):
    """The item after op (None = deleted). current is the visible item or None."""
    if isinstance(op, Put):
        return dict(op.item)
    if isinstance(op, Update):
        result = dict(current) if current else {"pk": op.key[0], "sk": op.key[1]}
        result.update(op.set_attrs)
        for name in op.remove_attrs:
            result.pop(name, None)
        validate_item(result)
        return result
    if isinstance(op, Delete):
        return None
    return current


def request_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:36]


# ---------------------------------------------------------------------------------------------------------
# SQLite (work-boundary hosts)

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  pk   TEXT NOT NULL,
  sk   TEXT NOT NULL,
  body TEXT NOT NULL,
  ttl  INTEGER,
  PRIMARY KEY (pk, sk)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def _private_path(path):
    """Create missing parents 0700 and refuse a group- or world-accessible ancestor we own (design 4.3)."""
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = Path.home().resolve()
    for ancestor in [path.parent, *path.parent.parents]:
        info = ancestor.stat()
        if info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 and (
                ancestor == path.parent or home in ancestor.parents):
            raise Unavailable("unconfigured", f"ledger directory {ancestor} must not be group or world accessible")
        if ancestor == home:
            break
    return path


class SqliteItemStore:
    """One file, WAL, every write under BEGIN IMMEDIATE (the engine's one-writer rule, design 4.3)."""

    def __init__(self, path, *, clock=time.time, busy_timeout_ms=5000, check_modes=True):
        self.path = _private_path(path) if check_modes else Path(path)
        self.clock = clock
        # Test seam: called inside the write transaction after the conditions held, before any write.
        self.after_conditions = None
        import sqlite3
        self.operational_error = sqlite3.OperationalError
        fresh = not self.path.exists()
        self.connection = sqlite3.connect(self.path, timeout=busy_timeout_ms / 1000, isolation_level=None,
                                          check_same_thread=False)
        if fresh:
            os.chmod(self.path, 0o600)
        self.connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA synchronous = FULL")
        self.connection.executescript(SCHEMA)
        self.connection.execute("INSERT OR IGNORE INTO meta (k, v) VALUES ('schema', '1')")

    def close(self):
        self.connection.close()

    def _now(self):
        return int(self.clock())

    def _row(self, body):
        return json.loads(body)

    def _visible(self, pk, sk):
        row = self.connection.execute(
            "SELECT body FROM items WHERE pk = ? AND sk = ? AND (ttl IS NULL OR ttl > ?)",
            (pk, sk, self._now())).fetchone()
        return self._row(row[0]) if row else None

    def get(self, pk, sk):
        return self._visible(pk, sk)

    def query(self, pk, *, prefix="", start=None, end=None, limit=None, reverse=False):
        sql = "SELECT body FROM items WHERE pk = ? AND (ttl IS NULL OR ttl > ?)"
        args = [pk, self._now()]
        if prefix:
            sql += " AND substr(sk, 1, ?) = ?"
            args += [len(prefix), prefix]
        if start is not None:
            sql += " AND sk > ?"
            args.append(start)
        if end is not None:
            sql += " AND sk < ?"
            args.append(end)
        sql += " ORDER BY sk " + ("DESC" if reverse else "ASC")
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [self._row(body) for (body,) in self.connection.execute(sql, args)]

    def _write(self, item):
        self.connection.execute(
            "INSERT INTO items (pk, sk, body, ttl) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (pk, sk) DO UPDATE SET body = excluded.body, ttl = excluded.ttl",
            (item["pk"], item["sk"], canonical(item), item.get("ttl")))

    def _begin(self):
        try:
            self.connection.execute("BEGIN IMMEDIATE")
        except self.operational_error as error:
            if "locked" in str(error) or "busy" in str(error):
                raise Unavailable("busy", str(error)) from None
            raise

    def transact(self, ops, token=""):
        validate_transaction(ops)
        self._begin()
        try:
            current = [self._visible(*op_key(op)) for op in ops]
            reasons = [None if evaluate(op.cond, item) else "ConditionalCheckFailed"
                       for op, item in zip(ops, current)]
            if any(reasons):
                raise Cancelled(reasons)
            if self.after_conditions:
                self.after_conditions()
            for op, item in zip(ops, current):
                if isinstance(op, Check):
                    continue
                after = applied(op, item)
                if after is None:
                    self.connection.execute("DELETE FROM items WHERE pk = ? AND sk = ?", op.key)
                else:
                    self._write(after)
            self.connection.execute("COMMIT")
        except self.operational_error as error:
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
            if "locked" in str(error) or "busy" in str(error):
                raise Unavailable("busy", str(error)) from None
            raise
        except BaseException:
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
            raise

    def put_if_absent(self, item):
        try:
            self.transact([Put(item, Absent())])
            return True
        except Cancelled:
            return False


# ---------------------------------------------------------------------------------------------------------
# DynamoDB (personal hosts, through the Lambda; DynamoDB Local in tests)

def to_attribute(value):
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, list):
        return {"L": [{"S": entry} for entry in value]}
    raise Rejected(f"unsupported value {type(value).__name__}")


def from_attribute(attribute):
    (kind, value), = attribute.items()
    if kind == "NULL":
        return None
    if kind == "BOOL":
        return value
    if kind == "N":
        return int(value)
    if kind == "S":
        return value
    if kind == "L":
        return [from_attribute(entry) for entry in value]
    raise Unavailable("region", f"unexpected attribute type {kind}")


class _Expression:
    """Builds a DynamoDB condition expression with placeholder names and values."""

    def __init__(self, now):
        self.names, self.values, self.now = {}, {}, now

    def name(self, attr):
        token = f"#n{len(self.names)}"
        self.names[token] = attr
        return token

    def value(self, value):
        token = f":v{len(self.values)}"
        self.values[token] = to_attribute(value)
        return token

    def alive(self):
        ttl = self.name("ttl")
        return f"(attribute_not_exists({ttl}) OR {ttl} > {self.value(self.now)})"

    def cond(self, cond):
        if isinstance(cond, Always):
            return None
        if isinstance(cond, Absent):
            if cond.attr is None:
                ttl = self.name("ttl")
                return (f"(attribute_not_exists({self.name('pk')}) OR "
                        f"(attribute_exists({ttl}) AND {ttl} <= {self.value(self.now)}))")
            return f"(attribute_not_exists({self.name(cond.attr)}) OR NOT {self.alive()})"
        if isinstance(cond, Present):
            target = "pk" if cond.attr is None else cond.attr
            return f"(attribute_exists({self.name(target)}) AND {self.alive()})"
        if isinstance(cond, Eq):
            return f"({self.name(cond.attr)} = {self.value(cond.value)} AND {self.alive()})"
        if isinstance(cond, In):
            if not cond.values:
                pk = self.name("pk")
                return f"(attribute_exists({pk}) AND attribute_not_exists({pk}))"
            name = self.name(cond.attr)
            values = ", ".join(self.value(v) for v in cond.values)
            return f"({name} IN ({values}) AND {self.alive()})"
        if isinstance(cond, Lt):
            name = self.name(cond.attr)
            return f"(attribute_not_exists({name}) OR {name} < {self.value(cond.value)} OR NOT {self.alive()})"
        if isinstance(cond, All):
            parts = [part for part in (self.cond(inner) for inner in cond.conds) if part]
            if len(parts) <= 1:
                return parts[0] if parts else None   # DynamoDB rejects redundant parentheses
            return "(" + " AND ".join(parts) + ")"
        raise TypeError(f"unknown condition {cond!r}")

    def attach(self, request, expression, key="ConditionExpression"):
        if expression:
            request[key] = expression
        if self.names:
            request["ExpressionAttributeNames"] = dict(self.names)
        if self.values:
            request["ExpressionAttributeValues"] = dict(self.values)
        return request


RETRYABLE = {"ProvisionedThroughputExceededException": "throttled", "ThrottlingException": "throttled",
             "RequestLimitExceeded": "throttled", "InternalServerError": "network",
             "ServiceUnavailable": "network", "TransactionInProgressException": "busy"}


class DynamoItemStore:
    """The DynamoDB JSON API over stdlib HTTPS with SigV4 (sigv4.py); no boto3 (design 11.2)."""

    def __init__(self, table, *, endpoint, region="ap-northeast-1", credentials=None, clock=time.time,
                 timeout=10, remaining=None, reserve=0.0):
        """timeout bounds each HTTPS call (seconds). remaining, when given, is a callable returning the
        seconds left to the caller (the Lambda invocation); every call is then also bounded by remaining()
        minus reserve, and a call with no time left fails as Unavailable("network") without being sent, so
        the caller still has `reserve` seconds to answer 503 and log it before its own timeout."""
        import sigv4
        self.sigv4 = sigv4
        self.table, self.endpoint, self.region = table, endpoint.rstrip("/"), region
        self.credentials = credentials or sigv4.Credentials("local", "local")
        self.clock, self.timeout = clock, timeout
        self.remaining, self.reserve = remaining, reserve

    def _call_timeout(self):
        if self.remaining is None:
            return self.timeout
        left = self.remaining() - self.reserve
        if left < 0.05:
            raise Unavailable("network", "no time left for a DynamoDB call before the invocation deadline")
        return min(self.timeout, left)

    def _now(self):
        return int(self.clock())

    def call(self, target, body):
        import urllib.error
        import urllib.request
        timeout = self._call_timeout()
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": "DynamoDB_20120810." + target}
        signed = self.sigv4.sign("POST", self.endpoint + "/", headers, data, region=self.region,
                                 service="dynamodb", credentials=self.credentials)
        request = urllib.request.Request(self.endpoint + "/", data=data, headers=signed, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            with error:
                payload = json.loads(error.read() or b"{}")
            kind = (payload.get("__type") or "").rpartition("#")[2]
            if kind == "TransactionCanceledException":
                reasons = [None if r.get("Code") in (None, "None") else r["Code"]
                           for r in payload.get("CancellationReasons", [])]
                raise Cancelled(reasons) from None
            if kind == "ConditionalCheckFailedException":
                raise Cancelled(["ConditionalCheckFailed"]) from None
            if kind in RETRYABLE:
                raise Unavailable(RETRYABLE[kind], kind) from None
            if kind in {"ExpiredTokenException", "UnrecognizedClientException", "InvalidSignatureException"}:
                raise Unavailable("credentials_expired", kind) from None
            if kind == "IdempotentParameterMismatchException":
                raise Rejected("request token reused with different parameters") from None
            raise Rejected(f"{kind}: {payload.get('message') or payload.get('Message') or ''}") from None
        except (urllib.error.URLError, OSError) as error:
            raise Unavailable("network", str(getattr(error, "reason", error))) from None

    def _key(self, key):
        return {"pk": {"S": key[0]}, "sk": {"S": key[1]}}

    def _item(self, raw):
        item = {name: from_attribute(value) for name, value in raw.items()}
        ttl = item.get("ttl")
        if ttl is not None and ttl <= self._now():
            return None
        return item

    def get(self, pk, sk):
        response = self.call("GetItem", {"TableName": self.table, "Key": self._key((pk, sk)),
                                         "ConsistentRead": True})
        return self._item(response["Item"]) if "Item" in response else None

    def query(self, pk, *, prefix="", start=None, end=None, limit=None, reverse=False):
        expression = _Expression(self._now())
        condition = f"{expression.name('pk')} = {expression.value(pk)}"
        if start is not None or end is not None:
            sk = expression.name("sk")
            low = max(start or "", prefix) if prefix else (start or "")
            high = min(end, prefix + "\U0010ffff") if (prefix and end is not None) else (
                end if end is not None else prefix + "\U0010ffff")
            condition += f" AND {sk} BETWEEN {expression.value(low)} AND {expression.value(high)}"
        elif prefix:
            condition += f" AND begins_with({expression.name('sk')}, {expression.value(prefix)})"
        request = expression.attach({"TableName": self.table, "ConsistentRead": True,
                                     "ScanIndexForward": not reverse}, condition, "KeyConditionExpression")
        if limit is not None:
            # DynamoDB counts the rows it evaluates, before the filters below. One more than limit covers the
            # start row, which BETWEEN includes; a page that expired rows left short is continued.
            request["Limit"] = limit + 1
        items = []
        while True:
            response = self.call("Query", request)
            for raw in response.get("Items", []):
                item = self._item(raw)
                if item is None:
                    continue
                if prefix and not item["sk"].startswith(prefix):
                    continue
                if (start is not None and item["sk"] <= start) or (end is not None and item["sk"] >= end):
                    continue
                items.append(item)
                if limit is not None and len(items) >= limit:
                    return items
            if "LastEvaluatedKey" not in response:
                return items
            request["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    def _action(self, op):
        expression = _Expression(self._now())
        if isinstance(op, Put):
            body = {"TableName": self.table, "Item": {k: to_attribute(v) for k, v in op.item.items()}}
            return {"Put": expression.attach(body, expression.cond(op.cond))}
        if isinstance(op, Update):
            parts = []
            assignments = [f"{expression.name(k)} = {expression.value(v)}" for k, v in op.set_attrs.items()]
            if assignments:
                parts.append("SET " + ", ".join(assignments))
            if op.remove_attrs:
                parts.append("REMOVE " + ", ".join(expression.name(k) for k in op.remove_attrs))
            body = {"TableName": self.table, "Key": self._key(op.key)}
            if parts:
                body["UpdateExpression"] = " ".join(parts)
            return {"Update": expression.attach(body, expression.cond(op.cond))}
        if isinstance(op, Delete):
            body = {"TableName": self.table, "Key": self._key(op.key)}
            return {"Delete": expression.attach(body, expression.cond(op.cond))}
        body = {"TableName": self.table, "Key": self._key(op.key)}
        condition = expression.cond(op.cond) or f"attribute_exists({expression.name('pk')}) OR attribute_not_exists({expression.name('pk')})"
        return {"ConditionCheck": expression.attach(body, condition)}

    def transact(self, ops, token=""):
        validate_transaction(ops)
        for op in ops:
            if isinstance(op, Update) and not op.set_attrs and not op.remove_attrs:
                raise Rejected("an update must change something")
        request = {"TransactItems": [self._action(op) for op in ops]}
        if token:
            # The token covers identical network retries only; a re-planned WriteSet gets a new token, and
            # replays across plans are caught by the REQ# item instead (design 6.1).
            request["ClientRequestToken"] = request_token(token + ":" + json.dumps(request, sort_keys=True))
        self.call("TransactWriteItems", request)

    def put_if_absent(self, item):
        validate_item(item)
        expression = _Expression(self._now())
        body = {"TableName": self.table, "Item": {k: to_attribute(v) for k, v in item.items()}}
        try:
            self.call("PutItem", expression.attach(body, expression.cond(Absent())))
            return True
        except Cancelled:
            return False

    # Table management for tests and the conformance job (the production table is Terraform's, M5).
    def create_table(self):
        try:
            self.call("CreateTable", {
                "TableName": self.table,
                "AttributeDefinitions": [{"AttributeName": "pk", "AttributeType": "S"},
                                         {"AttributeName": "sk", "AttributeType": "S"}],
                "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"},
                              {"AttributeName": "sk", "KeyType": "RANGE"}],
                "BillingMode": "PAY_PER_REQUEST"})
        except Rejected as error:
            if "ResourceInUseException" not in str(error):
                raise

    def delete_table(self):
        try:
            self.call("DeleteTable", {"TableName": self.table})
        except Rejected as error:
            if "ResourceNotFoundException" not in str(error):
                raise


class FaultyItemStore:
    """Wraps a store and raises scripted faults before delegating (design 4.6 Faults).

    script is a list consumed one entry per transact: None (pass through), an exception instance to raise
    before the write, or ('after', exception) to commit and then raise (a crash between transact and
    response)."""

    def __init__(self, inner, script):
        self.inner, self.script = inner, list(script)
        self.transacts = 0

    def get(self, *args, **kwargs):
        return self.inner.get(*args, **kwargs)

    def query(self, *args, **kwargs):
        return self.inner.query(*args, **kwargs)

    def put_if_absent(self, item):
        return self.inner.put_if_absent(item)

    def transact(self, ops, token=""):
        self.transacts += 1
        fault = self.script.pop(0) if self.script else None
        if isinstance(fault, tuple) and fault[0] == "after":
            self.inner.transact(ops, token)
            raise fault[1]
        if fault is not None:
            raise fault
        return self.inner.transact(ops, token)

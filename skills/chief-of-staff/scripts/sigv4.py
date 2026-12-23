#!/usr/bin/env python3
"""AWS Signature Version 4 request signing with the standard library only (ledger design 11.2).

sign() returns the headers to send: the caller's headers plus Host, X-Amz-Date, an optional
X-Amz-Security-Token and Authorization. Every header passed in is signed. The steps follow the IAM user
guide "Create a signed AWS API request" [W19]; test_sigv4.py checks them against AWS's published example.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from urllib.parse import quote, urlsplit, parse_qsl

ALGORITHM = "AWS4-HMAC-SHA256"


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    session_token: str | None = None

    def __repr__(self):
        return f"Credentials(access_key={self.access_key[:4]}..., secret_key=<hidden>)"


def _hmac(key, text):
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def signing_key(secret_key, day, region, service):
    key = _hmac(("AWS4" + secret_key).encode("utf-8"), day)
    key = _hmac(key, region)
    key = _hmac(key, service)
    return _hmac(key, "aws4_request")


def canonical_query(query):
    pairs = sorted((quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{k}={v}" for k, v in pairs)


def canonical_request(method, url, headers, payload_hash):
    parts = urlsplit(url)
    path = quote(parts.path or "/", safe="/-_.~")
    names = sorted(headers, key=str.lower)
    canonical_headers = "".join(f"{name.lower()}:{' '.join(str(headers[name]).split())}\n" for name in names)
    signed = ";".join(name.lower() for name in names)
    return "\n".join([method, path, canonical_query(parts.query), canonical_headers, signed, payload_hash]), signed


def sign(method, url, headers, body, *, region, service, credentials, now=None):
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    result = {name: value for name, value in headers.items()
              if name.lower() not in {"host", "x-amz-date", "authorization", "x-amz-security-token"}}
    result["Host"] = urlsplit(url).netloc
    result["X-Amz-Date"] = stamp
    if credentials.session_token:
        result["X-Amz-Security-Token"] = credentials.session_token
    payload_hash = hashlib.sha256(body or b"").hexdigest()
    request, signed = canonical_request(method, url, result, payload_hash)
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, stamp, scope, hashlib.sha256(request.encode("utf-8")).hexdigest()])
    signature = hmac.new(signing_key(credentials.secret_key, day, region, service), to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    result["Authorization"] = (f"{ALGORITHM} Credential={credentials.access_key}/{scope}, "
                               f"SignedHeaders={signed}, Signature={signature}")
    return result

"""Read-only connector interface (contracts/connector.md).

Gate GT05: a connector class may define no public method other than `list`
and `get`. `ReadOnlyConnector.__init_subclass__` refuses any other at class
creation time, so a write, send or update method cannot exist on a fake or
live connector.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

STORES = ("calendar", "mail", "chat", "linear", "docs")
PUBLIC_METHODS = frozenset({"list", "get"})


@dataclass(frozen=True)
class Query:
    since: datetime | None = None        # updated_at >= since
    until: datetime | None = None        # at < until
    person_ids: tuple[str, ...] = ()     # any of from/to/cc/attendees
    thread_id: str | None = None
    series_id: str | None = None
    text: str | None = None              # case-insensitive substring of title or body
    limit: int = 200


class Connector(Protocol):
    store: str

    def list(self, query: Query) -> list[dict]: ...

    def get(self, record_id: str) -> dict | None: ...


class ConnectorUnavailable(Exception):
    """The store is not configured. Callers treat it as "source absent", never as empty."""

    def __init__(self, store: str, reason: str):
        super().__init__(f"{store}: {reason}")
        self.store = store
        self.reason = reason


class ConnectorIncomplete(ConnectorUnavailable):
    """The store was read only in part. `records` holds what was read and matches the query.

    A caller may show these records. It must not take a missing record for an
    absent one, and must not move the starting point of its next read.
    """

    def __init__(self, store: str, reason: str, records: list[dict]):
        super().__init__(store, reason)
        self.records = records


class ReadOnlyConnector:
    """Base class every connector implementation must extend."""

    store: str

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        extra = sorted(name for name, value in vars(cls).items()
                       if callable(value) and not name.startswith("_") and name not in PUBLIC_METHODS)
        if extra:
            raise TypeError(f"{cls.__name__} defines public methods outside list/get: {extra}")

    def list(self, query: Query) -> list[dict]:
        raise NotImplementedError

    def get(self, record_id: str) -> dict | None:
        raise NotImplementedError

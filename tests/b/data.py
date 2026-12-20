"""Small fictional records for the stream B tests (Sample Co., sample.example)."""

from __future__ import annotations

import os
import tempfile
from unittest import mock

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import contracts, ids
from deskstack.connectors.base import ReadOnlyConnector

NOW = "2027-01-12T10:00:00+09:00"
URL = "https://docs.sample.example/"


def person(person_id: str, display: str) -> dict:
    return {"person_id": person_id, "display": display}


SELF = person("p-self", "自分")
MORI = person("p-mori-ken", "森 健")
AOKI = person("p-aoki", "青木")
OGAWA = person("p-ogawa", "小川")


def attendees(*people, organizer=None, self_response="accepted"):
    rows = [{"person": SELF, "response": self_response}]
    for p in people:
        row = {"person": p, "response": "accepted"}
        if organizer is p:
            row["organizer"] = True
        rows.append(row)
    return rows


def event(local_id: str, start: str, end: str, title="会議", *, series=None, people=(MORI,),
          organizer=None, attachments=(), description="", self_only=False,
          self_response="accepted", status="confirmed", updated_at=None) -> dict:
    data = {"start": start, "end": end, "self_response": self_response, "self_only": self_only,
            "description": description, "status": status}
    if series:
        data["series_id"] = series
    record = {
        "v": 1, "id": f"calendar:{local_id}", "store": "calendar", "kind": "event", "title": title,
        "at": start, "updated_at": updated_at or "2027-01-11T09:00:00+09:00",
        "people": {"attendees": [] if self_only else attendees(*people, organizer=organizer,
                                                                self_response=self_response)},
        "links": [{"rel": "attachment", "url": URL + a, "title": a} for a in attachments],
        "body": {"role": "data", "text": description}, "data": data,
    }
    errors = contracts.validate(record, contracts.load_schema("record"))
    assert not errors, errors
    return record


def message(local_id: str, at: str, sender: dict, text: str, *, store="mail") -> dict:
    if store == "mail":
        data = {"thread_id": f"t-{local_id}", "sent_by_self": False, "direct_to_self": True,
                "automated": False}
        kind, people = "message", {"from": sender, "to": [SELF]}
    else:
        data = {"channel_id": "c-kite", "mentions_self": True, "dm": False}
        kind, people = "chat_message", {"from": sender}
    record = {"v": 1, "id": f"{store}:{local_id}", "store": store, "kind": kind, "title": text[:40],
              "at": at, "updated_at": at, "people": people, "links": [],
              "body": {"role": "data", "text": text}, "data": data}
    assert not contracts.validate(record, contracts.load_schema("record"))
    return record


def document(local_id: str, at: str, title: str, doc_type: str, *, series=None, event_id=None) -> dict:
    data = {"doc_type": doc_type}
    if series:
        data["series_id"] = series
    if event_id:
        data["event_id"] = event_id
    record = {"v": 1, "id": f"docs:{local_id}", "store": "docs", "kind": "document", "title": title,
              "at": at, "updated_at": at, "people": {},
              "links": [{"rel": "self", "url": URL + local_id, "title": title}],
              "body": {"role": "data", "text": title}, "data": data}
    assert not contracts.validate(record, contracts.load_schema("record"))
    return record


def issue(local_id: str, at: str, title: str) -> dict:
    record = {"v": 1, "id": f"linear:{local_id}", "store": "linear", "kind": "issue", "title": title,
              "at": at, "updated_at": at, "people": {}, "links": [],
              "body": {"role": "data", "text": title},
              "data": {"key": "SMP-1", "state": "open", "assignee_is_self": True}}
    assert not contracts.validate(record, contracts.load_schema("record"))
    return record


class ListConnector(ReadOnlyConnector):
    """In-memory read-only connector over a fixed record list."""

    def __init__(self, store: str, records: list[dict]):
        self.store = store
        self.records = records
        self.calls = 0

    def list(self, query):
        self.calls += 1
        return sorted(self.records, key=lambda r: (r["at"], r["id"]))

    def get(self, record_id):
        return next((r for r in self.records if r["id"] == record_id), None)


class StateDir:
    """Context manager: a temporary DESKSTACK_HOME with a fixed clock and seed."""

    def __init__(self, now: str = NOW):
        self.now = now

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name,
                                                "DESKSTACK_NOW": self.now, "DESKSTACK_SEED": "1"})
        self.env.start()
        ids.reset()
        return self.tmp.name

    def at(self, moment: str) -> None:
        os.environ["DESKSTACK_NOW"] = moment

    def __exit__(self, *exc):
        self.env.stop()
        self.tmp.cleanup()
        ids.reset()

"""Fake connector over the Sample Co. fixtures (contracts/connector.md, stream C).

Reads `<fixture root>/<NN>-<store dir>/records.jsonl` and answers `list` and
`get` the way a live connector would, with three fixture-only rules:

- a record is visible only once `fixture.visible_from` (default: the fixture
  clock) is at or before `deskstack.clock.now()`, so advancing `DESKSTACK_NOW`
  makes injected events appear;
- the `fixture` key (visibility, traps, eval cases) is removed from every
  record returned (gate GT10: the answer key never reaches product code);
- `DESKSTACK_SOURCES` (comma list) removes stores; opening a removed store
  raises `ConnectorUnavailable`.

The fixture root is `config["fixtures"]`, else `DESKSTACK_FIXTURES`, else
`fixtures/sample-co` in the repository.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from deskstack import clock
from deskstack.connectors.base import STORES, ConnectorUnavailable, Query, ReadOnlyConnector

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ROOT = REPO_ROOT / "fixtures" / "sample-co"

# Source store -> fixture directory.
STORE_DIRS = {
    "calendar": "03-calendar",
    "mail": "04-mail",
    "chat": "05-chat",
    "linear": "06-linear",
    "docs": "07-docs-and-minutes",
}


def fixture_root(config: dict | None = None) -> Path:
    configured = (config or {}).get("fixtures") or os.environ.get("DESKSTACK_FIXTURES")
    return Path(configured) if configured else DEFAULT_ROOT


def available_sources() -> tuple[str, ...]:
    """Stores named by DESKSTACK_SOURCES, or all five when unset."""
    raw = os.environ.get("DESKSTACK_SOURCES")
    if raw is None:
        return STORES
    return tuple(s.strip() for s in raw.split(",") if s.strip())


def _people_ids(record: dict) -> set[str]:
    people = record.get("people", {})
    found = {people.get("from", {}).get("person_id")}
    for key in ("to", "cc"):
        found.update(p.get("person_id") for p in people.get(key, []))
    found.update(a["person"].get("person_id") for a in people.get("attendees", []))
    found.discard(None)
    return found


def _matches(record: dict, query: Query) -> bool:
    if query.since is not None and clock.parse(record["updated_at"]) < query.since:
        return False
    if query.until is not None and clock.parse(record["at"]) >= query.until:
        return False
    if query.person_ids and not _people_ids(record) & set(query.person_ids):
        return False
    data = record.get("data", {})
    if query.thread_id is not None and data.get("thread_id") != query.thread_id:
        return False
    if query.series_id is not None and data.get("series_id") != query.series_id:
        return False
    if query.text is not None:
        needle = query.text.casefold()
        if needle not in record["title"].casefold() and needle not in record["body"]["text"].casefold():
            return False
    return True


class FakeConnector(ReadOnlyConnector):
    """Read-only view of one fixture store at the current clock."""

    def __init__(self, store: str, config: dict | None = None):
        if store not in STORE_DIRS:
            raise ValueError(f"unknown store {store!r}")
        if store not in available_sources():
            raise ConnectorUnavailable(store, "removed by DESKSTACK_SOURCES")
        self.store = store
        self._path = fixture_root(config) / STORE_DIRS[store] / "records.jsonl"
        if not self._path.is_file():
            raise ConnectorUnavailable(store, f"fixture file missing: {STORE_DIRS[store]}/records.jsonl")
        with self._path.open(encoding="utf-8") as handle:
            self._records = [json.loads(line) for line in handle if line.strip()]

    def _visible(self) -> list[dict]:
        now = clock.now()
        default_from = clock.parse(clock.FIXTURE_NOW)
        out = []
        for record in self._records:
            shown_from = record.get("fixture", {}).get("visible_from")
            if (clock.parse(shown_from) if shown_from else default_from) <= now:
                clean = copy.deepcopy(record)
                clean.pop("fixture", None)
                out.append(clean)
        return out

    def list(self, query: Query) -> list[dict]:
        rows = [r for r in self._visible() if _matches(r, query)]
        rows.sort(key=lambda r: (clock.parse(r["at"]), r["id"]))
        return rows[: query.limit]

    def get(self, record_id: str) -> dict | None:
        for record in self._visible():
            if record["id"] == record_id:
                return record
        return None

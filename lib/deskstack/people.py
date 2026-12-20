"""The shared map of people, meetings and the names the owner uses (principle 34).

The map is three JSON files in one directory: `people.json`, `meetings.json`
and `aliases.json`, each a list of objects valid against
contracts/schemas/internal.schema.json (`#/$defs/person`, `meeting`, `alias`).
A file may also hold an object with one list value (for example
`{"people": [...]}`). The default directory is `DESKSTACK_HOME/map`.

`resolve` returns every person a phrase can mean. Two people who share a
family name are both returned, so the caller asks instead of guessing
(U1-2, G1-1).
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from deskstack import contracts, store

HONORIFICS = ("さん", "様", "さま", "氏", "くん", "君", "ちゃん")


class MapError(ValueError):
    """A map file is missing or does not match its schema."""


def _norm(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).lower()


def _strip_honorific(text: str) -> str:
    for suffix in HONORIFICS:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _load_list(path: Path, definition: str) -> list[dict]:
    if not path.exists():
        raise MapError(f"map file missing: {path.name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        if len(lists) != 1:
            raise MapError(f"{path.name}: expected a list or an object with one list")
        data = lists[0]
    schema = contracts.load_schema("internal")
    for index, entry in enumerate(data):
        errors = contracts.validate(entry, schema["$defs"][definition], root=schema)
        if errors:
            raise MapError(f"{path.name}[{index}]: " + "; ".join(errors))
    return data


@dataclass(frozen=True)
class PeopleMap:
    people: tuple[dict, ...]
    meetings: tuple[dict, ...]
    aliases: tuple[dict, ...]

    def person(self, person_id: str) -> dict | None:
        return next((p for p in self.people if p["person_id"] == person_id), None)

    def meeting(self, series_id: str) -> dict | None:
        return next((m for m in self.meetings if m["series_id"] == series_id), None)

    def _alias_targets(self, phrase: str) -> list[str]:
        key = _norm(phrase)
        return [a["refers_to"] for a in self.aliases
                if _norm(a["phrase"]) == key or _norm(_strip_honorific(a["phrase"])) == key]

    def resolve(self, text: str) -> list[dict]:
        """Every person `text` can name: full name, family name, kana or an alias.

        The result is ordered as in people.json. An empty list means nobody
        matched; more than one means the caller must ask which person.
        """
        key = _norm(_strip_honorific(text.strip()))
        if not key:
            return []
        found: set[str] = set(t for t in self._alias_targets(text) if t.startswith("p-"))
        found |= set(t for t in self._alias_targets(_strip_honorific(text.strip()))
                     if t.startswith("p-"))
        for person in self.people:
            display = person["display"]
            names = {_norm(display), _norm(display.split()[0]) if display.split() else ""}
            if person.get("kana"):
                names |= {_norm(person["kana"]), _norm(person["kana"].split()[0])}
            if key in names:
                found.add(person["person_id"])
        return [p for p in self.people if p["person_id"] in found]

    def resolve_one(self, text: str) -> dict | None:
        """The one person `text` names, or None when nobody or several match.

        An alias the owner wrote ("森さん" -> p-mori-ken) wins over a family
        name shared by several people; without one, the caller asks.
        """
        targets = [t for t in self._alias_targets(text) if t.startswith("p-")]
        targets = targets or [t for t in self._alias_targets(_strip_honorific(text.strip()))
                              if t.startswith("p-")]
        if len(set(targets)) == 1:
            return self.person(targets[0])
        found = self.resolve(text)
        return found[0] if len(found) == 1 else None

    def meeting_in(self, text: str) -> dict | None:
        """The meeting series a sentence mentions by alias or full title, or None if several."""
        key = _norm(text)
        hits = {a["refers_to"] for a in self.aliases
                if a["refers_to"].startswith("s-") and _norm(a["phrase"]) in key}
        hits |= {m["series_id"] for m in self.meetings if _norm(m["title"]) in key}
        return self.meeting(hits.pop()) if len(hits) == 1 else None

    def meeting_by_alias(self, text: str) -> dict | None:
        """The meeting series a phrase names ("いつもの定例"), or None.

        An alias match wins; otherwise a phrase equal to one meeting title.
        """
        for target in self._alias_targets(text):
            if target.startswith("s-") and self.meeting(target):
                return self.meeting(target)
        key = _norm(text)
        titled = [m for m in self.meetings if _norm(m["title"]) == key]
        return titled[0] if len(titled) == 1 else None


def load(directory: str | Path | None = None) -> PeopleMap:
    """Read and validate the three map files."""
    root = Path(directory) if directory else store.home() / "map"
    return PeopleMap(
        people=tuple(_load_list(root / "people.json", "person")),
        meetings=tuple(_load_list(root / "meetings.json", "meeting")),
        aliases=tuple(_load_list(root / "aliases.json", "alias")),
    )

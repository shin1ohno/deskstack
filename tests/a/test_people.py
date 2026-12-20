"""People map: same family name returns everyone; aliases name a meeting series."""

import json
import tempfile
import unittest
from pathlib import Path

from tests.a import HomeTestCase
from deskstack import people

PEOPLE = [
    {"person_id": "p-self", "display": "利用者", "role": "self"},
    {"person_id": "p-mori-ken", "display": "森 健", "kana": "もり けん", "role": "peer"},
    {"person_id": "p-mori-mayu", "display": "森 まゆ", "kana": "もり まゆ", "role": "other_dept"},
    {"person_id": "p-aoki", "display": "青木 誠", "kana": "あおき まこと", "role": "manager"},
]
MEETINGS = [
    {"series_id": "s-kite-weekly", "title": "Kite 定例", "decider": "p-aoki",
     "keywords": ["Kite"]},
    {"series_id": "s-numbers", "title": "週次の数字レビュー", "decider": "p-aoki",
     "keywords": ["数字"]},
]
ALIASES = [
    {"phrase": "いつもの定例", "refers_to": "s-kite-weekly"},
    {"phrase": "部長", "refers_to": "p-aoki"},
]


def write_map(root: Path, people_list=PEOPLE, wrap=False) -> None:
    (root / "people.json").write_text(
        json.dumps({"people": people_list} if wrap else people_list, ensure_ascii=False),
        encoding="utf-8")
    (root / "meetings.json").write_text(json.dumps(MEETINGS, ensure_ascii=False), encoding="utf-8")
    (root / "aliases.json").write_text(json.dumps(ALIASES, ensure_ascii=False), encoding="utf-8")


class PeopleMapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write_map(self.root)
        self.map = people.load(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self, text):
        return [p["person_id"] for p in self.map.resolve(text)]

    def test_shared_family_name_returns_both_people(self):
        self.assertEqual(self.ids("森さん"), ["p-mori-ken", "p-mori-mayu"])

    def test_full_name_returns_one_person(self):
        self.assertEqual(self.ids("森 まゆさん"), ["p-mori-mayu"])
        self.assertEqual(self.ids("もり けん"), ["p-mori-ken"])

    def test_alias_names_a_person(self):
        self.assertEqual(self.ids("部長"), ["p-aoki"])

    def test_unknown_name_returns_nobody(self):
        self.assertEqual(self.ids("小川さん"), [])

    def test_alias_names_the_meeting_series(self):
        self.assertEqual(self.map.meeting_by_alias("いつもの定例")["series_id"], "s-kite-weekly")
        self.assertEqual(self.map.meeting_by_alias("Kite 定例")["series_id"], "s-kite-weekly")
        self.assertIsNone(self.map.meeting_by_alias("知らない会"))

    def test_wrapped_list_is_accepted(self):
        write_map(self.root, wrap=True)
        self.assertEqual(len(people.load(self.root).people), 4)

    def test_invalid_person_is_refused(self):
        write_map(self.root, people_list=PEOPLE + [{"person_id": "x", "display": "誰か",
                                                    "role": "peer"}])
        with self.assertRaises(people.MapError):
            people.load(self.root)

    def test_missing_file_is_refused(self):
        (self.root / "aliases.json").unlink()
        with self.assertRaises(people.MapError):
            people.load(self.root)


class DefaultDirectoryTest(HomeTestCase):
    def test_default_directory_is_home_map(self):
        root = Path(self.home) / "map"
        root.mkdir()
        write_map(root)
        self.assertEqual(len(people.load().meetings), 2)

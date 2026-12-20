"""C1, gate GT09: the fixtures hold fictional people and example domains only."""

import json
import subprocess
import sys
import unittest

from tests import REPO_ROOT
from tests.c import FIXTURES, copy_fixtures
from deskstack.commands import fixtures


def people_errors(report):
    return [e for e in report["errors"] if "unregistered person" in e or "no person_id" in e
            or "differs from the registry" in e]


class FictionalTest(unittest.TestCase):
    def test_every_person_is_registered(self):
        report = fixtures.validate(FIXTURES, fixtures.load_catalogue())
        self.assertEqual(people_errors(report), [])

    def test_privacy_scanner_finds_nothing_in_the_fixtures(self):
        done = subprocess.run([sys.executable, str(REPO_ROOT / "tools" / "check_privacy.py"), "--root",
                               str(FIXTURES)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_every_address_and_url_uses_the_example_domain(self):
        for path in FIXTURES.rglob("*.json*"):
            text = path.read_text(encoding="utf-8")
            for token in text.replace('"', " ").split():
                if "@" in token and "." in token:
                    self.assertTrue(token.rstrip(",").endswith("sample.example"), f"{path.name}: {token}")
                if token.startswith("https://") or token.startswith("http://"):
                    self.assertTrue(token.startswith("https://sample.example/"), f"{path.name}: {token}")

    # Negative controls: the same checks fail on a copy with one unregistered person.
    def test_an_unregistered_person_fails_validation(self):
        holder, root = copy_fixtures()
        self.addCleanup(holder.cleanup)
        path = root / "05-chat" / "records.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[0]["people"]["from"] = {"person_id": "p-tanaka", "display": "田中 一郎",
                                     "address": "tanaka@sample.example"}
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        errors = people_errors(fixtures.validate(root, fixtures.load_catalogue()))
        self.assertEqual(errors, [f"{rows[0]['id']}: unregistered person p-tanaka"])

    def test_a_registered_id_with_another_name_fails_validation(self):
        holder, root = copy_fixtures()
        self.addCleanup(holder.cleanup)
        path = root / "04-mail" / "records.jsonl"
        path.write_text(path.read_text(encoding="utf-8").replace("小川 恵", "小川 真一", 1), encoding="utf-8")
        self.assertTrue(people_errors(fixtures.validate(root, fixtures.load_catalogue())))

    def test_a_real_looking_address_in_a_fixture_fails_validation(self):
        holder, root = copy_fixtures()
        self.addCleanup(holder.cleanup)
        path = root / "12-team-corrections" / "corrections.jsonl"
        leak = "taro" + "@" + "corp.co.jp"
        path.write_text(path.read_text(encoding="utf-8").replace("ほしい", "ほしい " + leak, 1), encoding="utf-8")
        errors = fixtures.validate(root, fixtures.load_catalogue())["errors"]
        self.assertTrue(any(e.startswith("privacy: ") and "email" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()

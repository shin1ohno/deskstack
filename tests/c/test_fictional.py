"""C1, gate GT09: the fixtures hold fictional people and example domains only."""

import copy
import json
import subprocess
import sys
import unittest
from unittest import mock

from tests import REPO_ROOT
from tests.c import FIXTURES, copy_fixtures
from deskstack import contracts
from deskstack.commands import fixtures


def people_errors(report):
    return [e for e in report["errors"] if "unregistered person" in e or "no person_id" in e
            or "differs from the registry" in e]


def record_schema_for_real_data():
    """record.schema.json as it must become for real sources: any address, https link and issue key."""
    schema = copy.deepcopy(contracts.load_schema("record"))
    defs = schema["$defs"]
    defs["person"]["properties"]["address"] = {"type": "string"}
    defs["link"]["properties"]["url"] = {"type": "string", "pattern": "^https://"}
    defs["issue"]["properties"]["data"]["properties"]["key"] = {"type": "string"}
    return schema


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


class FixtureRecordSchemaTest(unittest.TestCase):
    """Committed records stay under the strict fixture-record schema when the product record schema accepts real data.

    The addresses and links use the RFC 2606 example domains, which the
    privacy scanner allows, so only the schema check can refuse them.
    """

    def setUp(self):
        self.real = record_schema_for_real_data()
        load = contracts.load_schema
        patcher = mock.patch.object(contracts, "load_schema",
                                    lambda name: self.real if name == "record" else load(name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def first_record_errors(self, store, edit):
        """Schema errors `validate` reports for the first record of `store` after `edit` changes it."""
        holder, root = copy_fixtures()
        self.addCleanup(holder.cleanup)
        path = root / store / "records.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        edit(rows[0])
        self.assertEqual(contracts.validate(rows[0], self.real), [], "the edited record must be a valid real record")
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        errors = fixtures.validate(root, fixtures.load_catalogue())["errors"]
        return [e for e in errors if e.startswith(f"{store}/records.jsonl#1: ")]

    def test_the_committed_fixtures_pass(self):
        self.assertEqual(fixtures.validate(FIXTURES, fixtures.load_catalogue())["errors"], [])

    def test_an_address_outside_the_sample_company_is_refused(self):
        def edit(record):
            record["people"]["from"]["address"] = "nakamura@example.com"
        errors = self.first_record_errors("04-mail", edit)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("address", errors[0])

    def test_a_link_outside_the_sample_company_is_refused_in_every_source_store(self):
        def edit(record):
            record["links"] = [{"rel": "self", "url": "https://example.com/x"}]
        for store in ("03-calendar", "04-mail", "05-chat", "06-linear", "07-docs-and-minutes"):
            with self.subTest(store=store):
                errors = self.first_record_errors(store, edit)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("url", errors[0])

    def test_an_issue_key_of_another_team_is_refused(self):
        def edit(record):
            record["data"]["key"] = "ABC-101"
        errors = self.first_record_errors("06-linear", edit)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("key", errors[0])


if __name__ == "__main__":
    unittest.main()

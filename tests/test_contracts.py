import unittest

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import contracts


def calendar_record(**data):
    record = {
        "v": 1, "id": "calendar:ev-1", "store": "calendar", "kind": "event",
        "title": "Kite 定例", "at": "2027-01-13T10:00:00+09:00",
        "updated_at": "2027-01-12T09:00:00+09:00", "people": {}, "links": [],
        "body": {"role": "data", "text": "議題は未定"},
        "data": {"start": "2027-01-13T10:00:00+09:00", "end": "2027-01-13T11:00:00+09:00",
                 "self_response": "accepted", "self_only": False},
    }
    record["data"].update(data)
    return record


class SchemaSubsetTest(unittest.TestCase):
    def test_every_contract_schema_uses_only_the_subset(self):
        names = contracts.schema_names()
        self.assertEqual(len(names), 14)
        for name in names:
            with self.subTest(schema=name):
                self.assertEqual(contracts.check_schema(contracts.load_schema(name), name), [])

    def test_keyword_outside_the_subset_is_reported(self):
        errors = contracts.check_schema({"type": "object", "oneOf": [{"type": "string"}]})
        self.assertEqual(len(errors), 1)
        self.assertIn("oneOf", errors[0])

    def test_unresolved_reference_is_reported(self):
        errors = contracts.check_schema({"$ref": "#/$defs/missing"})
        self.assertEqual(len(errors), 1)


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.schema = contracts.load_schema("record")

    def test_valid_event_record_passes(self):
        self.assertEqual(contracts.validate(calendar_record(), self.schema), [])

    def test_discriminator_applies_the_kind_definition(self):
        # An event carrying message data must fail through x-discriminator.
        record = calendar_record()
        record["data"] = {"thread_id": "t-1", "sent_by_self": False,
                          "direct_to_self": True, "automated": False}
        errors = contracts.validate(record, self.schema)
        self.assertTrue(any("start" in e for e in errors), errors)

    def test_body_must_be_marked_as_data(self):
        record = calendar_record()
        record["body"]["role"] = "instruction"
        self.assertNotEqual(contracts.validate(record, self.schema), [])

    def test_timestamp_without_offset_is_rejected(self):
        record = calendar_record()
        record["at"] = "2027-01-13T10:00:00"
        self.assertNotEqual(contracts.validate(record, self.schema), [])

    def test_url_outside_example_domain_is_rejected(self):
        record = calendar_record()
        record["links"] = [{"rel": "self", "url": "https://" + "docs.other.test/x"}]
        self.assertNotEqual(contracts.validate(record, self.schema), [])


if __name__ == "__main__":
    unittest.main()

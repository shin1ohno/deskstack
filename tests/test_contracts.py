import json
import unittest

from tests import REPO_ROOT  # noqa: F401  (puts lib/ on sys.path)
from deskstack import contracts

# L1 to L8 and the two daily summaries.
LOOPS = ("L1", "L2", "L3", "L4", "L5", "L6", "L7", "L8", "morning", "evening")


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
        self.assertEqual(len(names), 17)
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

    def test_a_fraction_of_a_second_may_have_any_number_of_digits(self):
        for fraction in (".5", ".456", ".1234567"):
            with self.subTest(fraction=fraction):
                record = {**calendar_record(), "at": f"2027-01-13T10:00:00{fraction}Z"}
                self.assertEqual(contracts.validate(record, self.schema), [])
        record = {**calendar_record(), "at": "2027-01-13T10:00:61.5Z"}
        self.assertEqual(len(contracts.validate(record, self.schema)), 1)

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

    def test_record_of_a_real_source_passes(self):
        record = calendar_record(all_day=True, series_id="s-" + "0f" * 16)
        record.update(id="calendar:" + "0f" * 16, source_id="abc123DEF_20270113T010000Z")
        record["people"] = {"attendees": [
            {"person": {"display": f"Guest {n}", "address": f"Guest.{n}+kite@example.com"},
             "response": "accepted"} for n in range(60)]}
        record["links"] = [{"rel": "self", "url": "https://example.com/calendar/event?eid=QWJj&ctz=Asia/Tokyo"}]
        record["body"] = {"role": "data", "text": "あ" * 20000, "truncated": True}
        self.assertEqual(contracts.validate(record, self.schema), [])

    def test_issue_key_of_any_team_passes(self):
        record = calendar_record()
        record.update(id="linear:i-1", store="linear", kind="issue")
        for key, accepted in (("AB1-160", True), ("SMP-1", True), ("ab-1", False), ("AB1", False)):
            with self.subTest(key=key):
                record["data"] = {"key": key, "state": "open", "assignee_is_self": True}
                self.assertEqual(contracts.validate(record, self.schema) == [], accepted)

    def test_links_must_be_https_and_addresses_must_be_addresses(self):
        for url in ("http://example.com/x", "javascript:alert(1)", "https://example.com/a b", "https://"):
            with self.subTest(url=url):
                record = calendar_record()
                record["links"] = [{"rel": "self", "url": url}]
                self.assertNotEqual(contracts.validate(record, self.schema), [])
        record = calendar_record()
        record["people"] = {"from": {"display": "青木", "address": "aoki"}}
        self.assertNotEqual(contracts.validate(record, self.schema), [])


class PersonTest(unittest.TestCase):
    """The people map holds real people; the committed fixture registry holds fictional ones only."""

    def errors(self, definition, **changes):
        root = contracts.load_schema("internal")
        person = {"person_id": "p-aoki", "display": "青木", "role": "peer", **changes}
        return contracts.validate(person, root["$defs"][definition], root=root)

    def test_map_accepts_any_address(self):
        self.assertEqual(self.errors("person", address="Aoki.Kite+x@example.com"), [])
        self.assertNotEqual(self.errors("person", address="aoki"), [])

    def test_fixture_person_is_limited_to_the_sample_company(self):
        self.assertEqual(self.errors("fixture_person", address="aoki@sample.example"), [])
        self.assertNotEqual(self.errors("fixture_person", address="aoki@example.com"), [])

    def test_every_committed_person_is_a_fixture_person(self):
        root = contracts.load_schema("internal")
        path = REPO_ROOT / "fixtures" / "sample-co" / "02-people-and-map" / "people.json"
        people = json.loads(path.read_text(encoding="utf-8"))
        self.assertGreater(len(people), 0)
        for person in people:
            with self.subTest(person=person["person_id"]):
                self.assertEqual(contracts.validate(person, root["$defs"]["fixture_person"], root=root), [])


class FixtureRecordTest(unittest.TestCase):
    """The fictional-data rules of committed fixtures (Sample Co. only)."""

    def setUp(self):
        self.schema = contracts.load_schema("fixture-record")

    def test_sample_company_record_passes(self):
        record = calendar_record()
        record["people"] = {"from": {"display": "青木", "address": "aoki@sample.example"}}
        record["links"] = [{"rel": "self", "url": "https://docs.sample.example/x"}]
        record["fixture"] = {"cases": ["L1-1"]}
        self.assertEqual(contracts.validate(record, self.schema), [])

    def test_address_outside_the_sample_company_is_rejected(self):
        record = calendar_record()
        record["people"] = {"from": {"display": "青木", "address": "aoki@example.com"}}
        self.assertNotEqual(contracts.validate(record, self.schema), [])

    def test_link_outside_the_sample_company_is_rejected(self):
        record = calendar_record()
        record["links"] = [{"rel": "self", "url": "https://example.com/x"}]
        self.assertNotEqual(contracts.validate(record, self.schema), [])

    def test_only_sample_issue_keys_pass(self):
        record = calendar_record()
        record.update(id="linear:i-1", store="linear", kind="issue")
        for key, accepted in (("SMP-12", True), ("ABC-12", False)):
            with self.subTest(key=key):
                record["data"] = {"key": key, "state": "open", "assignee_is_self": True}
                self.assertEqual(contracts.validate(record, self.schema) == [], accepted)


class BatchTest(unittest.TestCase):
    """One read of one source: a read that is not complete always says why."""

    def errors(self, **changes):
        batch = {"v": 1, "run": 41, "store": "mail",
                 "range": {"since": "2027-01-12T09:00:00+09:00", "until": "2027-01-12T10:00:00+09:00"},
                 "read_at": "2027-01-12T10:00:05+09:00", "status": "complete", "count": 3}
        batch.update(changes)
        return contracts.validate(batch, contracts.load_schema("batch"))

    def test_complete_read_passes_even_with_no_records(self):
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.errors(count=0), [])

    def test_truncated_and_failed_reads_need_a_reason(self):
        self.assertNotEqual(self.errors(status="truncated"), [])
        self.assertNotEqual(self.errors(status="failed", count=0), [])
        self.assertEqual(self.errors(status="truncated", reason="more_pages"), [])
        self.assertEqual(self.errors(status="failed", reason="not_connected", count=0), [])

    def test_complete_read_cannot_carry_a_reason(self):
        self.assertNotEqual(self.errors(reason="more_pages"), [])

    def test_reason_must_fit_the_status(self):
        self.assertNotEqual(self.errors(status="truncated", reason="not_connected"), [])
        self.assertNotEqual(self.errors(status="failed", reason="more_pages", count=0), [])

    def test_failed_read_cannot_claim_records(self):
        self.assertNotEqual(self.errors(status="failed", reason="tool_error", count=3), [])

    def test_free_text_reason_is_rejected(self):
        # Error text from a source can quote a message, so it is never stored.
        self.assertNotEqual(self.errors(status="failed", reason="Error: thread about Kite", count=0), [])

    def test_read_without_its_range_is_rejected(self):
        self.assertNotEqual(self.errors(range={"since": "2027-01-12T09:00:00+09:00"}), [])


class RunTest(unittest.TestCase):
    def errors(self, **changes):
        run = {"v": 1, "loop": "L1", "run": 41, "started_at": "2027-01-12T10:00:00+09:00",
               "expires_at": "2027-01-12T10:10:00+09:00", "state": "running"}
        run.update(changes)
        return contracts.validate(run, contracts.load_schema("run"))

    def test_every_loop_and_summary_can_run(self):
        for loop in LOOPS:
            with self.subTest(loop=loop):
                self.assertEqual(self.errors(loop=loop), [])

    def test_unknown_loop_or_state_is_rejected(self):
        self.assertNotEqual(self.errors(loop="L9"), [])
        self.assertNotEqual(self.errors(state="maybe"), [])

    def test_run_number_starts_at_one(self):
        self.assertNotEqual(self.errors(run=0), [])


class LoopScheduleTest(unittest.TestCase):
    """The owner's timetable (spec-v2) must be expressible in config/loops.json."""

    TIMETABLE = {
        "L1": {"every_minutes": 30, "at": ["17:00"]},
        "L2": {"every_minutes": 30},
        "L3": {"every_minutes": 30},
        "L4": {"at": ["08:30", "17:30"]},
        "L5": {"after_event": {"event": "meeting_end", "minutes": [15, 120]}},
        "L6": {"at": ["17:30"], "weekdays": ["fri"]},
        "L7": {"at": ["09:00"], "weekdays": ["mon"]},
        "L8": {"every_minutes": 10},
        "morning": {"at": ["08:30"]},
        "evening": {"at": ["17:30"]},
    }

    def errors(self, loop="L1", **entry):
        root = contracts.load_schema("internal")
        row = {"loop": loop, "requires_any": [], "requires_all": [], "interval_minutes": 30,
               "implemented": False, **entry}
        return contracts.validate({"loops": [row]}, root["$defs"]["loops_config"], root=root)

    def test_the_whole_timetable_passes(self):
        self.assertEqual(sorted(self.TIMETABLE), sorted(LOOPS))
        for loop, schedule in self.TIMETABLE.items():
            with self.subTest(loop=loop):
                self.assertEqual(self.errors(loop, schedule=schedule), [])

    def test_schedule_is_optional(self):
        self.assertEqual(self.errors(), [])

    def test_impossible_schedules_are_rejected(self):
        for schedule in ({"at": ["24:00"]}, {"at": ["8:30"]}, {"at": []}, {"every_minutes": 5},
                         {"weekdays": ["friday"]}, {"after_event": {"event": "meeting_end"}},
                         {"cron": "*/10 * * * *"}):
            with self.subTest(schedule=schedule):
                self.assertNotEqual(self.errors(schedule=schedule), [])

    def test_env_record_accepts_every_configured_loop(self):
        env = {"v": 1, "probed_at": "2027-01-12T10:00:00+09:00", "sources": {}, "approved_models": [],
               "harness_model": "harness", "loops": [{"loop": loop, "candidate": True} for loop in LOOPS],
               "approval": {"asked_at": "2027-01-12T10:00:00+09:00", "loops": list(LOOPS)}}
        self.assertEqual(contracts.validate(env, contracts.load_schema("env")), [])


if __name__ == "__main__":
    unittest.main()

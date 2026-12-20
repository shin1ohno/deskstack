"""Journal: begin writes nothing, end appends one schema-valid line with the times."""

from tests.a import HomeTestCase
from deskstack import contracts, journal, store


class JournalTest(HomeTestCase):
    def test_begin_writes_nothing_and_end_appends_one_line(self):
        entry = journal.begin("user", subject="来週の会議の資料探し")
        self.assertEqual(store.read_all("journal"), [])
        self.set_now("2027-01-12T10:00:05+09:00")
        entry = journal.acknowledge(entry)
        self.set_now("2027-01-12T10:00:20+09:00")
        line = journal.end(entry, lane="direct", work_type="direct", model="claude-sonnet-4-5")
        self.assertEqual(store.read_all("journal"), [line])
        self.assertEqual(line["received_at"], "2027-01-12T10:00:00+09:00")
        self.assertEqual(line["acknowledged_at"], "2027-01-12T10:00:05+09:00")
        self.assertEqual(line["returned_at"], "2027-01-12T10:00:20+09:00")

    def test_loop_entry_must_name_its_loop(self):
        with self.assertRaises(ValueError):
            journal.begin("loop")
        self.assertEqual(journal.begin("loop", loop="L1")["loop"], "L1")

    def test_unknown_lane_is_not_written(self):
        entry = journal.begin("user")
        with self.assertRaises(contracts.SchemaError):
            journal.end(entry, lane="medium")
        self.assertEqual(store.read_all("journal"), [])

    def test_long_subject_is_cut_to_120(self):
        entry = journal.begin("user", subject="あ" * 300)
        self.assertEqual(len(journal.end(entry, lane="light")["subject"]), 120)

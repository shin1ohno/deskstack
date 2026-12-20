"""GT23: an L1 brief has at most three linked reads, a basis for every point and a complete `seen`."""

import copy
import unittest

from deskstack.loops import l1

AT = "2027-01-12T17:00:00+09:00"


def valid_doc():
    return {
        "v": 1, "run_at": AT, "for_date": "2027-01-13", "trigger": "evening_batch",
        "triage": [
            {"event_id": "calendar:launch", "title": "ローンチ判断", "start": "2027-01-13T10:00:00+09:00",
             "class": "prepare", "why": "new"},
            {"event_id": "calendar:one-on-one", "title": "1on1", "start": "2027-01-13T11:00:00+09:00",
             "class": "no_brief", "why": "unchanged_recurring"},
        ],
        "briefs": [{
            "event_id": "calendar:launch", "title": "ローンチ判断", "start": "2027-01-13T10:00:00+09:00",
            "decisions": [{"point": "ローンチ日を 2/1 にするか", "basis": "fact", "sources": ["mail:m-1"]},
                          {"point": "価格を据え置くか", "basis": "estimate"}],
            "decider": "p-aoki", "missing_numbers": ["1 月の解約率"], "reversibility": "costly",
            "reads": [{"title": "ローンチ計画", "url": "https://docs.sample.example/launch-plan"}],
            "my_commitments": [], "structuring_needed": False,
        }],
        "seen": [{"store": s, "read_at": AT} for s in ("calendar", "mail", "docs")],
    }


class ValidateBriefTest(unittest.TestCase):
    def errors_after(self, change, used=None):
        doc = valid_doc()
        change(doc)
        return l1.validate_brief(doc, used)

    def test_valid_brief_passes(self):
        self.assertEqual(l1.validate_brief(valid_doc(), ["calendar", "docs"]), [])

    def test_four_reads_are_refused(self):
        def four(doc):
            doc["briefs"][0]["reads"] = [{"title": f"資料{i}", "url": f"https://docs.sample.example/{i}"}
                                         for i in range(4)]
        self.assertTrue(self.errors_after(four))

    def test_read_without_a_link_is_refused(self):
        def unlinked(doc):
            doc["briefs"][0]["reads"][0]["url"] = "ローンチ計画（共有フォルダ）"
        self.assertEqual(self.errors_after(unlinked), ["calendar:launch: read 'ローンチ計画' has no link"])

    def test_fact_without_a_source_is_refused(self):
        def bare(doc):
            del doc["briefs"][0]["decisions"][0]["sources"]
        self.assertEqual(len(self.errors_after(bare)), 1)

    def test_seen_must_name_every_store_used(self):
        def drop_mail(doc):
            doc["seen"] = [s for s in doc["seen"] if s["store"] != "mail"]
        self.assertEqual(self.errors_after(drop_mail), ["seen lacks mail"])
        self.assertEqual(l1.validate_brief(valid_doc(), ["calendar", "linear"]), ["seen lacks linear"])

    def test_structuring_needed_must_match_the_number_of_points(self):
        def three(doc):
            doc["briefs"][0]["decisions"].append({"point": "告知の時期", "basis": "estimate"})
        self.assertEqual(self.errors_after(three), ["calendar:launch: structuring_needed must be True"])

        def flagged(doc):
            doc["briefs"][0]["structuring_needed"] = True
        self.assertEqual(self.errors_after(flagged), ["calendar:launch: structuring_needed must be False"])

    def test_no_brief_for_a_meeting_not_triaged_prepare(self):
        def thin(doc):
            extra = copy.deepcopy(doc["briefs"][0])
            extra["event_id"] = "calendar:one-on-one"
            doc["briefs"].append(extra)
        self.assertEqual(self.errors_after(thin),
                         ["calendar:one-on-one: brief for a meeting triaged 'no_brief'"])

    def test_schema_errors_are_reported(self):
        def broken(doc):
            del doc["briefs"][0]["decider"]
        self.assertTrue(self.errors_after(broken))


if __name__ == "__main__":
    unittest.main()

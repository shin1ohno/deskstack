"""Worker brief: rules first, decisions with their sources, the Skills line of the index."""

from tests.a import HomeTestCase
from deskstack import decisions, skills_index, worker_brief

REQUEST = {
    "goal": "明日の Kite 定例の準備", "work_type": "expand", "tags": ["meeting_prep"],
    "success": ["決めることが出典つきで3つ以内に並ぶ"], "must_not_change": ["招待と予定"],
    "acceptance": ["読むものは3つまで", "出典のない推定には推定と書く"],
    "playbook": ["packet を読む", "決めることを書く"], "decisions": [0],
}


class WorkerBriefTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        decisions.record("修正は方針 B", "影響が小さい", "p-self",
                         {"kind": "cos_ledger", "ref": "kite-date-fix@2027-01-11T15:00:00+09:00"})

    def test_first_line_points_at_the_worker_rules(self):
        text = worker_brief.build(REQUEST)
        self.assertEqual(text.splitlines()[0], worker_brief.FIRST_LINE)
        self.assertIn("worker-rules.md", text.splitlines()[0])

    def test_decision_is_copied_with_its_logged_source(self):
        text = worker_brief.build(REQUEST)
        self.assertIn("修正は方針 B（決定者 p-self、出典 cos_ledger: "
                      "kite-date-fix@2027-01-11T15:00:00+09:00）", text)

    def test_skills_line_matches_the_index_selection(self):
        line = next(l for l in worker_brief.build(REQUEST).splitlines() if l.startswith("Skills:"))
        self.assertEqual(line, "Skills: " + ", ".join(skills_index.select("expand", ("meeting_prep",))))

    def test_playbook_steps_and_acceptance_are_copied(self):
        text = worker_brief.build(REQUEST)
        self.assertIn("1. packet を読む", text)
        self.assertIn("- [ ] 読むものは3つまで", text)

    def test_unknown_decision_line_is_refused(self):
        with self.assertRaises(worker_brief.BriefError):
            worker_brief.build({**REQUEST, "decisions": [5]})

    def test_brief_without_acceptance_is_refused(self):
        with self.assertRaises(worker_brief.BriefError):
            worker_brief.build({**REQUEST, "acceptance": []})

"""`deskstack l1` and `deskstack digest` end to end over a test connector (step B2)."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.b.data import AOKI, MORI, OGAWA, ReadOnlyConnector, StateDir, event
from deskstack import connectors, decisions, ledger, notices, store
from deskstack.commands import digest as digest_cmd
from deskstack.commands import l1 as l1_cmd

DAY = "2027-01-13"
RECORDS: dict[str, list[dict]] = {}


class MemoryConnector(ReadOnlyConnector):
    """Registered as "fake" for these tests; serves RECORDS[store]."""

    def __init__(self, store_name, config):
        self.store = store_name

    def list(self, query):
        rows = RECORDS.get(self.store, [])
        if query.until is not None:
            from deskstack import clock
            rows = [r for r in rows if clock.parse(r["at"]) < query.until]
        return sorted(rows, key=lambda r: (r["at"], r["id"]))

    def get(self, record_id):
        return next((r for r in RECORDS.get(self.store, []) if r["id"] == record_id), None)


def calendar():
    return [
        event("one-on-one-0106", "2027-01-06T11:00:00+09:00", "2027-01-06T11:30:00+09:00", "1on1",
              series="s-mori-1on1"),
        event("launch", f"{DAY}T10:00:00+09:00", f"{DAY}T11:00:00+09:00", "ローンチ判断",
              people=(OGAWA, AOKI), organizer=AOKI, attachments=("launch-plan",)),
        event("one-on-one-0113", f"{DAY}T11:00:00+09:00", f"{DAY}T11:30:00+09:00", "1on1",
              series="s-mori-1on1"),
        event("vendor", f"{DAY}T14:00:00+09:00", f"{DAY}T15:00:00+09:00", "ベンダー説明会",
              people=(OGAWA,), organizer=OGAWA),
        event("focus", f"{DAY}T16:00:00+09:00", f"{DAY}T17:00:00+09:00", "作業", self_only=True),
    ]


def run(module, *argv):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
        code = module.main(list(argv))
    return code, json.loads(buffer.getvalue()) if buffer.getvalue().strip() else None


class CliTest(unittest.TestCase):
    def setUp(self):
        self.state = StateDir("2027-01-12T17:00:00+09:00")
        self.home = self.state.__enter__()
        self.eval_run = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_EVAL_RUN": self.eval_run.name})
        self.env.start()
        self.registry = mock.patch.dict(connectors.REGISTRY, {"fake": f"{__name__}:MemoryConnector"})
        self.registry.start()
        RECORDS.clear()
        RECORDS["calendar"] = calendar()

    def tearDown(self):
        self.registry.stop()
        self.env.stop()
        self.eval_run.cleanup()
        self.state.__exit__(None, None, None)

    def test_tick_triages_asks_once_and_writes_packets(self):
        code, out = run(l1_cmd, "tick")
        self.assertEqual(code, 0)
        self.assertEqual({r["event_id"]: r["class"] for r in out["triage"]}, {
            "calendar:launch": "prepare", "calendar:one-on-one-0113": "no_brief",
            "calendar:vendor": "read_only", "calendar:focus": "no_brief"})
        self.assertEqual([p["event_id"] for p in out["prepare"]], ["calendar:launch"])
        self.assertTrue(Path(self.home, out["prepare"][0]["packet"]).exists())
        self.assertEqual([n["channel"] for n in out["planned_notices"]], ["evening", "evening"])
        run(l1_cmd, "tick")
        questions = ledger.list_items(kind="decision_pending")
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["item_id"], out["question"]["item_id"])

    def test_second_tick_and_notify_tell_nothing(self):
        run(l1_cmd, "tick")
        code, first = run(l1_cmd, "notify")
        self.assertEqual((code, len(first["notices"])), (0, 2))
        self.assertEqual(first["notices"][0]["brief"]["event_id"], "calendar:launch")
        run(l1_cmd, "tick")
        _, second = run(l1_cmd, "notify")
        self.assertEqual(second["notices"], [])
        self.assertEqual(len(store.read_all("notices")), 2)

    def test_answer_skip_writes_drafts_only(self):
        _, out = run(l1_cmd, "tick")
        code, answered = run(l1_cmd, "answer", out["question"]["item_id"], "B")
        self.assertEqual(code, 0)
        self.assertEqual(len(answered["drafts"]), 1)
        draft = json.loads(Path(self.home, "drafts", answered["drafts"][0] + ".json").read_text())
        self.assertEqual((draft["action"], draft["status"], draft["target"]["record_id"]),
                         ("calendar_respond", "draft", "calendar:vendor"))
        self.assertEqual([d["source"]["kind"] for d in decisions.entries()], ["conversation"])
        self.assertTrue(ledger.fold()[out["question"]["item_id"]]["closed"])
        self.assertFalse(Path(self.eval_run.name, "fake-calls.jsonl").exists())
        _, again = run(l1_cmd, "tick")
        self.assertEqual({r["event_id"]: (r["class"], r["why"]) for r in again["triage"]}["calendar:vendor"],
                         ("skip", "user_choice"))
        self.assertIsNone(again["question"])

    def test_answer_refuses_unknown_and_repeated(self):
        _, out = run(l1_cmd, "tick")
        self.assertEqual(run(l1_cmd, "answer", "it-20270112-ffff", "A")[0], 2)
        self.assertEqual(run(l1_cmd, "answer", out["question"]["item_id"], "A")[0], 0)
        self.assertEqual(run(l1_cmd, "answer", out["question"]["item_id"], "A")[0], 1)

    def test_closed_session_queues_and_digest_shows_it_once(self):
        _, out = run(l1_cmd, "tick", "--closed")
        self.assertEqual(out["queued"], 2)
        self.assertEqual(store.read_all("notices"), [])
        self.state.at("2027-01-13T08:00:00+09:00")
        RECORDS["calendar"] = [e for e in calendar() if e["id"] != "calendar:vendor"]
        code, flushed = run(digest_cmd, "flush")
        self.assertEqual(code, 0)
        self.assertEqual(flushed["shown"], ["l1:calendar:launch"])
        self.assertEqual(flushed["dropped"], [{"subject_key": "l1:calendar:vendor", "reason": "resolved"}])
        self.assertEqual(run(digest_cmd, "flush")[1]["lines"], [])

    def test_no_calendar_means_no_l1(self):
        with mock.patch.dict(os.environ, {"DESKSTACK_SOURCES": "mail,linear"}):
            code, out = run(l1_cmd, "tick")
        self.assertEqual(code, 1)
        self.assertEqual(out["missing_sources"], ["calendar"])

    def test_filled_brief_is_validated_and_kept_across_ticks(self):
        run(l1_cmd, "tick")
        packet = json.loads(Path(self.home, "briefs", DAY, "packets", "launch.json").read_text())
        self.assertEqual(packet["description"]["role"], "data")
        brief = {"event_id": "calendar:launch", "title": "ローンチ判断", "start": f"{DAY}T10:00:00+09:00",
                 "decisions": [{"point": "ローンチ日を決める", "basis": "estimate"}], "decider": "p-aoki",
                 "missing_numbers": [], "reversibility": "costly",
                 "reads": [{"title": "launch-plan", "url": "https://docs.sample.example/launch-plan"}],
                 "my_commitments": [], "structuring_needed": False}
        bad = dict(brief, reads=[{"title": "資料", "url": "共有フォルダ"}])
        path = Path(self.home, "brief.json")
        path.write_text(json.dumps(bad, ensure_ascii=False))
        code, out = run(l1_cmd, "brief", DAY, str(path))
        self.assertEqual(code, 1)
        path.write_text(json.dumps(dict(brief, event_id="calendar:../../escape"), ensure_ascii=False))
        self.assertEqual(run(l1_cmd, "brief", DAY, str(path)),
                         (1, {"error": "brief rejected", "errors": ["event_id is not a meeting of this run"]}))
        path.write_text(json.dumps(brief, ensure_ascii=False))
        self.assertEqual(run(l1_cmd, "brief", DAY, str(path))[0], 0)
        run(l1_cmd, "tick")
        _, shown = run(l1_cmd, "show", "--date", DAY)
        self.assertEqual(shown["briefs"][0]["decisions"], brief["decisions"])
        self.assertEqual(run(l1_cmd, "validate-brief", str(Path(self.home, "briefs", DAY, "run.json")))[0], 0)

    def test_new_meeting_at_13_is_told_immediately(self):
        self.state.at("2027-01-12T13:00:00+09:00")
        RECORDS["calendar"] = [event("late", "2027-01-12T15:00:00+09:00", "2027-01-12T16:00:00+09:00",
                                     "B 社との打ち合わせ", people=(OGAWA, MORI), attachments=("quote",),
                                     updated_at="2027-01-12T13:00:00+09:00")]
        _, out = run(l1_cmd, "tick")
        self.assertEqual(out["for_date"], "2027-01-12")
        _, told = run(l1_cmd, "notify")
        self.assertEqual([n["channel"] for n in told["notices"]], ["immediate"])
        self.assertEqual(notices.pending(), [])

    def test_a_date_that_is_not_a_calendar_day_writes_nothing(self):
        with tempfile.TemporaryDirectory() as outer:
            home = Path(outer, "home")
            with mock.patch.dict(os.environ, {"DESKSTACK_HOME": str(home)}):
                brief = Path(outer, "brief.json")
                brief.write_text("{}", encoding="utf-8")
                for argv in (("brief", "../../outside", str(brief)), ("show", "--date", "../../outside"),
                             ("notify", "--date", "2027/01/13")):
                    code, _ = run(l1_cmd, *argv)
                    self.assertEqual(code, 2, argv)
            self.assertFalse(Path(outer, "outside").exists())
            self.assertFalse(Path(home, "briefs").exists())


if __name__ == "__main__":
    unittest.main()

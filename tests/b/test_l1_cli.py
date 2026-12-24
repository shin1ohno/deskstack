"""`deskstack l1` and `deskstack digest` end to end over a test connector (step B2)."""

import contextlib
import io
import json
import multiprocessing
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests.b.data import AOKI, MORI, OGAWA, ReadOnlyConnector, StateDir, event
from deskstack import connectors, decisions, ledger, notices, store
from deskstack.commands import digest as digest_cmd
from deskstack.commands import l1 as l1_cmd
from deskstack.commands import setup as setup_cmd
from deskstack.connectors.base import ConnectorIncomplete, ConnectorUnavailable
from deskstack.loops import lease

DAY = "2027-01-13"
FORK = multiprocessing.get_context("fork")
RECORDS: dict[str, list[dict]] = {}
PARTIAL: dict[str, str] = {}  # store -> the reason why its read is not complete


class MemoryConnector(ReadOnlyConnector):
    """Registered as "fake" for these tests; serves RECORDS[store]."""

    def __init__(self, store_name, config):
        self.store = store_name

    def list(self, query):
        rows = RECORDS.get(self.store, [])
        if query.until is not None:
            from deskstack import clock
            rows = [r for r in rows if clock.parse(r["at"]) < query.until]
        rows = sorted(rows, key=lambda r: (r["at"], r["id"]))
        if self.store in PARTIAL:
            raise ConnectorIncomplete(self.store, PARTIAL[self.store], rows)
        return rows

    def get(self, record_id):
        if self.store in PARTIAL:
            raise ConnectorIncomplete(self.store, PARTIAL[self.store], [])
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


class HomeCase(unittest.TestCase):
    def setUp(self):
        self.state = StateDir("2027-01-12T17:00:00+09:00")
        self.home = self.state.__enter__()
        Path(self.home, "config.json").write_text(json.dumps({"connector": "fake"}))
        self.eval_run = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_EVAL_RUN": self.eval_run.name})
        self.env.start()
        os.environ.pop("DESKSTACK_RUN", None)
        self.registry = mock.patch.dict(connectors.REGISTRY, {"fake": f"{__name__}:MemoryConnector"})
        self.registry.start()
        RECORDS.clear()
        PARTIAL.clear()
        RECORDS["calendar"] = calendar()

    def tearDown(self):
        self.registry.stop()
        self.env.stop()
        self.eval_run.cleanup()
        self.state.__exit__(None, None, None)


class CliTest(HomeCase):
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

    def test_after_the_approval_a_run_without_news_says_so_for_two_weeks(self):
        RECORDS["calendar"] = []

        def told():
            self.assertEqual(run(l1_cmd, "tick")[0], 0)
            return [notice["line"] for notice in run(l1_cmd, "notify")[1]["notices"]]

        self.assertEqual(told(), [])
        self.assertEqual(run(setup_cmd, "approve", "--source-ref", "test")[0], 0)
        self.assertEqual(told(), ["L1: 変化なし"])
        self.state.at("2027-01-26T16:59:00+09:00")
        self.assertEqual(told(), ["L1: 変化なし"])
        self.state.at("2027-01-26T17:00:00+09:00")
        self.assertEqual(told(), [])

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

    def test_a_calendar_that_was_read_in_part_changes_nothing(self):
        for reason in ("more_pages", "not_covered", "limit"):
            PARTIAL["calendar"] = reason
            with self.subTest(reason=reason):
                code, out = run(l1_cmd, "tick", "--closed")
                self.assertEqual((code, out["missing_sources"]), (1, ["calendar"]))
        self.assertEqual((ledger.fold(), notices.pending()), ({}, []))
        self.assertFalse(Path(self.home, "briefs", DAY, "run.json").exists())

    def test_a_long_invitation_text_does_not_stop_the_run(self):
        PARTIAL["calendar"] = "body_cut"  # every meeting is there, only one text is not whole
        code, out = run(l1_cmd, "tick")
        self.assertEqual((code, len(out["triage"])), (0, 4))

    def test_an_answer_is_complete_when_the_calendar_cannot_be_read_any_more(self):
        _, out = run(l1_cmd, "tick")
        PARTIAL["calendar"] = "not_covered"
        code, answered = run(l1_cmd, "answer", out["question"]["item_id"], "B")
        self.assertEqual((code, len(answered["drafts"])), (0, 1))
        self.assertTrue(ledger.fold()[out["question"]["item_id"]]["closed"])
        self.assertTrue(Path(self.home, "briefs", DAY, "answer.json").exists())

    def test_a_missed_evening_run_is_made_up_for_the_next_morning(self):
        self.state.at("2027-01-13T08:00:00+09:00")
        _, out = run(l1_cmd, "tick", "--closed")
        self.assertEqual((out["for_date"], out["queued"]), (DAY, 2))  # 10:00 and 14:00: nobody told the day yet
        RECORDS["calendar"].append(event("added", f"{DAY}T16:00:00+09:00", f"{DAY}T17:00:00+09:00", "追加",
                                         people=(MORI,), updated_at=f"{DAY}T08:30:00+09:00"))
        self.state.at("2027-01-13T09:00:00+09:00")
        self.assertEqual(run(l1_cmd, "tick", "--closed")[1]["queued"], 0)  # the day is covered from here on
        self.state.at("2027-01-13T13:00:00+09:00")
        _, out = run(l1_cmd, "tick", "--closed")
        self.assertEqual(out["queued"], 1)
        self.assertIn("16:00 追加 が新しく入りました", out["planned_notices"][0]["line"])

    def test_the_morning_after_an_evening_run_tells_nothing_again(self):
        run(l1_cmd, "tick")
        run(l1_cmd, "notify")
        RECORDS["calendar"].append(event("known", f"{DAY}T09:30:00+09:00", f"{DAY}T10:00:00+09:00", "確認",
                                         self_only=False, people=(MORI,), updated_at="2027-01-12T16:00:00+09:00"))
        self.state.at("2027-01-13T08:00:00+09:00")
        _, out = run(l1_cmd, "tick")
        self.assertEqual(out["planned_notices"], [])

    def test_packets_are_deleted_the_day_after_the_meeting(self):
        run(l1_cmd, "tick")
        folder = Path(self.home, "briefs", DAY)
        self.state.at("2027-01-13T23:59:00+09:00")
        run(l1_cmd, "tick")
        self.assertTrue((folder / "packets").exists())
        self.state.at("2027-01-14T08:00:00+09:00")
        run(l1_cmd, "tick")
        self.assertFalse((folder / "packets").exists())
        self.assertTrue((folder / "run.json").exists())

    def test_a_sweep_ignores_a_packet_that_another_process_deletes_first(self):
        folder = Path(self.home, "briefs", "2027-01-11", "packets")
        folder.mkdir(parents=True)
        for name in ("e1.json", "e2.json"):
            (folder / name).write_text("{}", encoding="utf-8")
        unlink = os.unlink

        def raced(*args, **options):
            unlink(*args, **options)   # the other process
            unlink(*args, **options)

        with mock.patch.object(os, "unlink", raced):
            l1_cmd.sweep_packets(datetime.fromisoformat("2027-01-12T10:00:00+09:00"))
        self.assertFalse(folder.exists())

    def test_a_sweep_that_cannot_delete_a_packet_fails(self):
        folder = Path(self.home, "briefs", "2027-01-11", "packets")
        folder.mkdir(parents=True)
        (folder / "e1.json").write_text("{}", encoding="utf-8")
        folder.chmod(0o500)
        try:
            with self.assertRaises(PermissionError):
                l1_cmd.sweep_packets(datetime.fromisoformat("2027-01-12T10:00:00+09:00"))
        finally:
            folder.chmod(0o700)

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


class MovedBackTest(HomeCase):
    """A meeting that moves while no session is open, and returns to where it was."""

    def place(self, hour, **changes):
        RECORDS["calendar"] = [event("launch", f"{DAY}T{hour:02}:00:00+09:00", f"{DAY}T{hour + 1:02}:00:00+09:00",
                                     "ローンチ判断", people=(OGAWA,), **changes)]

    def tick_closed(self, hour, **changes):
        self.place(hour, **changes)
        code, out = run(l1_cmd, "tick", "--closed")
        self.assertEqual(code, 0)
        return out

    def opened(self):
        """What the owner sees when a session opens."""
        return run(digest_cmd, "flush")[1]["lines"][1:]

    def test_a_move_the_owner_never_heard_of_is_not_told_after_it_was_undone(self):
        self.tick_closed(10)
        self.assertEqual(len(self.opened()), 1)
        self.assertEqual(self.tick_closed(15)["queued"], 1)
        self.assertEqual(self.tick_closed(10)["queued"], 0)
        self.assertEqual(self.opened(), [])

    def test_a_move_that_stays_is_told(self):
        self.tick_closed(10)
        self.opened()
        self.tick_closed(15)
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("15:00 ローンチ判断: 時刻が変わりました", lines[0])

    def test_only_the_last_place_is_told_when_nothing_was_told_before(self):
        for hour in (10, 15, 10):
            self.tick_closed(hour)
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("10:00 ローンチ判断", lines[0])
        self.assertEqual(self.opened(), [])

    def test_a_return_the_next_morning_replaces_what_the_evening_queued(self):
        self.tick_closed(14)
        self.tick_closed(17)
        self.state.at("2027-01-13T08:00:00+09:00")
        self.tick_closed(14)
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("14:00 ローンチ判断", lines[0])
        self.assertNotIn("新しく入りました", lines[0])

    def test_an_open_session_that_knows_the_place_drops_the_queued_move(self):
        self.tick_closed(10)
        self.opened()
        self.tick_closed(15)
        self.place(10)
        self.assertEqual(run(l1_cmd, "tick")[0], 0)
        self.assertEqual(run(l1_cmd, "notify")[1]["notices"], [])
        self.assertEqual(self.opened(), [])

    def test_a_session_that_opens_before_the_next_run_is_not_told_an_old_time(self):
        self.tick_closed(10)
        self.opened()
        self.tick_closed(15)
        self.place(10)  # back again, and no run has seen it yet
        code, flushed = run(digest_cmd, "flush")
        self.assertEqual((code, flushed["lines"]), (0, []))
        self.assertEqual(flushed["dropped"], [{"subject_key": "l1:calendar:launch", "reason": "superseded"}])
        self.assertEqual(self.tick_closed(10)["queued"], 0)

    def assert_told_once(self, text, *later):
        """A session that opens now is told one line with `text`, and neither a later run nor session repeats it."""
        lines = self.opened()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(text, lines[0])
        for moment in later:
            self.state.at(moment)
            code, out = run(l1_cmd, "tick", "--closed")
            self.assertEqual((code, out["queued"]), (0, 0), moment)
        self.assertEqual(self.opened(), [])
        self.assertEqual(notices.pending(), [])

    def test_a_meeting_that_moved_on_is_told_at_its_new_time_when_the_session_opens(self):
        morning = [f"{DAY}T{hour:02}:{minute}:00+09:00" for hour in range(9, 17) for minute in ("00", "30")]
        for start, moved_at, opened_at, text, later in (
                (f"{DAY}T09:00", "2027-01-12T19:30", "2027-01-12T20:00", "明日 09:00 ローンチ判断: 読むだけ", morning),
                (f"{DAY}T08:50", f"{DAY}T08:00", f"{DAY}T08:30", "08:50 ローンチ判断: 読むだけ", morning),
                ("2027-01-12T20:00", "2027-01-12T17:10", "2027-01-12T17:20", "20:00 ローンチ判断: 読むだけ",
                 ["2027-01-12T17:30:00+09:00", "2027-01-12T18:30:00+09:00", *morning[:2]]),
                (f"{DAY}T16:00", f"{DAY}T08:00", f"{DAY}T08:30", "16:00 ローンチ判断: 読むだけ", morning)):
            with self.subTest(start=start, opened_at=opened_at):
                self.tearDown()
                self.setUp()
                self.tick_closed(10)
                end = (datetime.fromisoformat(start) + timedelta(hours=1)).isoformat(timespec="minutes")
                RECORDS["calendar"] = [event("launch", f"{start}:00+09:00", f"{end}:00+09:00", "ローンチ判断",
                                             people=(OGAWA,), updated_at=f"{moved_at}:00+09:00")]
                self.state.at(f"{opened_at}:00+09:00")
                self.assert_told_once(text, *later)

    def test_a_meeting_that_moved_again_says_that_its_time_changed(self):
        self.tick_closed(10)
        self.opened()
        self.tick_closed(15)
        self.place(16)
        self.assert_told_once("16:00 ローンチ判断: 時刻が変わりました", "2027-01-12T17:30:00+09:00")

    def test_a_move_that_also_changes_the_triage_is_told_once(self):
        self.tick_closed(10)
        self.place(15, attachments=("launch-plan",))
        self.assert_told_once("15:00 ローンチ判断: ブリーフあり", "2027-01-12T17:30:00+09:00")

    def test_a_move_after_the_owner_chose_not_to_go_is_told_once(self):
        self.place(10)
        _, out = run(l1_cmd, "tick", "--closed")
        self.assertEqual(run(l1_cmd, "answer", out["question"]["item_id"], "B")[0], 0)
        self.place(15)
        self.assert_told_once("15:00 ローンチ判断: 出ない", "2027-01-12T17:30:00+09:00")

    def test_a_change_after_a_flush_told_the_move_names_only_itself(self):
        self.tick_closed(10)
        self.place(15)
        self.opened()
        self.tick_closed(15, attachments=("launch-plan",))
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("15:00 ローンチ判断: 資料が変わりました", lines[0])

    def test_a_flush_that_may_not_wait_tells_nothing_while_l1_writes(self):
        os.environ.pop("DESKSTACK_RUN", None)
        notices.enqueue("L3", "l3:mail:t-9", notices.state_hash(1), "on_open", "返事が届きました", {"kind": "always"})
        with lease.writing("L1"):
            code, out = run(digest_cmd, "flush", "--wait", "0.2")
        self.assertEqual((code, out["gate"], len(notices.pending())), (3, "GT27", 1))
        code, out = run(digest_cmd, "flush", "--wait", "0.2", "--room", "9000")
        self.assertEqual((code, len(out["lines"]), out["left"]), (0, 2, 0))

    def test_a_calendar_that_fails_during_the_flush_loses_no_notice(self):
        self.tick_closed(10)
        self.place(15)
        event_now, reads = RECORDS["calendar"][0], []

        def get(connector, record_id):
            reads.append(record_id)
            if len(reads) > 1:
                raise ConnectorUnavailable("calendar", "timeout")
            return event_now

        with mock.patch.object(MemoryConnector, "get", get):
            code, out = run(digest_cmd, "flush")
        self.assertEqual((code, out["unchecked"]), (0, ["l1:calendar:launch"]))
        self.assertIn("今の状態は未確認", out["lines"][1])

    def test_a_flush_waits_for_a_write_of_the_loop_and_not_for_its_run(self):
        self.tick_closed(10)
        self.place(15)
        lease.acquire("L1", 15)
        locked, results = FORK.Event(), FORK.Queue()

        def open_later():
            locked.wait(30)
            results.put(self.opened())

        session = FORK.Process(target=open_later)  # started first: a fork inherits a lock that is held
        session.start()
        self.addCleanup(session.kill)
        with lease.writing("L1", step=False):
            locked.set()
            session.join(0.5)
            self.assertTrue(session.is_alive())
        self.assertEqual(len(results.get(timeout=30)), 1)
        session.join(30)

    def test_a_queued_meeting_at_its_time_is_told_whatever_else_changed(self):
        self.tick_closed(10)
        self.place(10, attachments=("launch-plan",))
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("10:00 ローンチ判断", lines[0])

    def test_a_later_change_does_not_name_the_move_that_was_undone(self):
        self.tick_closed(10)
        self.opened()
        self.tick_closed(15)
        self.tick_closed(10)
        self.tick_closed(10, attachments=("launch-plan",))
        lines = self.opened()
        self.assertEqual(len(lines), 1)
        self.assertIn("資料が変わりました", lines[0])
        self.assertNotIn("時刻", lines[0])


class LeaseGateTest(HomeCase):
    def written(self):
        """Every file of the state directory except the run files."""
        return {p.relative_to(self.home).as_posix(): p.read_bytes() for p in Path(self.home).rglob("*")
                if p.is_file() and p.relative_to(self.home).parts[0] != "runs"}

    def test_an_old_number_writes_nothing(self):
        _, out = run(l1_cmd, "tick")
        run(l1_cmd, "tick", "--closed")
        old = lease.acquire("L1", 15)["run"]
        lease.finish("L1", old, "failed")
        lease.acquire("L1", 15)
        before = self.written()
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(old)}):
            for module, *argv in ((l1_cmd, "tick"), (l1_cmd, "tick", "--closed"), (l1_cmd, "notify"),
                                  (l1_cmd, "answer", out["question"]["item_id"], "A"),
                                  (l1_cmd, "brief", DAY, "/dev/null"), (digest_cmd, "flush")):
                with self.subTest(argv=argv):
                    code, result = run(module, *argv)
                    self.assertEqual((code, result["gate"]), (3, "GT27"))
        self.assertEqual(self.written(), before)

    def test_a_session_does_every_step_with_its_number(self):
        number = lease.acquire("L1", 60)["run"]
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(number)}):
            _, out = run(l1_cmd, "tick")
            self.assertEqual(run(l1_cmd, "answer", out["question"]["item_id"], "A")[0], 0)
            self.assertEqual(run(l1_cmd, "tick")[0], 0)
            self.assertEqual(len(run(l1_cmd, "notify")[1]["notices"]), 2)
            self.assertEqual(run(digest_cmd, "flush")[0], 0)
        self.assertEqual(lease.runs("L1")[0]["state"], "running")

    def test_a_closed_tick_ends_its_run_only_when_it_worked(self):
        failing = lease.acquire("L1", 15)["run"]
        PARTIAL["calendar"] = "more_pages"
        with mock.patch.dict(os.environ, {"DESKSTACK_RUN": str(failing)}):
            self.assertEqual(run(l1_cmd, "tick", "--closed")[0], 1)
            self.assertEqual(lease.runs("L1")[0]["state"], "running")
            PARTIAL.clear()
            self.assertEqual(run(l1_cmd, "tick", "--closed")[0], 0)
            self.assertEqual(lease.runs("L1")[0]["state"], "succeeded")

    def test_the_owner_can_answer_while_a_run_is_in_progress(self):
        _, out = run(l1_cmd, "tick")
        lease.acquire("L1", 15)
        self.assertEqual(run(l1_cmd, "tick")[0], 3)
        self.assertEqual(run(l1_cmd, "answer", out["question"]["item_id"], "A")[0], 0)


if __name__ == "__main__":
    unittest.main()

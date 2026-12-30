"""GT03: the same notice is delivered once."""

import contextlib
import io
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT, load_script, run_hook
from tests.a import fake_os
from deskstack import ledger, notices, scheduler, store
from deskstack.loops import lease

FORK = multiprocessing.get_context("fork")
WAIT = 30  # seconds before a stuck process fails the test


def claim_together(barrier, results, key, digest):
    """Child process: claim the notice at the same moment as the others."""
    barrier.wait(timeout=WAIT)
    results.put(notices.claim("L1", key, digest, "on_open", "明日の会議 2 件") is not None)


def hold_lock(ready):
    """Child process: take the notices lock and keep it until killed."""
    with store.lock("notices"):
        ready.set()
        signal.pause()


class NoticesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": self.tmp.name,
                                                "DESKSTACK_NOW": "2027-01-12T10:00:00+09:00"})
        self.env.start()
        self.key = "l1:calendar:ev-0113-launch"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_same_key_and_hash_is_not_notified_twice(self):
        digest = notices.state_hash({"title": "ローンチ判断", "start": "15:00"})
        self.assertTrue(notices.should_notify(self.key, digest))
        notices.record("L1", self.key, digest, "immediate", "15:00 の会議が増えました")
        self.assertFalse(notices.should_notify(self.key, digest))

    def test_changed_state_is_notified_again(self):
        first = notices.state_hash({"start": "15:00"})
        notices.record("L1", self.key, first, "immediate", "15:00 の会議が増えました")
        self.assertTrue(notices.should_notify(self.key, notices.state_hash({"start": "16:00"})))

    def test_hash_is_independent_of_key_order(self):
        self.assertEqual(notices.state_hash({"a": 1, "b": 2}), notices.state_hash({"b": 2, "a": 1}))

    def test_flushed_queue_entries_leave_pending(self):
        digest = notices.state_hash({"n": 1})
        entry = notices.enqueue("L1", self.key, digest, "on_open", "明日の会議 2 件",
                                {"kind": "event_upcoming", "ref": "calendar:ev-1"})
        other = notices.enqueue("L3", "l3:mail:t-9", notices.state_hash({"n": 2}), "on_open",
                                "返事待ち 1 件", {"kind": "always"})
        self.assertEqual(len(notices.pending()), 2)
        notices.mark_flushed(entry, dropped_reason="resolved")
        self.assertEqual(notices.pending(), [other])

    def test_a_state_that_is_queued_again_after_its_flush_is_pending(self):
        def queue(start):
            return notices.enqueue("L1", self.key, notices.state_hash({"start": start}), "immediate",
                                   f"{start} に変わりました", {"kind": "event_upcoming", "ref": "calendar:ev-1"})

        notices.mark_flushed(queue("15:00"))
        notices.mark_flushed(queue("16:00"))
        back = queue("15:00")
        self.assertEqual(notices.pending(), [back])
        notices.mark_flushed(back)
        self.assertEqual(notices.pending(), [])

    def test_a_state_queued_twice_is_pending_once_at_its_last_place(self):
        recheck = {"kind": "always"}
        states = [notices.state_hash({"start": start}) for start in ("15:00", "16:00", "15:00")]
        for state in states:
            notices.enqueue("L1", self.key, state, "immediate", "時刻が変わりました", recheck)
        self.assertEqual([entry["state_hash"] for entry in notices.pending()], states[1:])

    def test_claim_returns_the_recorded_notice_once_per_state(self):
        first = notices.state_hash({"start": "15:00"})
        claimed = notices.claim("L1", self.key, first, "immediate", "15:00 の会議が増えました")
        self.assertEqual(claimed["line"], "15:00 の会議が増えました")
        self.assertEqual(store.read_all("notices"), [claimed])
        self.assertIsNone(notices.claim("L1", self.key, first, "immediate", "15:00 の会議が増えました"))
        moved = notices.state_hash({"start": "16:00"})
        self.assertIsNotNone(notices.claim("L1", self.key, moved, "immediate", "16:00 に変わりました"))
        self.assertEqual(len(store.read_all("notices")), 2)

    def test_ten_processes_claim_one_notice_and_one_gets_it(self):
        # A slow write keeps the gap between check and record open, so claims that do not
        # exclude each other all pass the check. The forked processes inherit the patch.
        append = store.append

        def slow_append(name, obj):
            time.sleep(0.3)
            return append(name, obj)

        slow = mock.patch.object(store, "append", slow_append)
        slow.start()
        self.addCleanup(slow.stop)
        digest = notices.state_hash({"n": 1})
        barrier, results = FORK.Barrier(10), FORK.Queue()
        workers = [FORK.Process(target=claim_together, args=(barrier, results, self.key, digest))
                   for _ in range(10)]
        for worker in workers:
            worker.start()
        got = [results.get(timeout=WAIT) for _ in workers]
        for worker in workers:
            worker.join(WAIT)
        self.assertEqual(sorted(got), [False] * 9 + [True])
        told = [n for n in store.read_all("notices") if n["subject_key"] == self.key]
        self.assertEqual(len(told), 1)

    def test_claim_waits_for_the_lock_and_gets_it_when_the_holder_is_killed(self):
        ready, barrier, results = FORK.Event(), FORK.Barrier(1), FORK.Queue()
        holder = FORK.Process(target=hold_lock, args=(ready,))
        holder.start()
        self.addCleanup(holder.kill)
        self.assertTrue(ready.wait(WAIT))
        claimer = FORK.Process(target=claim_together,
                               args=(barrier, results, self.key, notices.state_hash({"n": 1})))
        claimer.start()
        self.addCleanup(claimer.kill)
        claimer.join(0.5)
        self.assertTrue(claimer.is_alive())
        self.assertEqual(store.read_all("notices"), [])
        holder.kill()
        self.assertTrue(results.get(timeout=WAIT))
        claimer.join(WAIT)


class SessionCase(unittest.TestCase):
    NOW = "2027-01-12T10:00:00+09:00"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"DESKSTACK_HOME": tmp.name, "DESKSTACK_NOW": self.NOW,
                                           "CLAUDE_CODE_SESSION_ATTENDED": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DESKSTACK_RUN", None)


class SessionNoticeCase(SessionCase):
    LINE = "見積りの返事が届きました"

    def queue(self):
        notices.enqueue("L3", "l3:mail:t-9", notices.state_hash({"n": 1}), "on_open", self.LINE, {"kind": "always"})

    def shown(self, name="SessionStart", session="one", **env):
        codes, outputs, said = run_hook({"hook_event_name": name, "session_id": session}, **env)
        self.assertEqual((codes, said), ([0], ""))
        for out in outputs:
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], name)
            self.assertIn(out["systemMessage"], out["hookSpecificOutput"]["additionalContext"])
        return [out["systemMessage"] for out in outputs]


class SessionNoticeTest(SessionNoticeCase):
    """The SessionStart and UserPromptSubmit hooks show what was queued, once."""

    def test_a_queued_notice_is_shown_once_with_the_time_of_the_check(self):
        self.assertEqual(self.shown(), [])
        self.queue()
        [text] = self.shown("UserPromptSubmit")
        self.assertIn(self.LINE, text)
        self.assertIn(self.NOW, text)
        self.assertEqual(self.shown("UserPromptSubmit") + self.shown(session="two"), [])

    def test_two_sessions_that_open_together_show_it_once(self):
        self.queue()
        with ThreadPoolExecutor(6) as pool:
            texts = list(pool.map(lambda n: self.shown(session=str(n)), range(6)))
        self.assertEqual(sum(map(len, texts)), 1)

    def test_a_session_that_nobody_watches_leaves_the_notice(self):
        self.queue()
        for env in ({"CLAUDE_CODE_SESSION_ATTENDED": "0"}, {"DESKSTACK_RUN": "1"},
                    {"CLAUDE_CODE_SESSION_ATTENDED": None, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            with self.subTest(env=env):
                self.assertEqual(self.shown(**env), [])
        self.assertEqual(len(self.shown()), 1)

    def test_without_a_connector_the_notice_comes_unchecked_and_nothing_else_is_said(self):
        # The hook runs at every prompt. What to write in config.json is for whoever runs the commands.
        self.assertFalse((self.home / "config.json").exists())
        notices.enqueue("L1", "l1:calendar:ev-1", notices.state_hash({"n": 1}), "on_open", self.LINE,
                        {"kind": "event_upcoming", "ref": "calendar:ev-1"})
        [text] = self.shown()
        self.assertIn(f"{self.LINE}（今の状態は未確認）", text)
        self.assertNotIn("config.json", text)
        self.assertEqual(self.shown("UserPromptSubmit"), [])

    def test_a_flush_that_cannot_get_its_turn_gives_up_and_loses_nothing(self):
        self.queue()
        started = time.monotonic()
        with lease.writing("L1"):
            codes, outputs, said = run_hook({"hook_event_name": "SessionStart", "session_id": "one"})
        self.assertLess(time.monotonic() - started, WAIT)
        self.assertEqual((codes, outputs), ([1], []))
        self.assertIn("GT27", said)
        self.assertEqual(len(self.shown()), 1)

    def test_more_notices_than_claude_code_shows_at_once_come_in_parts(self):
        lines = [f"{n:02d} " + "\U0001f4c5" * 290 for n in range(40)]  # each sign counts twice in Claude Code
        for n, line in enumerate(lines):
            notices.enqueue("L3", f"l3:mail:t-{n}", notices.state_hash(n), "on_open", line, {"kind": "always"})
        seen = []
        while notices.pending():
            left = len(notices.pending())
            _, [out], _ = run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "one"})
            for text in (out["systemMessage"], out["hookSpecificOutput"]["additionalContext"]):
                self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 10_000)
            told = [line for line in lines if line in out["systemMessage"]]
            self.assertEqual(len(told), left - len(notices.pending()))
            if notices.pending():
                self.assertIn(f"ほか {len(notices.pending())} 件", out["systemMessage"])
            seen += told
        self.assertEqual(seen, lines)

    def test_a_host_without_deskstack_state_gets_none(self):
        missing = self.home / "none"
        self.assertEqual(self.shown(DESKSTACK_HOME=str(missing)), [])
        self.assertFalse(missing.exists())


class StoppedTimerTest(SessionNoticeCase):
    """A session that opens says once that the timer of the loops does not work."""

    def setUp(self):
        super().setUp()
        fake_os.replace_for(self)
        self.an_hour_ago("2027-01-12T09:00:00+09:00", scheduler.register)

    @staticmethod
    def an_hour_ago(moment, action):
        """Do something as if it happened an hour ago, for a hook that reads the real clock of this PC."""
        clock_gettime = time.clock_gettime
        with mock.patch.dict(os.environ, {"DESKSTACK_NOW": moment}), \
                mock.patch.object(time, "clock_gettime", lambda which: clock_gettime(which) - 3600):
            action()

    def test_the_first_session_says_it_once_and_a_prompt_does_not(self):
        self.assertEqual(self.shown("UserPromptSubmit"), [])
        [text] = self.shown()
        self.assertIn("定期実行", text)
        self.assertIn("deskstack setup register", text)
        self.assertEqual(self.shown(session="two"), [])

    def test_a_timer_that_works_is_not_mentioned_and_one_that_stops_again_is(self):
        self.assertEqual(len(self.shown()), 1)
        scheduler.beat()
        self.assertEqual(self.shown(), [])
        self.an_hour_ago("2027-01-12T10:30:00+09:00", scheduler.beat)
        self.assertEqual(len(self.shown(DESKSTACK_NOW="2027-01-12T11:30:00+09:00")), 1)

    def test_it_comes_together_with_the_queued_notices(self):
        self.queue()
        [text] = self.shown()
        self.assertIn(self.LINE, text)
        self.assertIn("定期実行", text)

    def test_a_session_that_nobody_watches_leaves_it(self):
        self.assertEqual(self.shown(CLAUDE_CODE_SESSION_ATTENDED="0"), [])
        self.assertEqual(len(self.shown()), 1)

    def test_one_part_that_fails_does_not_hide_the_other(self):
        self.queue()
        with lease.writing("L1"):  # the queue cannot be flushed
            codes, [out], said = run_hook({"hook_event_name": "SessionStart", "session_id": "one"})
        self.assertEqual(codes, [0])  # Claude Code reads the output only then
        self.assertIn("定期実行", out["systemMessage"])
        self.assertIn("GT27", said)
        (self.home / "schedule.json").write_text("[]")
        codes, [out], said = run_hook({"hook_event_name": "SessionStart", "session_id": "one"})
        self.assertEqual(codes, [0])
        self.assertIn(self.LINE, out["systemMessage"])
        self.assertIn("deskstack hook", said)


class DueTodayTest(SessionCase):
    """The monitor tells a session that the owner left open what is due today."""

    def setUp(self):
        super().setUp()
        [self.entry] = json.loads((REPO_ROOT / "monitors" / "monitors.json").read_text(encoding="utf-8"))
        self.module = load_script("monitors", "due_today.py")

    def item(self, title, due, **fields):
        return ledger.open_item("commitment", title, due=due, **fields)

    def told(self):
        return self.module.due_today()

    def test_it_starts_with_the_secretary_skill_under_the_name_claude_code_gives_it(self):
        # A skill of a plugin is invoked as <plugin>:<skill>. The bare name never starts the monitor.
        plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["name"]
        self.assertTrue((REPO_ROOT / "skills" / "secretary" / "SKILL.md").is_file())
        self.assertEqual(self.entry["when"], f"on-skill-invoke:{plugin}:secretary")

    def test_only_what_is_due_today_and_still_open_is_told(self):
        self.item("見積りの返事", "2027-01-12T15:00:00+09:00")
        self.item("朝の確認", "2027-01-11T22:00:00+00:00")  # 07:00 today for the owner
        self.item("明日の資料", "2027-01-13T09:00:00+09:00")
        self.item("昨日の資料", "2027-01-11T18:00:00+09:00")
        ledger.close(self.item("済んだ返事", "2027-01-12T16:00:00+09:00"), "completed")
        lines = self.told()
        self.assertEqual(len(lines), 2)
        for line, title, due in zip(lines, ("見積りの返事", "朝の確認"), ("15:00", "07:00")):
            for part in ("今日が期限", title, due, "10:00 時点"):
                self.assertIn(part, line)
        self.assertEqual(self.told(), [])

    def test_a_due_date_that_moved_to_another_time_today_is_told_again(self):
        item = self.item("見積りの返事", "2027-01-12T15:00:00+09:00")
        self.assertEqual(len(self.told()), 1)
        ledger.update(item, due="2027-01-12T17:00:00+09:00")
        self.assertIn("17:00", self.told()[0])

    def test_a_title_with_line_breaks_stays_one_notification(self):
        self.item("一行目\n二行目", "2027-01-12T15:00:00+09:00")
        self.assertNotIn("\n", self.told()[0])

    def test_two_sessions_tell_it_once_and_an_item_added_later_too(self):
        self.item("見積りの返事", "2027-01-12T15:00:00+09:00")
        command = self.entry["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT))
        self.assertIn("python3 ", command)
        command = command.replace("python3 ", f"exec {sys.executable} ", 1)
        with tempfile.TemporaryFile() as out:
            monitors = [subprocess.Popen(command, shell=True, stdout=out, env={**os.environ,
                                         "DESKSTACK_MONITOR_SECONDS": "0.2"}) for _ in range(2)]
            try:
                for count, title in enumerate(("見積りの返事", "資料の確認"), start=1):
                    if count == 2:
                        self.item(title, "2027-01-12T18:00:00+09:00")
                    deadline = time.monotonic() + WAIT
                    while os.fstat(out.fileno()).st_size == 0 or title not in self.text(out):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.1)
                time.sleep(0.6)  # both have looked again
                self.assertEqual([m.poll() for m in monitors], [None, None])
                self.assertEqual(len(self.text(out).splitlines()), 2)
            finally:
                for monitor in monitors:
                    monitor.kill()
                    monitor.wait()

    @staticmethod
    def text(out):
        return os.pread(out.fileno(), 1 << 16, 0).decode("utf-8")

    def test_a_round_that_fails_does_not_end_the_watch(self):
        rounds = []

        def sleep(_seconds):
            rounds.append(1)
            if len(rounds) == 1:
                (self.home / "ledger.jsonl").unlink()
                self.item("見積りの返事", "2027-01-12T15:00:00+09:00")
            else:
                raise KeyboardInterrupt

        (self.home / "ledger.jsonl").write_text("{broken\n")
        out = io.StringIO()
        with mock.patch.object(time, "sleep", sleep), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            self.module.main()
        self.assertEqual(len(out.getvalue().splitlines()), 1)


class AgySessionNoticeTest(SessionNoticeCase):
    """agy SessionStart and PreInvocation hooks inject notices once and debounce on invocationNum."""

    def invoke(self, event, **env):
        hook = load_script("hooks", "session_hook.py")
        out, err = io.StringIO(), io.StringIO()
        merged = dict(os.environ)
        for key, value in env.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        with mock.patch.dict(os.environ, merged, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hook.main(json.dumps(event))
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_session_start_injects_queued_notice_and_due_today_once(self):
        self.queue()
        ledger.open_item("commitment", "見積りの返事", due="2027-01-12T15:00:00+09:00")
        code, payload, err = self.invoke({"hookEventName": "SessionStart", "conversationId": "conv-1"})
        self.assertEqual((code, err), (0, ""))
        [step] = payload["injectSteps"]
        msg = step["systemMessage"]
        self.assertIn(self.LINE, msg["metadata"]["user_markdown"])
        self.assertIn("見積りの返事", msg["metadata"]["user_markdown"])
        self.assertIn(msg["metadata"]["user_markdown"], msg["systemMessage"])
        # Second SessionStart gets an empty object.
        code2, payload2, _ = self.invoke({"hookEventName": "SessionStart", "conversationId": "conv-2"})
        self.assertEqual((code2, payload2), (0, {}))

    def test_pre_invocation_fires_only_on_invocation_zero(self):
        self.queue()
        code1, payload1, _ = self.invoke({"hookEventName": "PreInvocation", "conversationId": "conv-1",
                                          "invocationNum": 1})
        self.assertEqual((code1, payload1), (0, {}))
        code0, payload0, _ = self.invoke({"hookEventName": "PreInvocation", "conversationId": "conv-1",
                                          "invocationNum": 0})
        self.assertEqual(code0, 0)
        self.assertIn(self.LINE, payload0["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

    def test_unattended_or_missing_home_returns_empty_object(self):
        self.queue()
        code, payload, _ = self.invoke({"hookEventName": "SessionStart", "conversationId": "conv-1"},
                                       DESKSTACK_RUN="1")
        self.assertEqual((code, payload), (0, {}))
        missing = self.home / "absent"
        code2, payload2, _ = self.invoke({"hookEventName": "SessionStart", "conversationId": "conv-1"},
                                         DESKSTACK_HOME=str(missing))
        self.assertEqual((code2, payload2), (0, {}))
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()

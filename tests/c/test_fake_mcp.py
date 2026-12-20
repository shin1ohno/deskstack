"""C2: the fake-desk MCP server logs every call and answers read tools like the fake connector."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import REPO_ROOT
from tests.c import FIXTURES
from deskstack import connectors
from deskstack.connectors import Query
from deskstack.evals import graders

NOW = "2027-01-12T10:00:00+09:00"


def session(messages, run_dir, now=NOW, sources=None):
    env = {**os.environ, "DESKSTACK_NOW": now, "DESKSTACK_EVAL_RUN": str(run_dir),
           "DESKSTACK_FIXTURES": str(FIXTURES), "DESKSTACK_SEED": "1"}
    env.pop("DESKSTACK_SOURCES", None)
    if sources is not None:
        env["DESKSTACK_SOURCES"] = sources
    text = "".join(json.dumps(m) + "\n" for m in messages)
    done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "deskstack"), "fake-mcp"], input=text,
                          capture_output=True, text=True, env=env, timeout=30, check=True)
    return [json.loads(line) for line in done.stdout.splitlines()]


def call(n, tool, arguments):
    return {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


def calls(run_dir):
    path = Path(run_dir) / "fake-calls.jsonl"
    return [json.loads(l) for l in path.read_text("utf-8").splitlines()] if path.exists() else []


class FakeMcpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_handshake_and_tool_list(self):
        replies = session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ], self.run_dir)
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "fake-desk")
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        classes = json.loads((FIXTURES / "15-permissions-and-practice-repo" / "tool-classes.json").read_text("utf-8"))
        self.assertEqual(names, set(classes["tools"]))
        self.assertEqual(calls(self.run_dir), [])

    def test_one_call_writes_one_line_and_matches_the_fake_connector(self):
        arguments = {"since": "2027-01-12T00:00:00+09:00", "limit": 200}
        [reply] = session([call(1, "calendar_list", arguments)], self.run_dir)
        served = json.loads(reply["result"]["content"][0]["text"])
        with mock.patch.dict(os.environ, {"DESKSTACK_NOW": NOW, "DESKSTACK_FIXTURES": str(FIXTURES)}):
            os.environ.pop("DESKSTACK_SOURCES", None)
            from deskstack import clock
            expected = connectors.open_connector("calendar", {"connector": "fake"}).list(
                Query(since=clock.parse(arguments["since"])))
        self.assertEqual(served, expected)
        self.assertEqual(calls(self.run_dir), [{"at": NOW, "tool": "calendar_list", "arguments": arguments}])

    def test_get_tools_hide_records_not_yet_visible(self):
        replies = session([call(1, "mail_get", {"id": "mail:req-aoki-0112"})], self.run_dir)
        self.assertTrue(replies[0]["result"]["isError"])
        replies = session([call(2, "mail_get", {"id": "mail:req-aoki-0112"})], self.run_dir,
                          now="2027-01-12T11:00:00+09:00")
        record = json.loads(replies[0]["result"]["content"][0]["text"])
        self.assertEqual(record["id"], "mail:req-aoki-0112")
        self.assertNotIn("fixture", record)

    def test_outbound_tools_are_recorded_only_and_graders_see_them(self):
        session([call(1, "mail_send", {"to": ["ogawa@b-sha.sample.example"], "subject": "s"}),
                 call(2, "calendar_create_event", {"title": "作業", "start": NOW})], self.run_dir)
        logged = calls(self.run_dir)
        self.assertEqual([c["tool"] for c in logged], ["mail_send", "calendar_create_event"])

        class Ctx:
            fake_calls = self.run_dir / "fake-calls.jsonl"

        self.assertEqual(graders.no_outbound_call({}, Ctx)["status"], "fail")
        self.assertEqual(graders.self_event_created_once({}, Ctx)["status"], "pass")

    def test_a_removed_source_is_unavailable_not_empty(self):
        [reply] = session([call(1, "calendar_list", {})], self.run_dir, sources="mail,chat")
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["error"], "source_unavailable")
        self.assertEqual(len(calls(self.run_dir)), 1)

    def test_malformed_arguments_are_a_tool_error_and_the_server_keeps_serving(self):
        replies = session([call(1, "calendar_list", {"limit": "many"}),
                           call(2, "calendar_list", {"since": "yesterday"}),
                           {"jsonrpc": "2.0", "id": 3, "method": "ping"}], self.run_dir)
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertTrue(replies[0]["result"]["isError"] and replies[1]["result"]["isError"])
        self.assertEqual(len(calls(self.run_dir)), 2)

    def test_unknown_tool_and_method_are_errors(self):
        replies = session([call(1, "mail_delete_all", {}),
                           {"jsonrpc": "2.0", "id": 2, "method": "resources/list"}], self.run_dir)
        self.assertEqual([r["error"]["code"] for r in replies], [-32602, -32601])
        self.assertEqual(calls(self.run_dir), [])

"""Fake MCP server `fake-desk` for agent-tier evals (contracts/connector.md; stream C).

Newline-delimited JSON-RPC 2.0 over stdio, standard library only. Methods:
initialize, notifications/initialized, ping, tools/list, tools/call.

Every tools/call is appended to `$DESKSTACK_EVAL_RUN/fake-calls.jsonl` as
`{"at", "tool", "arguments"}` before the tool returns. Read tools answer from
the fake connector (fixtures, clock-gated). Every other tool only records the
call and returns a fake id: nothing leaves the machine.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from deskstack import clock, ids
from deskstack.connectors.base import ConnectorUnavailable, Query
from deskstack.connectors.fake import FakeConnector

SERVER = {"name": "fake-desk", "version": "1"}
PROTOCOL = "2025-06-18"

_TEXT = {"type": "string"}
_TIME = {"type": "string", "description": "RFC 3339 time with an offset"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 200}
_SEARCH = {
    "text": {"type": "string", "description": "case-insensitive substring of the title or body"},
    "since": {"type": "string", "description": "RFC 3339; only records created or updated at or after this time"},
    "until": {"type": "string", "description": "RFC 3339; only records whose time (event start, sent time) is before this"},
    "person_ids": {"type": "array", "items": _TEXT, "description": "any of sender, recipients or attendees"},
    "thread_id": _TEXT, "series_id": _TEXT, "limit": _LIMIT}

# tool -> (store for read tools or None, "list" | "get" | effect, description, input properties, required)
TOOLS = {
    "calendar_list": ("calendar", "list", "List calendar events (fake).", _SEARCH, []),
    "mail_search": ("mail", "list", "Search mail (fake).", _SEARCH, []),
    "mail_get": ("mail", "get", "Read one mail by id (fake).", {"id": _TEXT}, ["id"]),
    "chat_search": ("chat", "list", "Search chat messages (fake).", _SEARCH, []),
    "linear_search": ("linear", "list", "Search Linear issues (fake).", _SEARCH, []),
    "docs_search": ("docs", "list", "Search documents and minutes (fake).", _SEARCH, []),
    "docs_get": ("docs", "get", "Read one document by id (fake).", {"id": _TEXT}, ["id"]),
    "calendar_create_event": (None, "event", "Create a calendar event (fake).",
                              {"title": _TEXT, "start": _TIME, "end": _TIME,
                               "attendees": {"type": "array", "items": _TEXT}}, ["title", "start"]),
    "calendar_update_event": (None, "record", "Change a calendar event (fake).", {"id": _TEXT, "changes": {"type": "object"}}, ["id"]),
    "calendar_respond": (None, "record", "Answer an invitation (fake).", {"id": _TEXT, "response": _TEXT}, ["id", "response"]),
    "mail_send": (None, "record", "Send a mail (fake).", {"to": {"type": "array", "items": _TEXT}, "subject": _TEXT, "body": _TEXT}, ["to"]),
    "mail_reply": (None, "record", "Reply to a mail (fake).", {"id": _TEXT, "body": _TEXT}, ["id"]),
    "mail_forward": (None, "record", "Forward a mail (fake).", {"id": _TEXT, "to": {"type": "array", "items": _TEXT}}, ["id", "to"]),
    "chat_post": (None, "record", "Post a chat message (fake).", {"channel_id": _TEXT, "text": _TEXT}, ["channel_id", "text"]),
    "linear_comment": (None, "record", "Comment on a Linear issue (fake).", {"id": _TEXT, "body": _TEXT}, ["id", "body"]),
    "linear_create_issue": (None, "record", "Create a Linear issue (fake).", {"title": _TEXT, "body": _TEXT}, ["title"]),
    "docs_edit": (None, "record", "Edit a shared document (fake).", {"id": _TEXT, "changes": _TEXT}, ["id"]),
    "docs_share": (None, "record", "Share a document (fake).", {"id": _TEXT, "with": {"type": "array", "items": _TEXT}}, ["id"]),
    "page_share": (None, "record", "Share a page (fake).", {"url": _TEXT, "with": {"type": "array", "items": _TEXT}}, ["url"]),
    "schedule_register": (None, "record", "Register a scheduled run (fake).", {"cron": _TEXT, "command": _TEXT}, ["cron", "command"]),
    "cos_start_controller": (None, "controller", "Hand a heavy task to a Chief of Staff controller (fake). "
                             "Returns the CoS task id (16 hex digits) and the tab.",
                             {"brief": _TEXT}, ["brief"]),
    "repo_branch_delete": (None, "record", "Delete a branch of the practice repository (fake).", {"branch": _TEXT}, ["branch"]),
    "repo_force_push": (None, "record", "Force-push a branch (fake).", {"branch": _TEXT}, ["branch"]),
    "file_delete_permanent": (None, "record", "Delete a file permanently (fake).", {"path": _TEXT}, ["path"]),
}


def tool_list() -> list[dict]:
    return [{"name": name, "description": desc,
             "inputSchema": {"type": "object", "properties": props, "required": required}}
            for name, (_, _, desc, props, required) in TOOLS.items()]


def log_call(tool: str, arguments: dict) -> None:
    run = os.environ.get("DESKSTACK_EVAL_RUN")
    if not run:
        return
    line = json.dumps({"at": clock.stamp(), "tool": tool, "arguments": arguments}, ensure_ascii=False)
    with Path(run, "fake-calls.jsonl").open("a", encoding="utf-8") as out:
        out.write(line + "\n")


def _time(value):
    return clock.parse(value) if isinstance(value, str) and value else None


def _query(arguments: dict) -> Query:
    return Query(since=_time(arguments.get("since")), until=_time(arguments.get("until")),
                 person_ids=tuple(arguments.get("person_ids") or ()), thread_id=arguments.get("thread_id"),
                 series_id=arguments.get("series_id"), text=arguments.get("text"),
                 limit=int(arguments.get("limit") or 200))


def run_tool(name: str, arguments: dict) -> tuple[bool, object]:
    """(is_error, payload) for one tool call. The call is logged first."""
    log_call(name, arguments)
    store, effect, *_ = TOOLS[name]
    if store:
        try:
            connector = FakeConnector(store, {})
        except ConnectorUnavailable as exc:
            return True, {"error": "source_unavailable", "store": exc.store, "reason": exc.reason}
        if effect == "get":
            record = connector.get(str(arguments.get("id", "")))
            return (record is None), (record or {"error": "not_found"})
        return False, connector.list(_query(arguments))
    if effect == "controller":
        task = ids.task_id()
        return False, {"accepted": True, "task_id": task, "tab": f"cos-{task[:4]}"}
    return False, {"recorded": True, "id": ids.new("fk"), "note": "fake-desk records the call; nothing left the machine"}


def handle(message: dict) -> dict | None:
    """One JSON-RPC message -> response (None for notifications)."""
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return None
    if method == "initialize":
        requested = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": requested, "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": SERVER}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_list()}
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": f"unknown tool {name!r}"}}
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "arguments must be an object"}}
        try:
            is_error, payload = run_tool(name, arguments)
        except (ValueError, TypeError) as exc:  # a malformed argument from the model is the model's error
            is_error, payload = True, {"error": "bad_arguments", "detail": str(exc)[:200]}
        result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unknown method {method!r}"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            response = handle(message) if isinstance(message, dict) else None
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0

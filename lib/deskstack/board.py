"""Status board (状況ボード): four columns from the secretary ledger and the CoS dump.

Columns (contracts/board.md): `you` 利用者がやること, `working` 作業中,
`done` 終わったこと, `waiting` 待っているもの. A row lands in at most one
column. Items carry ids, titles, states, dates and links only.

Gate GT15: no body text reaches the board. Every free-text field is cut to
120 characters and only the fields of board.schema.json#/$defs/item are kept.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

from deskstack import clock, contracts, ledger, notices, scheduler
from deskstack.cos_reader import CosRead

COLUMNS = (("you", "利用者がやること"), ("working", "作業中"), ("done", "終わったこと"),
           ("waiting", "待っているもの"))
TEXT_LIMIT = 120
DONE_DAYS = 7
STALL_MINUTES = 10
NEXT_ACTION_TEXT = {"choose": "選ぶ", "approve": "承認する", "reply": "返事する", "read": "読む"}
CHECKLIST_STATE = {"todo": "todo", "doing": "doing", "waiting": "todo", "needs-user": "todo",
                   "done": "done", "failed": "failed"}


def _cut(text, limit: int = TEXT_LIMIT) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _time(value) -> str | None:
    if isinstance(value, str) and contracts.is_date_time(value):
        return value
    return None


def _sort_key_updated(entry: tuple[dict, str]) -> float:
    updated = entry[1]
    return -clock.parse(updated).timestamp() if updated else 0.0


# --- CoS rows -------------------------------------------------------------------------

def _cos_column(row: dict, in_needs_you: bool) -> str | None:
    phase, section = row.get("phase"), row.get("section")
    if in_needs_you:
        return "you"
    if phase == "cancelled" or section == "needs_you":
        return None
    if phase == "waiting":
        return "waiting"
    if section == "working":
        return "working"
    if section == "idle" and phase == "done" and row.get("recent") is True:
        return "done"
    return None


def _cos_item(row: dict, seen_at: str | None) -> dict:
    item = {"id": _cut(row["id"], 40), "source": "cos", "title": _cut(row["topic"]),
            "state": _cut(row.get("phase") or row.get("state") or "", 20)}
    now = row.get("now") if isinstance(row.get("now"), dict) else {}
    next_text = row.get("need") or now.get("text")
    if next_text:
        item["next_action"] = _cut(next_text)
    since = _time(row.get("started_at"))
    if since:
        item["since"] = since
    if row.get("waiting_on"):
        item["counterpart"] = _cut(row["waiting_on"], 80)
    if row.get("controller_tag"):
        item["controller_tag"] = _cut(row["controller_tag"], 80)
    prs = [p.get("url") for p in row.get("prs") or [] if isinstance(p, dict) and p.get("url")]
    if prs:
        item["link"] = _cut(prs[0], 300)
    if seen_at:
        item["seen_at"] = seen_at
    item["stalled"] = row.get("phase") == "stalled" or row.get("stalled") is True
    return item


def _cos_rows(dump: dict, errors: list[dict]) -> list[tuple[str, dict, str]]:
    """(column, item, updated_at) for every CoS row that is shown."""
    seen_at = _time(dump.get("generated_at"))
    placed: list[tuple[str, dict, str]] = []
    shown: set[str] = set()
    rows = [(r, True) for r in dump.get("needs_you") or []]
    rows += [(r, False) for g in dump.get("groups") or [] for r in g.get("rows") or []]
    for row, in_needs_you in rows:
        missing = [k for k in ("id", "topic", "phase") + (() if in_needs_you else ("section",))
                   if not row.get(k)]
        if missing:
            errors.append({"source": "cos", "id": _cut(row.get("id", "?"), 40),
                           "reason": f"missing {', '.join(missing)}"})
            continue
        if row["id"] in shown:
            continue
        column = _cos_column(row, in_needs_you)
        if column is None:
            continue
        shown.add(row["id"])
        placed.append((column, _cos_item(row, seen_at), _time(row.get("updated_at")) or ""))
    return placed


# --- secretary items --------------------------------------------------------------------

def _stalled(item: dict, now: datetime) -> bool:
    return (item.get("kind") == "light_worker" and not item["closed"]
            and now - clock.parse(item["updated_at"]) >= timedelta(minutes=STALL_MINUTES))


def _secretary_column(item: dict, now: datetime) -> str | None:
    state = item.get("state")
    if item["closed"] or state in ("done", "failed"):
        finished = clock.parse(item.get("closed_at") or item["updated_at"])
        if now - finished > timedelta(days=DONE_DAYS) or item.get("seen_folded"):
            return None
        return "done"
    return {"needs-user": "you", "todo": "working", "doing": "working",
            "waiting": "waiting"}.get(state)


def _secretary_item(item: dict, now: datetime) -> dict:
    out = {"id": item["item_id"], "source": "secretary", "title": _cut(item["title"]),
           "state": item.get("state", "")}
    if item.get("next_action") in NEXT_ACTION_TEXT and not item["closed"]:
        out["next_action"] = NEXT_ACTION_TEXT[item["next_action"]]
    for key in ("due", "since", "seen_at"):
        if item.get(key):
            out[key] = item[key]
    if item.get("counterpart"):
        out["counterpart"] = item["counterpart"]
    link = (item.get("links") or [None])[0] or item.get("result_link")
    if link:
        out["link"] = _cut(link, 300)
    out["stalled"] = _stalled(item, now)
    return out


def _secretary_rows(items: dict[str, dict], now: datetime) -> list[tuple[str, dict, str]]:
    placed = []
    for item in items.values():
        column = _secretary_column(item, now)
        if column:
            placed.append((column, _secretary_item(item, now), item["updated_at"]))
    return placed


def _timer_rows(now: datetime) -> list[tuple[str, dict, str]]:
    """One row for the owner when the timer of the loops has stopped working."""
    since = scheduler.silent_since(now)
    if since is None:
        return []
    since = since.astimezone(now.tzinfo)
    return [("you", {"id": "loops-timer", "source": "secretary", "state": "needs-user", "since": clock.stamp(since),
                     "title": f"ループの定期実行が {since:%m/%d %H:%M} を最後に成功していません",
                     "next_action": "/secretary setup で登録し直す"}, "")]


# --- build and render -------------------------------------------------------------------

def build(cos: CosRead, items: dict[str, dict] | None = None) -> dict:
    """Board JSON (board.schema.json) from a CoS read and the folded ledger."""
    now = clock.now()
    items = ledger.fold() if items is None else items
    errors: list[dict] = []
    if cos.mode == "error":
        errors.append({"source": "cos", "reason": _cut(cos.error or "unreadable", 200)})
    placed = _cos_rows(cos.dump, errors) if cos.dump else []
    placed += _timer_rows(now) + _secretary_rows(items, now)
    columns: dict[str, list] = {key: [] for key, _ in COLUMNS}
    for key, _ in COLUMNS:
        entries = [(item, updated) for column, item, updated in placed if column == key]
        entries.sort(key=_sort_key_updated)
        if key == "you":
            entries.sort(key=lambda e: (e[0].get("due") is None,
                                        clock.parse(e[0]["due"]).timestamp() if e[0].get("due") else 0))
        columns[key] = [item for item, _ in entries]
    cos_source = {"mode": cos.mode}
    if cos.mode != "absent" and _time(cos.read_at):
        cos_source["read_at"] = cos.read_at
    if cos.dump and _time(cos.dump.get("generated_at")):
        cos_source["dump_generated_at"] = cos.dump["generated_at"]
    if cos.error:
        cos_source["error"] = _cut(cos.error, 200)
    board = {"v": 1, "generated_at": clock.stamp(now),
             "sources": {"cos": cos_source,
                         "secretary": {"read_at": clock.stamp(now), "items": len(items)}},
             "columns": columns, "errors": errors}
    problems = contracts.validate(board, contracts.load_schema("board"))
    if problems:
        raise contracts.SchemaError(problems)
    return board


def notify_finished(board: dict, loop: str = "L1") -> list[dict]:
    """One immediate notice per item that reached the done column (principle 25).

    The subject key is the item id; the state hash covers id, column, title and
    link, so a later tick that sees the same finished item sends nothing (GT03).
    Each notice is claimed, so of several callers only one gets it. Returns the
    notices this call got.
    """
    sent = []
    for item in board["columns"]["done"]:
        key = f"board:{item['source']}:{item['id']}".lower()
        facts = {"id": item["id"], "column": "done", "title": item["title"], "link": item.get("link")}
        link = f"（{item['link']}）" if item.get("link") else ""
        line = f"終わりました: {item['title']}{link}"[:300]
        notice = notices.claim(loop, key, notices.state_hash(facts), "immediate", line)
        if notice:
            sent.append(notice)
    return sent


def render_markdown(board: dict) -> str:
    lines = [f"## 状況ボード（{board['generated_at']} 時点）", ""]
    for key, name in COLUMNS:
        items = board["columns"][key]
        lines.append(f"### {name} ({len(items)})")
        if not items:
            lines.append("- なし")
        for item in items:
            what = item.get("next_action") or item["state"]
            when = item.get("due") or item.get("since") or "日時なし"
            stalled = "、止まっている" if item.get("stalled") else ""
            lines.append(f"- {item['title']}（{what}、{when}、{item['source']}{stalled}）")
        lines.append("")
    cos = board["sources"]["cos"]
    cos_text = {"absent": "CoS なし（設定されていません）",
                "error": f"CoS 読み取り失敗: {cos.get('error', '')}"}.get(
        cos["mode"], f"CoS（{cos['mode']}、{cos.get('dump_generated_at') or cos.get('read_at')} の dump）")
    lines.append(f"情報源: {cos_text}、secretary 台帳（{board['sources']['secretary']['read_at']} 読み取り、"
                 f"{board['sources']['secretary']['items']} 件）")
    if board["errors"]:
        lines.append(f"読めなかった行: {len(board['errors'])} 件")
    return "\n".join(lines) + "\n"


_SECTION = {"you": "needs_you", "working": "working", "waiting": "working", "done": "idle"}
_PHASE = {"you": "needs", "working": "working", "waiting": "waiting", "done": "done"}


def _agent_board_row(item: dict, column: str, folded: dict) -> dict:
    phase = "stalled" if item.get("stalled") else _PHASE[column]
    checklist = folded.get("checklist") or [{"text": item["title"], "state":
                                             CHECKLIST_STATE.get(item["state"], "todo")}]
    counts = {s: sum(1 for c in checklist if c["state"] == s)
              for s in ("todo", "doing", "done", "failed")}
    updated = folded.get("updated_at")
    return {
        "id": item["id"], "topic": item["title"], "owner": "secretary",
        "controller_tag": "secretary", "state": item["state"], "section": _SECTION[column],
        "phase": phase, "need": item.get("next_action") if column == "you" else None,
        "now": {"kind": "secretary", "text": item.get("next_action") or item["state"]},
        "waiting_on": item.get("counterpart") if column == "waiting" else None,
        "progress": {**counts, "total": len(checklist), "source": "checklist"},
        "tasks": {"source": "checklist",
                  "items": [{"text": _cut(c["text"], 200), "state": c["state"]} for c in checklist]},
        "updated_at": updated, "started_at": item.get("since"), "recent": column == "done",
        "stalled": bool(item.get("stalled")), "prs": [], "facts": [], "timeline": [],
        "agent": "secretary",
    }


def render_agent_board(board: dict, cos: CosRead, items: dict[str, dict] | None = None) -> dict:
    """The CoS dump unchanged, plus one `secretary` group and its needs-user rows."""
    items = ledger.fold() if items is None else items
    merged = copy.deepcopy(cos.dump) if cos.dump else {
        "generated_at": board["generated_at"], "needs_you": [], "groups": [], "errors": []}
    rows = []
    for key, _ in COLUMNS:
        for item in board["columns"][key]:
            if item["source"] == "secretary":
                rows.append(_agent_board_row(item, key, items.get(item["id"], {})))
    counts = {"working": sum(1 for r in rows if r["phase"] == "working"),
              "stalled": sum(1 for r in rows if r["phase"] == "stalled"),
              "waiting": sum(1 for r in rows if r["phase"] == "waiting"),
              "needs": sum(1 for r in rows if r["phase"] == "needs"),
              "idle": sum(1 for r in rows if r["section"] == "idle")}
    merged.setdefault("groups", []).append({
        "owner": "secretary", "label": "secretary", "tag": "secretary", "repos": [],
        "placements": [], "counts": counts, "rows": rows})
    merged.setdefault("needs_you", []).extend(
        copy.deepcopy(r) for r in rows if r["section"] == "needs_you")
    return merged

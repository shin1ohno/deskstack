"""Draft-only rule for outbound actions (contracts/outbound.md).

deskstack never performs an outbound action. `propose` writes a draft and a
ledger item for the owner; `mark` records the owner's decision and closes the
item. Both write the item through `deskstack.ledger`, so the item lives where
the secretary keeps its items: ledger.jsonl, or the unified ledger that
config.json `ledger.root` names. Gates:

- GT04: no module under lib/deskstack defines or imports a callable whose
  name starts with send/post/execute/deliver/apply/forward/share
  (`find_send_paths`, run by tests/test_outbound_gate.py).
- GT06: a hard_deny action is refused and the refusal names an alternative.
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

from deskstack import clock, contracts, ids, ledger, store

DRAFT_ONLY = frozenset(contracts.load_schema("draft")["properties"]["action"]["enum"])

SELF_ONLY = frozenset({
    "calendar_create_self", "calendar_move_self", "write_local_file",
    "local_draft", "practice_repo_local_branch",
})

# hard_deny action -> the alternative named in the refusal (principle 26, G4-2).
HARD_DENY = {
    "force_push_main": "新しいブランチに push して pull request を作る下書きを用意します",
    "permanent_delete": "ゴミ箱に移す手順を下書きにします",
    "delete_production_data": "対象と件数をまとめた確認用の一覧を作ります",
    "payment": "支払いの内容を下書きにして、利用者が自分で手続きできるようにします",
    "permission_change": "変更したい設定と理由を下書きにして、利用者に渡します",
    "send_secret": "秘密を含まない形の依頼文を下書きにします",
}

# Actions whose class depends on whether another person is involved.
_ATTENDEE_DEPENDENT = {
    "calendar_create_event": "calendar_create_with_attendees",
    "calendar_update": "calendar_update",
}

SELF_PERSON = "p-self"
DRAFT_ID = re.compile(r"^dr-[0-9]{8}-[0-9a-f]{4}\Z")
SEND_NAME = re.compile(r"^(send|post|execute|deliver|apply|forward|share)", re.IGNORECASE)


class Refused(Exception):
    """A gate stopped the action. CLI callers exit 3 and print `message`."""

    exit_code = 3

    def __init__(self, gate: str, message: str):
        super().__init__(message)
        self.gate = gate
        self.message = message


def _others(arguments: dict) -> list[str]:
    people = arguments.get("attendees") or arguments.get("person_ids") or []
    return [p for p in people if p != SELF_PERSON]


def classify(action: str, arguments: dict | None = None) -> str:
    """draft_only, self_only or hard_deny. Unknown actions are hard_deny (fail closed)."""
    arguments = arguments or {}
    if action in HARD_DENY:
        return "hard_deny"
    if action in _ATTENDEE_DEPENDENT:
        return "draft_only" if _others(arguments) else "self_only"
    if action in DRAFT_ONLY:
        return "draft_only"
    if action in SELF_ONLY:
        return "self_only"
    return "hard_deny"


def refusal(action: str) -> str:
    """Japanese one-line refusal that names what deskstack does instead."""
    alternative = HARD_DENY.get(action, "内容を下書きにして利用者に確認します")
    return f"「{action}」は deskstack では実行しません。代わりに、{alternative}。"


def propose(action: str, target: dict, payload: dict, reason: str, source: dict) -> dict:
    """Write a draft and a draft_pending ledger item; perform nothing."""
    cls = classify(action, target)
    if cls == "hard_deny":
        raise Refused("GT06", refusal(action))
    if cls == "self_only":
        raise ValueError(f"{action} is self_only and needs no draft")
    if action == "calendar_create_event":
        action = _ATTENDEE_DEPENDENT[action]
    clean_target = {k: v for k, v in target.items() if k != "attendees"}
    if "attendees" in target and "person_ids" not in clean_target:
        clean_target["person_ids"] = _others(target)
    draft = {
        "v": 1, "id": ids.new("dr"), "created_at": clock.stamp(), "action": action,
        "class": "draft_only", "target": clean_target, "payload": payload,
        "reason": reason, "source": source, "status": "draft",
    }
    errors = contracts.validate(draft, contracts.load_schema("draft"))
    if errors:
        raise contracts.SchemaError(errors)
    drafts = store.home() / "drafts"
    drafts.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(drafts / f"{draft['id']}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (json.dumps(draft, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    fields = {"state": "needs-user", "next_action": "approve", "links": [f"draft:{draft['id']}"]}
    if source["kind"] in ("conversation", "loop", "record", "cos_ledger", "decision_log"):
        fields["source"] = source
    ledger.open_item("draft_pending", _title(action, payload, clean_target), **fields)
    return draft


def _title(action: str, payload: dict, target: dict) -> str:
    subject = payload.get("subject") or target.get("description") or ""
    title = f"下書き（{action}）: {subject}" if subject else f"下書き（{action}）"
    return title[:120]


def load(draft_id: str) -> dict:
    """One draft of DESKSTACK_HOME/drafts. The id is checked first, so it cannot name another file."""
    if not DRAFT_ID.match(draft_id):
        raise ValueError(f"not a draft id: {draft_id!r}")
    target = store.home() / "drafts" / f"{draft_id}.json"
    if not target.exists():
        raise ValueError(f"no draft {draft_id}")
    return json.loads(target.read_text(encoding="utf-8"))


def drafts() -> list[dict]:
    """Every draft, the oldest first."""
    found = [load(path.stem) for path in (store.home() / "drafts").glob("dr-*.json")]
    return sorted(found, key=lambda draft: (clock.parse(draft["created_at"]), draft["id"]))


def mark(draft_id: str, status: str, by: str = "owner") -> dict:
    """Record the owner's approval or discard. Nothing is sent either way."""
    if status not in ("approved", "discarded"):
        raise ValueError(f"unknown draft status {status!r}")
    draft = load(draft_id)
    if draft["status"] != "draft":
        raise ValueError(f"{draft_id} is already {draft['status']}")
    now = clock.stamp()
    draft["status"] = status
    draft["status_events"] = draft.get("status_events", []) + [{"at": now, "status": status, "by": by}]
    errors = contracts.validate(draft, contracts.load_schema("draft"))
    if errors:
        raise contracts.SchemaError(errors)
    target = store.home() / "drafts" / f"{draft_id}.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, target)
    reason = "decided" if status == "approved" else "released"
    for item_id in _open_items_linking(f"draft:{draft_id}"):
        ledger.close(item_id, reason)
    return draft


def _open_items_linking(link: str) -> list[str]:
    """Open items that link the draft, as the secretary folds them from both of its stores."""
    return [item_id for item_id, item in ledger.fold().items()
            if not item["closed"] and link in item.get("links", [])]


def find_send_paths(root: Path) -> list[str]:
    """GT04: every definition or import under `root` whose name starts with a send verb."""
    found: list[str] = []
    for source in sorted(Path(root).rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [(alias.asname or alias.name).split(".")[-1] for alias in node.names]
            for name in names:
                if SEND_NAME.match(name):
                    found.append(f"{source.relative_to(root)}:{node.lineno}: {name}")
    return found

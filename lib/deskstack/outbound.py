"""Draft-only rule for outbound actions (contracts/outbound.md).

deskstack never performs an outbound action. `propose` writes a draft and a
ledger item for the owner; `mark` records the owner's decision and closes the
item. Both write the item through `deskstack.ledger`, so the item lives where
the secretary keeps its items: ledger.jsonl, or the unified ledger that
config.json `ledger.root` names. Gates:

- GT04: no module under lib/deskstack defines or imports a callable whose
  name starts with send/post/execute/deliver/apply/forward/share, imports a
  module that can connect to another host, or starts a program that is not
  listed here (`find_send_paths`). The modules of the ledger kernel that
  deskstack loads connect only where KERNEL_CONNECTIONS says why
  (`kernel_connections`). Both are run by tests/test_outbound_gate.py.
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

# Modules that can reach another host. urllib.parse and urllib.error cannot, so CONNECTS_NOT takes them out.
CONNECTS = frozenset({
    "urllib", "http", "socket", "ssl", "socketserver", "asyncio", "smtplib", "ftplib", "imaplib", "poplib", "nntplib",
    "telnetlib", "xmlrpc", "webbrowser", "requests", "httpx", "aiohttp", "urllib3", "websocket", "websockets", "boto3",
    "botocore", "slack_sdk", "googleapiclient",
})
CONNECTS_NOT = frozenset({"urllib.parse", "urllib.error"})

STARTS = re.compile(r"subprocess\.(run|Popen|call|check_call|check_output|getoutput|getstatusoutput)"
                    r"|os\.(system|popen|startfile|posix_spawnp?|(exec|spawn)[lv]p?e?)")
PROGRAMS = frozenset({"ruby"})  # may be started by its literal name: it prints the CoS Agent Board
# (file, function) that starts a program whose name is not in the code -> what it starts.
REVIEWED_STARTS = {
    ("commands/loops.py", "_session"): "claude, with the arguments that settings_gen.check_headless_args passed",
    ("scheduler.py", "_call"): "the timer tools of this PC",
    ("evals/agent.py", "session"): "claude against the fake server, for the agent tier of the evals",
    ("evals/judge.py", "grade"): "the judge command that the operator names in DESKSTACK_JUDGE_CMD",
}

# Module of skills/chief-of-staff/scripts that deskstack loads -> why it may connect (contracts/outbound.md).
KERNEL_CONNECTIONS = {
    "aws_creds.py": "credentials for the owner's own ledger",
    "item_store.py": "the owner's own ledger in DynamoDB",
    "ledger_client.py": "the item mirror to the owner's own ledger",
    "ledger_import.py": "an import into the owner's own ledger",
}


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


def _imported(node: ast.AST) -> list[str]:
    """Dotted names that an import statement, or import_module / __import__ with a literal name, loads."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        return [f"{node.module}.{alias.name}" for alias in node.names]
    if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if called in ("import_module", "__import__") and isinstance(node.args[0].value, str):
            return [node.args[0].value]
    return []


def _connecting(node: ast.AST) -> list[str]:
    """The modules among the imports of `node` that can reach another host."""
    return [name for name in _imported(node) if name.split(".")[0] in CONNECTS
            and ".".join(name.split(".")[:2]) not in CONNECTS_NOT]


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> dotted name, for every import of the module."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update({a.asname or a.name.split(".")[0]: a.name if a.asname else a.name.split(".")[0]
                          for a in node.names})
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
    return names


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value, aliases)}.{node.attr}"
    return aliases.get(node.id, "") if isinstance(node, ast.Name) else ""


def _starts_listed_program(call: ast.Call) -> bool:
    """Whether the call names a program of PROGRAMS as the first word of a literal list, with no shell."""
    keywords = {k.arg: k.value for k in call.keywords}
    if {"shell", "executable", None} & set(keywords):
        return False
    words = call.args[0] if call.args else keywords.get("args")
    first = words.elts[0] if isinstance(words, (ast.List, ast.Tuple)) and words.elts else None
    return isinstance(first, ast.Constant) and first.value in PROGRAMS


def _unlisted_starts(tree: ast.AST, file: str) -> list[tuple[int, str]]:
    """(line, function) of each use of a function of STARTS that PROGRAMS and REVIEWED_STARTS do not cover."""
    aliases = _aliases(tree)
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call) and STARTS.fullmatch(_dotted(node.func, aliases)):
            if not _starts_listed_program(node) and (file, function) not in REVIEWED_STARTS:
                found.append((node.lineno, function))
            children = [*node.args, *node.keywords]
        elif isinstance(node, (ast.Name, ast.Attribute)) and STARTS.fullmatch(_dotted(node, aliases)):
            found.append((node.lineno, function))  # kept under another name, where no call shows the program
            children = []
        else:  # a type annotation starts nothing
            children = [child for name, value in ast.iter_fields(node) if name not in ("annotation", "returns")
                        for child in (value if isinstance(value, list) else [value]) if isinstance(child, ast.AST)]
        for child in children:
            visit(child, function)

    visit(tree, "<module>")
    return found


def find_send_paths(root: Path) -> list[str]:
    """GT04: every way under `root` to reach another person or host that this module does not list.

    It reads the source and does not run it. A module name that is computed at run time, and what a listed
    program does with its arguments, are not seen; review covers those.
    """
    found: list[str] = []
    for source in sorted(Path(root).rglob("*.py")):
        file = source.relative_to(root).as_posix()
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [(alias.asname or alias.name).split(".")[-1] for alias in node.names]
            found += [f"{file}:{node.lineno}: {name}" for name in names if SEND_NAME.match(name)]
            found += [f"{file}:{node.lineno}: connects with {name.split('.')[0]}" for name in _connecting(node)]
        found += [f"{file}:{line}: starts a program in {function}" for line, function in _unlisted_starts(tree, file)]
    return found


def kernel_connections(root: Path, kernel: Path) -> list[str]:
    """GT04: the files of `kernel` that `root` loads, directly or through each other, and that can connect."""
    modules = {path.stem: path for path in Path(kernel).glob("*.py")}
    waiting, connecting = list(Path(root).rglob("*.py")), []
    while waiting:
        source = waiting.pop()
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        if source.parent == Path(kernel) and any(_connecting(node) for node in ast.walk(tree)):
            connecting.append(source.name)
        for name in {name.split(".")[0] for node in ast.walk(tree) for name in _imported(node)}:
            if name in modules:
                waiting.append(modules.pop(name))  # taken out, so each module is read once
    return sorted(connecting)

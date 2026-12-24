"""Draft-only rule for outbound actions (contracts/outbound.md).

deskstack never performs an outbound action. `propose` writes a draft and a
ledger item for the owner; `mark` records the owner's decision and closes the
item. Both write the item through `deskstack.ledger`, so the item lives where
the secretary keeps its items: ledger.jsonl, or the unified ledger that
config.json `ledger.root` names. Gates:

- GT04: no module under lib/deskstack defines or imports a callable whose
  name starts with send/post/execute/deliver/apply/forward/share, imports a
  module that is not in IMPORTS, or starts a program or loads a module by a
  computed name, unless REVIEWED says why (`find_send_paths`). The modules of
  the ledger kernel that deskstack loads follow the same rules with
  KERNEL_REVIEWED (`find_kernel_paths`). tests/test_outbound_gate.py runs both.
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

# GT04 reads source code, and these are its lists. A module that is not here is reported, also a harmless one:
# add it after checking that it can neither connect to another host nor start a program.
IMPORTS = frozenset({
    "__future__", "argparse", "ast", "base64", "collections", "contextlib", "copy", "dataclasses", "datetime",
    "deskstack", "email.utils", "fcntl", "fnmatch", "functools", "gc", "hashlib", "hmac", "importlib", "io", "json",
    "locale", "os", "pathlib", "platform", "plistlib", "random", "re", "secrets", "select", "shlex", "shutil", "signal",
    "sqlite3", "stat", "subprocess", "sys", "tempfile", "threading", "time", "traceback", "typing", "unicodedata",
    "urllib.error", "urllib.parse", "uuid", "weakref", "xml.etree", "zlib", "zoneinfo",
})
STARTS = re.compile(r"subprocess\.(run|Popen|call|check_call|check_output|getoutput|getstatusoutput)"
                    r"|os\.(system|popen|startfile|posix_spawnp?|(exec|spawn)[lv]p?e?)")
LOADS = re.compile(r"__import__|exec|eval|globals|locals|importlib\.(import_module|__import__|reload|metadata\.\w+"
                   r"|util\.(spec_from_\w+|find_spec|LazyLoader)|machinery\.\w+)")
# Modules that can start or load something. Passed on as a value, they could be used under a name that shows nothing.
GUARDED = frozenset({"os", "subprocess", "importlib", "importlib.util", "importlib.machinery", "urllib", "sys.modules",
                     "__builtins__"})
# The same modules, and the kernel's ledger client, as attributes of another module, for example shutil.os.
REACHED = frozenset({"os", "_os", "subprocess", "_subprocess", "importlib", "socket", "_socket", "builtins",
                     "ledger_client", "_sibling"})
PROGRAMS = frozenset({"ruby"})  # may be started by its literal name: it prints the CoS Agent Board

# (file, function that starts a program or loads a module, or imported module) -> why. A function covers one use.
REVIEWED = {
    ("ledger.py", "ledger_model"): "the rules of an item",
    ("ledger.py", "ledger_core"): "writes one event of an item",
    ("ledger.py", "ledger_store"): "opens the unified ledger",
    ("ledger.py", "ledger_import"): "moves the items into the unified ledger",
    ("commands/loops.py", "_session"): "claude, with the arguments that settings_gen.check_headless_args passed",
    ("commands/loops.py", "_last_step"): "bin/deskstack of this repository, with the fixed command of a procedure",
    ("scheduler.py", "_call"): "the timer tools of this PC",
    ("evals/agent.py", "session"): "claude against the fake server, for the agent tier of the evals",
    ("evals/judge.py", "grade"): "the judge command that the operator names in DESKSTACK_JUDGE_CMD",
    ("evals/runner.py", "resolve"): "the driver or grader that a committed eval case names",
    ("connectors/__init__.py", "load_class"): "a class of REGISTRY",
    ("commands/fixtures.py", "_privacy_module"): "tools/check_privacy.py",
}
# The same for the modules of skills/chief-of-staff/scripts that deskstack loads (contracts/outbound.md).
KERNEL_REVIEWED = {
    ("aws_creds.py", "urllib.request"): "credentials for the owner's own ledger",
    ("aws_creds.py", "base_credentials"): "the aws command, for the credentials of the owner's profile",
    ("item_store.py", "urllib.request"): "the table of the owner's own ledger",
    ("ledger_client.py", "urllib.request"): "the item mirror to the owner's own ledger",
    ("ledger_client.py", "detached"): "itself, so that a copy to the owner's own ledger outlives the command",
    ("ledger_import.py", "urllib.request"): "an import into the owner's own ledger",
    ("ledger_import.py", "http.client"): "the errors of that import",
    ("ledger_import.py", "socket"): "the errors of that import",
    ("ledger_store.py", "_sibling"): "a module of the kernel, by its file name",
    ("sqlite_store.py", "network_modules"): "nothing: it lists which modules are loaded",
    ("lambda_handler.py", "<module>"): "nothing: it lists its own functions",
}


class Refused(Exception):
    """A gate stopped the action. CLI callers exit 3 and print `message`."""

    exit_code = 3

    def __init__(self, gate: str, message: str):
        super().__init__(message)
        self.gate = gate
        self.message = message


def _named(arguments: dict) -> list:
    """Everyone that `attendees` and `person_ids` name."""
    people = []
    for key in ("attendees", "person_ids"):
        value = arguments.get(key)
        people += value if isinstance(value, list) else [] if value is None else [value]
    return people


def _others(arguments: dict) -> list:
    return [p for p in _named(arguments) if p != SELF_PERSON]


def classify(action: str, arguments: dict | None = None) -> str:
    """draft_only, self_only or hard_deny. Unknown actions are hard_deny (fail closed).

    A calendar change is self_only when the arguments name the owner and nobody else. Arguments that name nobody
    do not say who takes part, so the change is draft_only.
    """
    arguments = arguments or {}
    if action in HARD_DENY:
        return "hard_deny"
    if action in _ATTENDEE_DEPENDENT:
        return "self_only" if _named(arguments) and not _others(arguments) else "draft_only"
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
    if "attendees" in target:
        clean_target["person_ids"] = list(dict.fromkeys(_others(target)))
    draft = {
        "v": 1, "id": ids.new("dr"), "created_at": clock.stamp(), "action": action,
        "class": "draft_only", "target": clean_target, "payload": payload,
        "reason": reason, "source": source, "status": "draft",
    }
    errors = contracts.validate(draft, contracts.load_schema("draft"))
    if errors:
        raise contracts.SchemaError(errors)
    link = f"draft:{draft['id']}"
    _open_items_linking(link)  # a ledger that cannot be read stops this before anything is written
    folder = store.home() / "drafts"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"{draft['id']}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (json.dumps(draft, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    fields = {"state": "needs-user", "next_action": "approve", "links": [link]}
    if source["kind"] in ("conversation", "loop", "record", "cos_ledger", "decision_log"):
        fields["source"] = source
    try:
        ledger.open_item("draft_pending", _title(action, payload, clean_target), **fields)
    except Exception:
        if not _open_items_linking(link):  # the caller hears that it failed, so no draft may stay that no item shows
            path.unlink()
        raise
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
    """Record the owner's approval or discard. Nothing is sent either way.

    The same answer again changes nothing in the draft. It closes the item if the first time ended before that.
    """
    if status not in ("approved", "discarded"):
        raise ValueError(f"unknown draft status {status!r}")
    draft = load(draft_id)
    if draft["status"] not in ("draft", status):
        raise ValueError(f"{draft_id} is already {draft['status']}")
    items = _open_items_linking(f"draft:{draft_id}")
    if draft["status"] == "draft":
        draft["status"] = status
        draft["status_events"] = draft.get("status_events", []) + [{"at": clock.stamp(), "status": status, "by": by}]
        errors = contracts.validate(draft, contracts.load_schema("draft"))
        if errors:
            raise contracts.SchemaError(errors)
        target = store.home() / "drafts" / f"{draft_id}.json"
        temp = target.with_suffix(".json.tmp")
        temp.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, target)
    for item_id in items:
        ledger.close(item_id, "decided" if status == "approved" else "released")
    return draft


def _open_items_linking(link: str) -> list[str]:
    """Open items that link the draft, as the secretary folds them from both of its stores."""
    return [item_id for item_id, item in ledger.fold().items()
            if not item["closed"] and link in item.get("links", [])]


def _imported(node: ast.AST) -> list[str]:
    """Dotted names that an import statement loads. Imports within the package (`from . import x`) are left out."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        return [f"{node.module}.{alias.name}" for alias in node.names]
    return []


def _within(name: str, modules) -> bool:
    """Whether the dotted `name` is one of `modules` or inside one."""
    parts = name.split(".")
    return any(".".join(parts[:n]) in modules for n in range(1, len(parts) + 1))


class _Scan(ast.NodeVisitor):
    """What one source file imports, starts and loads. `found` holds (line, what, function or module).

    A name counts as every module that the file imports under it anywhere, so a second import cannot hide the first.
    """

    def __init__(self, tree: ast.AST):
        self.function = "<module>"
        self.found: list[tuple[int, str, str]] = []
        self.loaded: set[str] = set()  # names of modules that the file loads, also through a helper of its own
        self.names = {name: {name} for name in ("__import__", "exec", "eval", "globals", "locals", "__builtins__")}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    full = alias.name if alias.asname else alias.name.split(".")[0]
                    self.names.setdefault(alias.asname or full, set()).add(full)
            elif isinstance(node, ast.ImportFrom):
                for alias, full in zip(node.names, _imported(node)):
                    self.names.setdefault(alias.asname or alias.name, set()).add(full)
        self.visit(tree)
        loaders = {where for _, what, where in self.found if what == "loads a module in"}
        for node in ast.walk(tree):  # _sibling("ledger_client") loads what its argument names
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in loaders
                    and node.args and isinstance(node.args[0], ast.Constant)):
                self.loaded.add(str(node.args[0].value))

    def report(self, node: ast.AST, what: str, where: str | None = None) -> None:
        self.found.append((node.lineno, what, where or self.function))

    def dotted(self, node: ast.AST) -> set[str]:
        if isinstance(node, ast.Attribute):
            return {f"{name}.{node.attr}" for name in self.dotted(node.value)}
        return self.names.get(node.id, set()) if isinstance(node, ast.Name) else set()

    def load(self, node: ast.AST, name: str) -> None:
        self.loaded.add(name.split(".")[0])
        if name.endswith(".*"):
            self.report(node, "imports everything from", name[:-2])
        elif not _within(name, IMPORTS) or ("." in name and name.split(".")[-1] in REACHED):
            self.report(node, "imports", name)

    def visit_Import(self, node) -> None:
        for name in _imported(node):
            self.load(node, name)

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node) -> None:
        outer, self.function = self.function, node.name
        self.generic_visit(node)
        self.function = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def generic_visit(self, node) -> None:
        for name, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST) and name in ("annotation", "returns"):
                    for call in ast.walk(child):  # a type names a class; only a call in it can do something
                        if isinstance(call, ast.Call):
                            self.visit(call)
                elif isinstance(child, ast.AST):
                    self.visit(child)

    def visit_Call(self, node) -> None:
        names = self.dotted(node.func)
        first = node.args[0] if node.args else None
        starts, loads = any(map(STARTS.fullmatch, names)), any(map(LOADS.fullmatch, names))
        if isinstance(node.func, ast.Name) and node.func.id == "vars" and not node.args:
            loads = True  # the same as locals()
        if not starts and not loads:
            self.generic_visit(node)
            return
        if starts and not self.starts_listed_program(node):
            self.report(node, "starts a program in")
        if loads and names <= {"__import__", "importlib.import_module"} and isinstance(first, ast.Constant):
            self.load(node, str(first.value))
        elif loads:
            self.report(node, "loads a module in")
        for child in (*node.args, *node.keywords):
            self.visit(child)

    @staticmethod
    def starts_listed_program(call: ast.Call) -> bool:
        """Whether the call names a program of PROGRAMS as the first word of a literal list, with no shell."""
        keywords = {k.arg: k.value for k in call.keywords}
        if {"shell", "executable", None} & set(keywords):
            return False
        words = call.args[0] if call.args else keywords.get("args")
        first = words.elts[0] if isinstance(words, (ast.List, ast.Tuple)) and words.elts else None
        return isinstance(first, ast.Constant) and first.value in PROGRAMS

    def visit_Name(self, node) -> None:
        """A name or a chain of attributes that is not called, or that is called and starts nothing itself."""
        names = self.dotted(node)
        if any(name in GUARDED or STARTS.fullmatch(name) or LOADS.fullmatch(name) for name in names):
            self.report(node, "passes on what can start or load something in")
        for name in names:
            if name.startswith("urllib.") and not _within(name, IMPORTS):
                self.report(node, "uses", ".".join(name.split(".")[:2]))
        while isinstance(node, ast.Attribute):
            owner = self.dotted(node.value)
            if node.attr in REACHED or "sys.modules" in owner or (node.attr == "__dict__" and owner & GUARDED):
                self.report(node, "reaches a module through another one in")
            node = node.value
        if not isinstance(node, ast.Name):
            self.visit(node)

    visit_Attribute = visit_Name


def _scan(source: Path) -> tuple[ast.AST, _Scan]:
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    return tree, _Scan(tree)


def _unreviewed(scan: _Scan, file: str, reviewed: dict) -> list[str]:
    """The findings that `reviewed` does not explain. A listed function explains one use, not a second one."""
    modules = {name for listed, name in reviewed if listed == file}
    uses = [where for _, what, where in scan.found if what.endswith(" in")]
    found = []
    for line, what, where in scan.found:
        if what in ("imports", "uses"):
            explained = _within(where, modules)
        else:
            explained = where in modules and uses.count(where) == 1
        if not explained:
            found.append(f"{file}:{line}: {what} {where}")
    return found


def find_send_paths(root: Path) -> list[str]:
    """GT04: every way under `root` to reach another person or host that this module does not list.

    It reads the source and does not run it. contracts/outbound.md says what it cannot see.
    """
    found: list[str] = []
    for source in sorted(Path(root).rglob("*.py")):
        file = source.relative_to(root).as_posix()
        tree, scan = _scan(source)
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [(alias.asname or alias.name).split(".")[-1] for alias in node.names]
            found += [f"{file}:{node.lineno}: {name}" for name in names if SEND_NAME.match(name)]
        found += _unreviewed(scan, file, REVIEWED)
    return found


def find_kernel_paths(root: Path, kernel: Path) -> list[str]:
    """GT04 for the files of `kernel` that `root` loads, directly or through each other.

    The kernel may import its own modules, and its functions may have any name.
    """
    modules = {path.stem: path for path in Path(kernel).glob("*.py")}
    own = dict.fromkeys(modules, "a module of the kernel")
    waiting, found = [(source, False) for source in Path(root).rglob("*.py")], []
    while waiting:
        source, in_kernel = waiting.pop()
        _, scan = _scan(source)
        if in_kernel:
            reviewed = {**KERNEL_REVIEWED, **{(source.name, name): why for name, why in own.items()}}
            found += _unreviewed(scan, source.name, reviewed)
        waiting += [(modules.pop(name), True) for name in scan.loaded if name in modules]  # each one is read once
    return sorted(found)

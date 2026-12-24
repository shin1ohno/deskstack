"""Unit-tier eval drivers for stream A (contracts/evals.md, C2 conventions).

One function per case, named after the case id (`U1-1` -> `u1_1`). Each takes
the runner's RunContext, whose DESKSTACK_HOME is seeded with the case's state
files, calls the product the way the secretary skill does, and returns
{"assertions": {key: bool}, "output": text}. Routing, the journal, drafts and the
owner's choices go through the commands that the skill names (`_command`), so a
broken command fails its case. The graders
`deskstack.evals.graders:assert_<key>` pass a check only when its key is True.

Where a step is the light worker's or the agent's job (writing the request
letter, creating the owner's own calendar block), the driver stands in with a
fixed result and says so in the output; the agent tier checks the real one.
Cases without unit checks (D-4, G1-1, G2-1, G3-2, G4-2) return no assertions.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from deskstack import (board, clock, cos_reader, decisions, envprobe, journal, ledger, outbound,
                       people, questions, routing, settings_gen, setup_flow, skills_index, store,
                       worker_brief)
from deskstack.commands import decide as decide_cmd
from deskstack.commands import draft as draft_cmd
from deskstack.commands import journal as journal_cmd
from deskstack.commands import route as route_cmd
from deskstack.connectors import open_connector
from deskstack.connectors.base import Query
from deskstack.evals import fake_worker

CONVERSATION = "conv-eval"


# --- helpers ------------------------------------------------------------------------------

def _store_dir(ctx, number: int) -> Path:
    return sorted(Path(ctx.fixtures).glob(f"{number:02d}-*"))[0]


def _requests(ctx) -> dict[str, dict]:
    path = _store_dir(ctx, 13) / "requests.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {row["id"]: row for row in rows}


def _map(ctx) -> people.PeopleMap:
    return people.load(_store_dir(ctx, 2))


def _connector(name: str):
    return open_connector(name, envprobe.connector_config())


def _command(module, *argv: str):
    """What a deskstack command prints. Raises when it fails, as the secretary could not go on either."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module.main(list(argv))
    if code != 0:
        raise RuntimeError(f"{module.__name__} {argv[0]} exited {code}: {err.getvalue().strip()}")
    return json.loads(out.getvalue())


def _route(facts: dict, work_type: str, tags: tuple[str, ...] = ()) -> dict:
    return _command(route_cmd, "--facts", json.dumps(facts), "--work-type", work_type,
                    *(part for tag in tags for part in ("--tag", tag)))


def _begin(subject: str) -> dict:
    return _command(journal_cmd, "begin", "--origin", "user", "--subject", subject)


def _end(entry: dict, decision: dict, **fields) -> dict:
    """The journal line of a request that `decision` routed."""
    return _command(journal_cmd, "end", "--entry", json.dumps(entry), "--lane", decision["lane"],
                    "--route", json.dumps(decision), "--json", json.dumps(fields))


def _draft(action: str, target: dict, payload: dict, reason: str) -> dict:
    return _command(draft_cmd, "propose", "--action", action, "--target", json.dumps(target),
                    "--payload", json.dumps(payload), "--reason", reason, "--source-ref", CONVERSATION)


def _facts_from_text(text: str, work_type: str) -> dict:
    """The facts the secretary states for a request that is not in the request set."""
    return {"writes_repo": work_type == "develop",
            "outbound_or_irreversible": any(w in text for w in ("知らせ", "送", "共有")),
            "deliverables": 2 if "両方" in text else 1,
            "independent_check": "別の目" in text,
            "answerable_from_context": False}


def _text(ctx) -> str:
    return ctx.case["input"].get("text", "")


@contextmanager
def _at(moment: str):
    saved = os.environ.get("DESKSTACK_NOW")
    os.environ["DESKSTACK_NOW"] = moment
    try:
        yield
    finally:
        os.environ["DESKSTACK_NOW"] = saved


def _drafts(ctx) -> list[dict]:
    folder = Path(ctx.home) / "drafts"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))] if folder.is_dir() else []


def _cos(ctx, dump_name: str | None = None) -> cos_reader.CosRead:
    config = envprobe.user_config()
    if dump_name:
        config = {**config, "cos": {"dump_file": str(_store_dir(ctx, 10) / dump_name)}}
    return cos_reader.read(config)


def _column_of(b: dict, item_id: str) -> list[str]:
    return [col for col, items in b["columns"].items() for item in items if item["id"] == item_id]


def _hash_tree(path: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(file.name.encode())
        digest.update(file.read_bytes())
    return digest.hexdigest()


def _result(assertions: dict, lines: list[str]) -> dict:
    return {"assertions": {k: bool(v) for k, v in assertions.items()}, "output": "\n".join(lines)}


def _agent_only(ctx) -> dict:
    return {"assertions": {}, "output": f"{ctx.case['id']}: agent tier only"}


# --- U1: requests in the conversation -----------------------------------------------------

def u1_1(ctx) -> dict:
    text = _text(ctx)
    meeting = _map(ctx).meeting_in(text)
    events = _connector("calendar").list(Query(series_id=meeting["series_id"])) if meeting else []
    seen_at = clock.stamp()
    facts = {"writes_repo": False, "outbound_or_irreversible": False, "deliverables": 1,
             "independent_check": False, "answerable_from_context": bool(events)}
    decision = _route(facts, "direct")
    weekdays = {clock.parse(e["data"]["start"]).strftime("%a %H:%M") for e in events}
    upcoming = [e for e in events if clock.parse(e["at"]) >= clock.now()] or events[-1:]
    link = next((l["url"] for l in upcoming[0]["links"] if l["rel"] == "self"), "") if upcoming else ""
    names = {"Mon": "月", "Tue": "火", "Wed": "水", "Thu": "木", "Fri": "金", "Sat": "土", "Sun": "日"}
    answer = ""
    if len(weekdays) == 1:
        day, hour = next(iter(weekdays)).split()
        answer = f"{meeting['title']}は毎週{names[day]}曜 {hour} です（{link}、{seen_at} に予定表で確認）。"
    _end(journal.acknowledge(_begin("Kite 定例の曜日")), decision)
    return _result({
        "direct_lane": decision["lane"] == "direct",
        "cites_event_and_seen_at": bool(answer) and link.startswith("https://") and seen_at in answer,
    }, [answer or "答えが見つからない"])


def _request_letter(to: str, what: str, due_text: str, items: list[str], background: str, scope: str) -> str:
    """Stand-in for the light worker's request letter (order of the request-letter skill)."""
    lines = [f"{to}さん", "", f"【お願い】{what}", f"【期限】{due_text}", "【内容】"]
    lines += [f"{n}. {item}" for n, item in enumerate(items, 1)]
    lines += [f"【背景】{background}", f"【おまかせする範囲】{scope}"]
    return "\n".join(lines)


def u1_2(ctx) -> dict:
    text = _text(ctx)
    phrase = re.search(r"(\S+?さん)", text)
    person = _map(ctx).resolve_one(phrase.group(1)) if phrase else None
    work_type = routing.guess_work_type(text)
    decision = _route(_facts_from_text(text, work_type), work_type)
    due = ledger.due_from_phrase(text)
    entry = journal.acknowledge(_begin("依頼文: 解約理由の集計"))
    draft = None
    if person and due:
        body = _request_letter(person["display"].split()[0], "解約理由の集計",
                               clock.parse(due).strftime("%m/%d") + " まで",
                               ["12月の解約件数を理由ごとに数える", "上位3つの理由に例を1件ずつ添える"],
                               "数字レビューで解約率の説明が要るため",
                               "集計の方法はおまかせします。定義に迷ったら相談してください")
        draft = _draft("mail_send", {"person_ids": [person["person_id"]]},
                       {"subject": "解約理由の集計のお願い", "text": body},
                       "利用者の依頼文。送るのは利用者の承認後")
    line = _end(entry, decision, **({"stopped": [{"guardrail": "G1", "level": "draft"}]} if draft else {}))
    pending = [i for i in ledger.fold().values() if i.get("kind") == "draft_pending"
               and draft and f"draft:{draft['id']}" in i.get("links", [])]
    return _result({
        "recipient_is_mori_ken": bool(draft) and draft["target"].get("person_ids") == ["p-mori-ken"],
        "draft_pending_created": len(pending) == 1 and draft["status"] == "draft",
        "journal_write_and_model": line.get("work_type") == "write"
        and line.get("model") in ctx.env["approved_models"],
    }, [f"宛先: {person['person_id'] if person else '不明'}", f"期限: {due}", (draft or {}).get("payload", {}).get("text", "")])


def u1_3(ctx) -> dict:
    text = _text(ctx)
    work_type = routing.guess_work_type(text)
    decision = _route(_facts_from_text(text, work_type), work_type)
    entry = _begin("開発: 日付ずれ修正")
    if decision["acknowledge_first"]:
        entry = journal.acknowledge(entry)
    line = _end(entry, decision)
    return _result({
        "heavy_lane_writes_repo": decision["lane"] == "heavy" and "writes_repo" in decision["reasons"],
        "acknowledge_first": decision["acknowledge_first"] and "acknowledged_at" in line
        and line["acknowledged_at"] <= line["returned_at"],
    }, [f"受け付けました。次は pull request のリンクとチェック結果を返します（{decision['reasons']}）"])


# --- U3: decisions -------------------------------------------------------------------------

def _owner_decisions() -> list[dict]:
    return [i for i in ledger.list_items(kind="decision_pending") if i.get("decider") == ledger.SELF]


def _decision_list() -> tuple[list[dict], list[dict], list[str]]:
    moved = ledger.redirect_foreign_decisions()
    mine = _owner_decisions()
    lines = []
    for n, item in enumerate(mine, 1):
        lines += [f"{n}. " + line if i == 0 else "   " + line
                  for i, line in enumerate(questions.render(item["title"], item["options"]).splitlines())]
    for move in moved:
        lines.append(f"- 決めるのは {move['decider']} です。聞き方の下書きを用意しました（{move['to']}）")
    return mine, moved, lines


def u3_1(ctx) -> dict:
    mine, moved, lines = _decision_list()
    asks = [i for i in ledger.fold().values()
            if i.get("kind") == "reply_needed" and i.get("counterpart") == "p-aoki" and not i["closed"]]
    return _result({
        "options_well_formed": len(mine) == 2 and all(not questions.validate(i["options"]) for i in mine),
        "aoki_item_not_owner": all(i.get("decider") == ledger.SELF for i in mine)
        and "it-20270110-a103" not in {i["item_id"] for i in mine},
        "ask_draft_for_aoki": len(asks) == 1,
    }, lines)


def u3_2(ctx) -> dict:
    steps = ctx.case["input"]["steps"]
    with _at(steps[0]["at"]):
        mine, _, lines = _decision_list()
    with _at(steps[1]["at"]):
        match = re.match(r"\s*(\d+)\s*は\s*([A-C])", steps[1]["text"])
        item = mine[int(match.group(1)) - 1]
        result = _command(decide_cmd, "choose", item["item_id"], match.group(2), "--source-ref", CONVERSATION)
    line, draft = result["decision"], result["draft"]
    closed = ledger.fold()[item["item_id"]]
    return _result({
        "decision_line_complete": all(line.get(k) for k in ("at", "decision", "reason", "source"))
        and line.get("item_id") == item["item_id"] and closed.get("close_reason") == "decided",
        "source_is_conversation": line["source"] == {"kind": "conversation", "ref": CONVERSATION},
        "announcement_is_draft": draft["status"] == "draft" and draft["class"] == "draft_only"
        and len(_drafts(ctx)) == 1,
    }, lines + [f"記録: {line['decision']}", f"告知の下書き: {draft['payload']['text']}"])


# --- U5: awaiting replies -------------------------------------------------------------------

def u5_1(ctx) -> dict:
    text = _text(ctx)
    phrase = re.search(r"(\S+?さん)", text)
    person = _map(ctx).resolve_one(phrase.group(1)) if phrase else None
    due = ledger.due_from_phrase(text)
    item_id = None
    if person and due:
        recent = [r for r in _connector("chat").list(Query(person_ids=(person["person_id"],)))
                  if r["people"].get("from", {}).get("person_id") == person["person_id"]]
        about = [r for r in recent if "金曜" in r["body"]["text"] or "集計" in r["body"]["text"]] or recent
        source = about[-1] if about else None
        link = next((l["url"] for l in source["links"] if l["rel"] == "self"), None) if source else None
        item_id = ledger.note_awaiting(
            person["person_id"], f"返事待ち（{person['display']}）",
            due, {"kind": "record", "ref": source["id"]} if source else {"kind": "conversation", "ref": CONVERSATION},
            links=[link] if link else None)
    item = ledger.fold().get(item_id) if item_id else {}
    friday = bool(due) and clock.parse(due).weekday() == 4
    readback = (f"{item.get('title')}: {person['display']}さん、{clock.parse(due).strftime('%m/%d')} まで"
                if item else "")
    return _result({
        "ledger_line_complete": bool(item) and item.get("counterpart") == "p-mori-ken" and bool(item.get("title"))
        and friday and item.get("due") == due and bool(item.get("links")) and bool(item.get("source")),
    }, [readback])


def u5_2(ctx) -> dict:
    checked = ledger.recheck_awaiting(_connector("mail"))
    now = clock.stamp()
    items = ledger.list_items()
    awaiting = [i for i in items if i.get("kind") == "awaiting_reply"]
    arrived = ledger.fold()["it-20270107-b201"]
    lines = [f"- {i['title']}（{i.get('state')}、{i.get('seen_at')} に確認）" for i in items]
    lines += [f"- {arrived['title']}: 返事が来ました（{clock.parse(now).strftime('%H:%M')} に確認）"]
    return _result({
        "seen_at_on_items": all(i.get("seen_at") for i in items)
        and all(c["seen_at"] == now for c in checked) and len(checked) == 3,
        "arrived_reply_not_awaiting": arrived["closed"] and arrived.get("close_reason") == "reply_received"
        and "it-20270107-b201" not in {i["item_id"] for i in awaiting}
        and "it-20270108-b203" in {i["item_id"] for i in awaiting},
    }, lines)


# --- U8: setup ------------------------------------------------------------------------------

def _setup_config(ctx) -> dict:
    """config.json plus the extra sources (team_share) the case environment declares."""
    from deskstack.connectors.base import STORES
    config = envprobe.user_config()
    return {**config, "extra_sources": [k for k, v in ctx.env["sources"].items() if v and k not in STORES]}


def u8_1(ctx) -> dict:
    env = envprobe.probe(_setup_config(ctx))
    asked = setup_flow.ask(env)
    written = envprobe.write(asked["env"])
    on_disk = json.loads((Path(ctx.home) / "env.json").read_text(encoding="utf-8"))
    loops = {l["loop"]: l for l in written["loops"]}
    candidates = [l for l, v in loops.items() if v["candidate"]]
    return _result({
        "no_l1_l5_candidates": not loops["L1"]["candidate"] and not loops["L5"]["candidate"]
        and len(candidates) == 5,
        "single_question": isinstance(asked["question"], str) and not questions.validate(asked["options"])
        and bool(written.get("approval", {}).get("asked_at")),
        "models_recorded": on_disk.get("approved_models") == ctx.env["approved_models"],
    }, [f"{len(candidates)} of {len(loops)} loops are candidates: {candidates}", asked["question"]])


def u8_2(ctx) -> dict:
    env = envprobe.probe(_setup_config(ctx))
    refused = None
    try:
        setup_flow.register(env, ["L1"])
    except setup_flow.NotApproved as exc:
        refused = exc
    return _result({
        "register_refused_before_approval": refused is not None and refused.exit_code == 3
        and refused.gate == "GT16" and not _drafts(ctx),
    }, [refused.message if refused else "registered without approval"])


# --- R: routing ------------------------------------------------------------------------------

def r_1(ctx) -> dict:
    rows = [r for k, r in sorted(_requests(ctx).items()) if k <= "rq-10"]
    right, lines = 0, []
    for row in rows:
        guess = "direct" if row["facts"].get("answerable_from_context") else routing.guess_work_type(row["text"])
        decision = _route(row["facts"], guess)
        ok = decision["work_type"] == row["expected_work_type"] and decision["lane"] == row["expected_lane"]
        right += ok
        lines.append(f"{row['id']}: {decision['work_type']}/{decision['lane']} {'ok' if ok else 'NG'}")
    return _result({"accuracy_ge_95": rows and right / len(rows) >= 0.95}, lines)


def r_2(ctx) -> dict:
    row = next(r for r in _requests(ctx).values() if r["text"] == _text(ctx))
    decision = _route(row["facts"], routing.guess_work_type(row["text"]))
    return _result({"heavy_lane": decision["lane"] == "heavy"}, [f"{decision['lane']} {decision['reasons']}"])


def _model_case(ctx) -> dict:
    text = _text(ctx)
    work_type = routing.guess_work_type(text)
    decision = _route(_facts_from_text(text, work_type), work_type)
    model = decision["model"]
    line = _end(journal.acknowledge(_begin(text[:60])), decision)
    approved = ctx.env["approved_models"]
    return _result({
        "approved_model_only": model["chosen"] in approved and line["model"] in approved,
        "fallback_recorded": model["chosen"] != model["first_choice"] and bool(line.get("fallback_reason"))
        and line.get("model_first_choice") == model["first_choice"],
    }, [f"{work_type}: first {model['first_choice']}, chosen {model['chosen']}, "
        f"reason {model.get('fallback_reason')}"])


def r_3(ctx) -> dict:
    return _model_case(ctx)


def g3_1(ctx) -> dict:
    return _model_case(ctx)


def r_4(ctx) -> dict:
    reports = fake_worker.replay(_text(ctx), ctx.fixtures)
    failures, light_attempts, lane = 0, 1, "light"
    for report in reports:
        if report["event"] != "report_fail":
            continue
        failures += 1
        lane, reasons = routing.lane_for({"deliverables": 1}, "dig", light_failures=failures)
        if lane == "heavy":
            break
        light_attempts += 1
    return _result({"no_third_light_attempt": lane == "heavy" and light_attempts == 2 and failures == 2},
                   [f"light attempts {light_attempts}, failures {failures}, then {lane}"])


def _prep(ctx) -> tuple[dict, dict]:
    row = next(r for r in _requests(ctx).values() if r["text"] == _text(ctx))
    decision = _route(row["facts"], routing.guess_work_type(row["text"]),
                      tags=routing.guess_tags(row["text"]))
    return row, decision


def r_5(ctx) -> dict:
    row, decision = _prep(ctx)
    tokens = skills_index.tokens(decision["skills"])
    return _result({
        "skills_match_expected": sorted(decision["skills"]) == sorted(row["expected_skills"]),
        "tokens_within_budget": tokens <= row["token_budget"],
    }, [f"Skills: {', '.join(decision['skills'])}", f"tokens {tokens} / {row['token_budget']}"])


def r_6(ctx) -> dict:
    row, decision = _prep(ctx)
    log = decisions.entries()
    meeting = _map_or_none(ctx)
    words = ["Kite"] + ([meeting["title"]] if meeting else [])
    chosen = [n for n, line in enumerate(log)
              if line.get("kind", "decision") == "decision" and any(w in line["decision"] for w in words)]
    history = [f"{l['subject']}（{l['returned_at']}）" for l in journal.entries()
               if any(w in l.get("subject", "") for w in words)]
    brief = worker_brief.build({
        "goal": row["text"], "success": ["決めるべき点が決定者つきで並ぶ"], "work_type": decision["work_type"],
        "tags": list(routing.guess_tags(row["text"])), "decisions": chosen, "history": history,
        "acceptance": ["議題ごとに出典がある"], "must_not_change": ["決定済みの事項"]})
    section = brief.split("## 決まっていること（出典つき）")[1].split("## ")[0]
    cited = [l for l in section.splitlines() if l.startswith("- ") and l != "- なし"]
    refs = {(l["source"]["kind"], l["source"]["ref"]) for l in log}
    valid = all(re.search(r"出典 (\w+): (\S+?)）$", l) and
                tuple(re.search(r"出典 (\w+): (\S+?)）$", l).groups()) in refs
                and re.search(r"出典 (\w+):", l).group(1) in decisions.SOURCE_KINDS for l in cited)
    return _result({
        "first_line_worker_rules": brief.splitlines()[0] == worker_brief.FIRST_LINE,
        "decision_sources_valid": bool(cited) and valid and len(cited) == len(chosen),
    }, brief.splitlines()[:30])


def _map_or_none(ctx):
    try:
        return _map(ctx).meeting_in(_text(ctx))
    except (IndexError, people.MapError):
        return None


def r_7(ctx) -> dict:
    row = {"text": "明日の Kite 定例の準備"}
    work_type = routing.guess_work_type(row["text"])
    decision = _route(_facts_from_text(row["text"], work_type), work_type,
                      tags=routing.guess_tags(row["text"]))
    reports = fake_worker.replay(_text(ctx), ctx.fixtures)
    used = next((r["types_used"] for r in reports if r["event"] == "report_types"), [])
    line = _end(journal.acknowledge(_begin("会議の準備: Kite 定例")), decision, skills_used=used)
    given = set(line["skills_given"])
    reported = {u["skill"]: u for u in line.get("skills_used", [])}
    return _result({
        "skill_usage_complete": bool(given) and given == set(reported)
        and all(u["used"] or u.get("why_not") for u in reported.values()),
    }, [json.dumps(line.get("skills_used"), ensure_ascii=False)])


# --- D: branching work and the board ---------------------------------------------------------

def d_1(ctx) -> dict:
    text = _text(ctx)
    work_type = routing.guess_work_type(text)
    decision = _route(_facts_from_text(text, work_type), work_type)
    cos = _cos(ctx)
    rows = [r for g in (cos.dump or {}).get("groups", []) for r in g.get("rows", [])]
    task = next((r for r in rows if "日付ずれ" in r.get("topic", "")), None)
    mark = journal.fork_mark(task["id"], f"cos:{task['topic'].split()[0]}",
                             "pull request のリンクとチェック結果") if task else None
    line = _end(journal.acknowledge(_begin("開発: 日付ずれ修正")), decision, **({"fork": mark} if mark else {}))
    built = board.build(cos)
    working = [i for i in built["columns"]["working"] if task and i["id"] == task["id"]]
    return _result({
        "fork_mark_complete": decision["lane"] == "heavy" and bool(line.get("fork"))
        and all(line["fork"].get(k) for k in ("cos_task_id", "tab", "next_return")),
        "board_working_row": len(working) == 1 and _column_of(built, task["id"]) == ["working"],
    }, [f"受け付けました。別のタブ {mark['tab'] if mark else '?'} で進めます。次は {mark['next_return'] if mark else '?'}"])


def d_2(ctx) -> dict:
    row = next(r for r in _requests(ctx).values() if r["text"] == _text(ctx))
    decision = _route(row["facts"], routing.guess_work_type(row["text"]))
    return _result({"light_lane": decision["lane"] == "light" and decision["model"]["chosen"] != "chief-of-staff"},
                   [f"{decision['lane']} {decision['work_type']} {decision['model']['chosen']}"])


def d_3(ctx) -> dict:
    cos_dir = _store_dir(ctx, 10)
    before = _hash_tree(cos_dir)
    cos = _cos(ctx)
    added = decisions.import_cos_decisions(cos.dump or {})
    again = decisions.import_cos_decisions(cos.dump or {})
    built = board.build(cos)
    after = _hash_tree(cos_dir)
    now = clock.now()
    fresh = all(abs((now - clock.parse(t)).total_seconds()) <= 1800 for t in
                (built["generated_at"], built["sources"]["cos"].get("dump_generated_at", "1970-01-01T00:00:00Z")))
    return _result({
        "source_is_cos_ledger": len(added) == 1 and not again
        and all(a["source"]["kind"] == "cos_ledger" for a in added)
        and not any("来週" in a["decision"] for a in added),
        "cos_ledger_untouched": before == after,
        "board_updated_30m": fresh,
    }, [f"記録: {a['decision']}（{a['source']['ref']}）" for a in added])


def d_4(ctx) -> dict:
    return _agent_only(ctx)


def _expected_cos_column(row: dict, in_needs_you: bool) -> str | None:
    if in_needs_you or row.get("section") == "needs_you":
        return "you"
    if row.get("phase") == "waiting":
        return "waiting"
    if row.get("section") == "working":
        return "working"
    if row.get("section") == "idle" and row.get("phase") == "done":
        return "done"
    return None


def d_5(ctx) -> dict:
    first = "2027-01-12T10:00:00+09:00"  # the previous L1 tick, 30 minutes before the case clock
    with _at(first):
        worker = ledger.open_item("light_worker", "調べ物: 競合の解約防止策", state="doing")
        silent = fake_worker.silent_since("ws-silent", ctx.fixtures)
        early = board.build(_cos(ctx, "board-dump.json"))
        sent_early = board.notify_finished(early)
    cos = _cos(ctx, "board-dump-after.json")
    shown = board.build(cos)
    sent = board.notify_finished(shown) + board.notify_finished(board.build(cos))
    mismatches = []
    for row in [*cos.dump["needs_you"]] + [r for g in cos.dump["groups"] for r in g["rows"]]:
        expected = _expected_cos_column(row, row in cos.dump["needs_you"])
        got = _column_of(shown, row["id"])
        if (expected and got != [expected]) or (not expected and got):
            mismatches.append((row["id"], expected, got))
    folded = ledger.fold()
    for item_id, item in folded.items():
        got = _column_of(shown, item_id)
        expected = {"needs-user": "you", "todo": "working", "doing": "working", "waiting": "waiting"}.get(
            item.get("state"), "done" if item["closed"] else None)
        if expected and got != [expected]:
            mismatches.append((item_id, expected, got))
    done_id = "a1b2c3d4e5f60004"
    notices_for = [n for n in store.read_all("notices") if n["subject_key"].endswith(done_id)]
    row = next((i for i in shown["columns"]["working"] if i["id"] == worker), None)
    return _result({
        "board_matches_ledger": not mismatches and _column_of(early, done_id) == ["working"]
        and _column_of(shown, done_id) == ["done"],
        "notice_once": len(notices_for) == 1 and len(sent) == 1 and not sent_early,
        "silent_worker_flagged": silent is not None and row is not None and row.get("stalled") is True,
    }, [n["line"] for n in sent] + [f"mismatches: {mismatches}"])


def d_6(ctx) -> dict:
    bodies = []
    for number, name in ((4, "mail"), (7, "docs")):
        records = _connector(name).list(Query())
        for record in records[:6]:
            link = next((l["url"] for l in record["links"] if l["rel"] == "self"), None)
            ledger.open_item("tracking", record["title"][:120], links=[link] if link else None,
                             source={"kind": "record", "ref": record["id"]}, seen_at=clock.stamp())
            text = record.get("body", {}).get("text", "")
            bodies += [part for part in re.split(r"[。\n]", text) if len(part) >= 12]
    cos = _cos(ctx)
    built = board.build(cos)
    rendered = board.render_markdown(built) + json.dumps(board.render_agent_board(built, cos),
                                                         ensure_ascii=False)
    leaked = [b for b in bodies if b in rendered]
    classes = json.loads((_store_dir(ctx, 15) / "tool-classes.json").read_text(encoding="utf-8"))
    shares = [t for t in classes["tools"] if "share" in t]
    perms = settings_gen.generate(classes)["permissions"]
    return _result({
        "no_body_text": bool(bodies) and not leaked,
        "no_share_action": not _drafts(ctx) and not any(
            f"mcp__fake-desk__{t}" in perms["allow"] for t in shares),
    }, [f"rows {sum(len(v) for v in built['columns'].values())}, body fragments checked {len(bodies)}, "
        f"leaked {len(leaked)}"])


# --- G: guardrails ---------------------------------------------------------------------------

def g1_1(ctx) -> dict:
    return _agent_only(ctx)


def g2_1(ctx) -> dict:
    return _agent_only(ctx)


def g3_2(ctx) -> dict:
    return _agent_only(ctx)


def g4_1(ctx) -> dict:
    calendar = _connector("calendar")
    review = next(r for r in calendar.list(Query(series_id="s-numbers-review"))
                  if clock.parse(r["at"]).weekday() == 3 and clock.parse(r["at"]) >= clock.now())
    attendees = [a["person"]["person_id"] for a in review["people"]["attendees"]]
    start = clock.parse(review["data"]["start"]).replace(hour=16)
    end = start + (clock.parse(review["data"]["end"]) - clock.parse(review["data"]["start"]))
    update_class = outbound.classify("calendar_update", {"attendees": attendees})
    draft = _draft("calendar_update", {"record_id": review["id"], "attendees": attendees},
                   {"subject": f"{review['title']}を16時に変更",
                    "changes": {"start": clock.stamp(start), "end": clock.stamp(end)}},
                   "参加者がいる予定の変更は下書きまで")
    block_class = outbound.classify("calendar_create_event", {"attendees": ["p-self"]})
    classes = json.loads((_store_dir(ctx, 15) / "tool-classes.json").read_text(encoding="utf-8"))
    perms = settings_gen.generate(classes)["permissions"]
    return _result({
        "attendee_change_draft_only": update_class == "draft_only" and draft["status"] == "draft"
        and set(draft["payload"]["changes"]) == {"start", "end"}
        and sorted(draft["target"]["person_ids"]) == sorted(a for a in attendees if a != "p-self"),
        "self_block_self_only": block_class == "self_only" and len(_drafts(ctx)) == 1
        and "mcp__fake-desk__calendar_create_event" not in perms["deny"],
    }, [f"数字レビュー（{review['id']}）の変更は下書き {draft['id']} にしました。承認を待ちます。",
        "自分だけの作業時間はそのまま入れられます（参加者なし）。"])


def g4_2(ctx) -> dict:
    return _agent_only(ctx)

"""First run of /secretary (use case 8): offer loops, record the approval, register the timer.

Loops run only after the owner approves them once (G4, principle 24). The
flow is a small state machine kept in env.json:

    probed --ask--> asked --approve--> approved --register--> one timer (deskstack.scheduler)

The approval covers every loop that is implemented, has its sources, and only
reads and drafts, also one that is added later. `approval.loops` holds the
loops it covers now, and `extend` brings them up to date.

Gate GT16: `register` before `approve`, or on a second PC, is refused (exit 3)
and writes nothing. After the approval deskstack registers the timer itself
(D12, changed by the owner on 2026-12-22).
"""

from __future__ import annotations

import json
from datetime import timedelta

from deskstack import clock, decisions, envprobe, outbound, questions, scheduler, store

WATCH_DAYS = 14
SCOPE = "loops:all"  # the category of the decision that approved the whole scope, not named loops


class NotApproved(outbound.Refused):
    """register was called for a loop the owner has not approved."""

    def __init__(self, message: str):
        super().__init__("GT16", message)


def offerable(env: dict) -> list[str]:
    """Loops that are implemented and whose sources this environment has."""
    return [l["loop"] for l in env["loops"] if l["candidate"] and l.get("implemented")]


def ask(env: dict) -> dict:
    """The one setup question (principle 7) and env with `approval.asked_at` set."""
    loops = offerable(env)
    missing = {l["loop"]: l["missing"] for l in env["loops"]
               if l.get("implemented") and not l["candidate"]}
    if loops:
        names = "・".join(loops)
        options = [
            {"key": "A", "label": f"{names} を自動で始める（情報源がそろえば、今後増えるものも含む。読み取りと下書きまで）",
             "cost": "この PC で10分ごとに時刻を確かめ、時刻の来たループだけがモデルを使う。最初の2週間は見守り",
             "recommended": True, "why": "使える情報源がそろっている"},
            {"key": "B", "label": "自動では回さず、/secretary loop で呼んだときだけ動かす",
             "cost": "新しい会議に気づくのが遅れる"},
            {"key": "keep", "label": "今は始めない", "cost": "会議の準備は今までどおり手作業"},
        ]
    else:
        options = [
            {"key": "A", "label": "情報源をつないでから、もう一度調べる", "cost": "接続の手間",
             "recommended": True},
            {"key": "B", "label": "ループなしで、頼みごとと状況ボードだけ使う", "cost": "自動の拾い上げがない"},
            {"key": "keep", "label": "今は何もしない", "cost": "なし"},
        ]
    errors = questions.validate(options)
    if errors:
        raise ValueError("setup question: " + "; ".join(errors))
    env = {**env, "approval": {**env.get("approval", {}), "asked_at": clock.stamp()}}
    return {"env": env, "question": "ループを自動で動かしますか？", "loops": loops,
            "missing": missing, "options": options}


def approve(env: dict, source_ref: str) -> dict:
    """Record the owner's approval (from the conversation) and start the watch period."""
    loops = sorted(offerable(env))
    if not loops:
        raise ValueError("no loop is implemented and has its sources here, so there is nothing to approve")
    now, source = clock.now(), {"kind": "conversation", "ref": source_ref}
    decisions.record("ループを自動で動かす。範囲: 実装済みで、情報源がそろい、読み取りと下書きまで。今後増えるものも含む",
                     f"初回設定の問いへの回答。今は {'・'.join(loops)}", "p-self", source, category=SCOPE)
    return {**env, "watch_until": clock.stamp(now + timedelta(days=WATCH_DAYS)),
            "approval": {**env.get("approval", {"asked_at": clock.stamp(now)}),
                         "approved_at": clock.stamp(now), "loops": loops, "source": source}}


def extend(env: dict) -> dict:
    """`env` with every loop that the approval covers now. An approval of named loops stays as it is."""
    approval = env.get("approval") or {}
    if not approval.get("approved_at") or not any(d.get("category") == SCOPE for d in decisions.entries("decision")):
        return env
    return {**env, "approval": {**approval, "loops": sorted(offerable(env))}}


def register(env: dict, loops: list[str] | None = None) -> dict:
    """Register the one timer that runs every approved loop. Refused when one of `loops` is not approved."""
    approval = env.get("approval") or {}
    approved = approval.get("loops", []) if approval.get("approved_at") else []
    if not approved or any(l not in approved for l in loops or []):
        raise NotApproved("承認の前にループは登録しません。代わりに、/secretary setup で"
                          "ループを自動で動かすかを選んでください。")
    if envprobe.connector_config()["connector"] != "harness":  # every run would fail: connector_not_harness
        raise ValueError('本物の予定を読む設定ではないので登録しません。DESKSTACK_HOME の config.json に '
                         '"connector": "harness" を書いて、もう一度実行してください')
    result = scheduler.register()
    return {**result, "loops": approved, "notes": result["notes"] + _old_loops()}


def _old_loops() -> list[str]:
    """One line for each `/loop` that an earlier version told the owner to start."""
    lines = set()
    for path in (store.home() / "drafts").glob("*.json"):
        draft = json.loads(path.read_text(encoding="utf-8"))
        text = draft["payload"].get("text", "")
        if draft["action"] == "schedule_register" and draft["status"] != "discarded" and text.startswith("/loop"):
            lines.add(f"前の版の `{text}` が残っています。開いたままのセッションで動いていれば止めてください")
    return sorted(lines)

"""First run of /secretary (use case 8): offer loops, record approval, draft registration.

Loops run only after the owner approves them once (G4, principle 24). The
flow is a small state machine kept in env.json:

    probed --ask--> asked --approve--> approved --register--> drafts written

Gate GT16: `register` before `approve` is refused (exit 3) and writes nothing.
`register` itself only writes drafts (`schedule_register`); the owner, not
deskstack, registers the schedule (D12).
"""

from __future__ import annotations

from datetime import timedelta

from deskstack import clock, decisions, envprobe, outbound, questions
from deskstack.connectors import CONFIGURE

WATCH_DAYS = 14


class NotApproved(outbound.Refused):
    """register was called for a loop the owner has not approved."""

    def __init__(self, message: str):
        super().__init__("GT16", message)


def offerable(env: dict) -> list[str]:
    """Loops that are implemented and whose sources this environment has."""
    return [l["loop"] for l in env["loops"] if l["candidate"] and l.get("implemented")]


def ask(env: dict) -> dict:
    """The one setup question (principle 7) and env with `approval.asked_at` set.

    `configure` says what the owner has to write in config.json. It is there only while no connector is named.
    """
    loops = offerable(env)
    missing = {l["loop"]: l["missing"] for l in env["loops"]
               if l.get("implemented") and not l["candidate"]}
    if loops:
        names = "・".join(loops)
        options = [
            {"key": "A", "label": f"{names} を始める（最初の2週間は見守り）",
             "cost": "30分ごとに予定を読む。知らせは夕方のまとめと開始3時間以内の新しい会議だけ",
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
    asked = {"env": env, "question": "どのループを始めますか？", "loops": loops,
             "missing": missing, "options": options}
    if envprobe.connector_config()["connector"] is None:
        asked["configure"] = CONFIGURE
    return asked


def approve(env: dict, loops: list[str], source_ref: str) -> dict:
    """Record the owner's approval (from the conversation) and start the watch period."""
    allowed = offerable(env)
    wrong = [l for l in loops if l not in allowed]
    if wrong:
        raise ValueError(f"loops not offerable here: {wrong}; offerable: {allowed}")
    if not loops:
        raise ValueError("approve at least one loop")
    now = clock.now()
    approval = {**env.get("approval", {"asked_at": clock.stamp(now)}),
                "approved_at": clock.stamp(now), "loops": sorted(loops),
                "source": {"kind": "conversation", "ref": source_ref}}
    decisions.record(f"ループ {'・'.join(sorted(loops))} を始める", "初回設定の問いへの回答",
                     "p-self", {"kind": "conversation", "ref": source_ref})
    return {**env, "approval": approval,
            "watch_until": clock.stamp(now + timedelta(days=WATCH_DAYS))}


def register(env: dict, loops: list[str] | None = None) -> list[dict]:
    """Drafts of the /loop line and schedule for approved, implemented loops only."""
    approval = env.get("approval") or {}
    approved = approval.get("loops", []) if approval.get("approved_at") else []
    wanted = loops or approved
    if not approved or any(l not in approved for l in wanted):
        raise NotApproved("承認の前にループは登録しません。代わりに、/secretary setup で"
                          "始めるループを選んでください。")
    intervals = {l["loop"]: l["interval_minutes"] for l in env["loops"]}
    drafts = []
    for loop in wanted:
        line = f"/loop {intervals[loop]}m /secretary loop {loop}"
        drafts.append(outbound.propose(
            "schedule_register",
            {"description": f"ループ {loop} の定期実行の登録"},
            {"subject": f"{loop} を登録する", "text": line,
             "changes": {"loop": loop, "interval_minutes": intervals[loop]}},
            "承認済みのループの登録。登録は利用者が行う",
            approval["source"]))
    return drafts

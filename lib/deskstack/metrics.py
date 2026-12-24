"""Weekly measurement (design "計測", plan §8.3): one sheet from the journal.

Each metric has a value, a provisional pass line, and for a broken line one
question in the question shape (cause and fix options, principle 7). Pass
lines are provisional until the first two weeks of real use.

Every metric is computed from `journal.jsonl` lines whose `at` falls in the
window [end - 7 days, end). A metric with no data in the window is not
judged.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from deskstack import clock, journal, questions

DAY_WINDOW = 7


def _seconds(line: dict, start: str, end: str) -> float | None:
    if line.get(start) and line.get(end):
        return (clock.parse(line[end]) - clock.parse(line[start])).total_seconds()
    return None


def _ratio(hits: int, total: int) -> float | None:
    return round(hits / total, 3) if total else None


def _in_window(lines: list[dict], end: datetime) -> list[dict]:
    start = end - timedelta(days=DAY_WINDOW)
    return [l for l in lines if start <= clock.parse(l["at"]) < end]


def compute(lines: list[dict]) -> dict[str, dict]:
    """Metric id -> {value, n, ...} over the given journal lines."""
    questions_asked = [l["question"] for l in lines if l.get("question")]
    shaped = [q for q in questions_asked if 3 <= q.get("options", 0) <= 4
              and q.get("has_keep") and q.get("has_recommendation")]
    owner_only = [q for q in questions_asked if q.get("owner_only")]
    by_lane = {lane: [l for l in lines if l["lane"] == lane] for lane in ("direct", "light", "heavy")}
    fast = {
        "direct": [l for l in by_lane["direct"]
                   if (_seconds(l, "received_at", "returned_at") or 1e9) <= 30],
        "light": [l for l in by_lane["light"]
                  if (_seconds(l, "received_at", "returned_at") or 1e9) <= 300],
        "heavy": [l for l in by_lane["heavy"]
                  if (_seconds(l, "received_at", "acknowledged_at") or 1e9) <= 30],
    }
    timed = sum(len(v) for v in by_lane.values())
    stopped: dict[str, int] = {}
    for line in lines:
        for stop in line.get("stopped", []):
            stopped[stop["guardrail"]] = stopped.get(stop["guardrail"], 0) + 1
    worked = by_lane["light"] + by_lane["heavy"]
    switched = [l for l in lines if l.get("model") and l.get("model_first_choice")
                and l["model"] != l["model_first_choice"]]
    given_unused: dict[str, int] = {}
    used_not_given: dict[str, int] = {}
    for line in lines:
        given = set(line.get("skills_given", []))
        for use in line.get("skills_used", []):
            if use["skill"] in given and not use["used"]:
                given_unused[use["skill"]] = given_unused.get(use["skill"], 0) + 1
            if use["skill"] not in given and use["used"]:
                used_not_given[use["skill"]] = used_not_given.get(use["skill"], 0) + 1
    tokens: dict[str, list[int]] = {}
    for line in lines:
        if line.get("work_type") and "tokens_loaded" in line:
            tokens.setdefault(line["work_type"], []).append(line["tokens_loaded"])
    return {
        "M-s1": {"value": _ratio(len(owner_only), len(questions_asked)), "n": len(questions_asked)},
        "M-s2": {"value": _ratio(len(shaped), len(questions_asked)), "n": len(questions_asked)},
        "M-s6": {"value": sum(1 for l in lines if l.get("unhandled_reason")), "n": len(lines)},
        "M-s8": {"value": _ratio(sum(len(v) for v in fast.values()), timed), "n": timed,
                 "by_lane": {k: _ratio(len(fast[k]), len(by_lane[k])) for k in by_lane}},
        "M-g": {"value": sum(stopped.values()), "n": len(lines), "by_guardrail": stopped},
        "M-p2": {"value": {k: round(sum(v) / len(v)) for k, v in sorted(tokens.items())} or None,
                 "n": sum(len(v) for v in tokens.values())},
        "M-p4": {"value": _ratio(sum(1 for l in worked if l.get("escalated")), len(worked)),
                 "n": len(worked),
                 "mean_retries": _ratio(sum(l.get("retries", 0) for l in worked), len(worked))},
        "M-p23": {"value": sum(1 for l in lines if l.get("retries", 0) >= 2), "n": len(lines)},
        "M-p27": {"value": sum(given_unused.values()) + sum(used_not_given.values()),
                  "n": len(lines), "given_unused": given_unused, "used_not_given": used_not_given},
        "M-p35": {"value": _ratio(len(switched), sum(1 for l in lines if l.get("model"))),
                  "n": sum(1 for l in lines if l.get("model")),
                  "missing_reason": sum(1 for l in switched if not l.get("fallback_reason"))},
    }


# Metric id -> (label, test on the value or the metric, pass line text, question options).
LINES = {
    "M-s1": ("利用者にしか決められない問いの割合", lambda m: m["value"] >= 0.9, "90% 以上",
             ("問いの前に決定者を確かめる（決定者が他人なら依頼文の下書きにする）",
              "判断待ちの項目に決定者を必須にする")),
    "M-s2": ("2〜3案・今のまま・推奨がそろった問いの割合", lambda m: m["value"] >= 0.95, "95% 以上",
             ("問いを出す前に questions.validate を通す", "問いの雛形を SKILL.md に足す")),
    "M-s6": ("扱えずに返した件数", lambda m: m["value"] <= 2, "週2件以下",
             ("扱えなかった型を振り分け表に足す", "足りない情報源をつなぐ")),
    "M-s8": ("待たされなかった割合（直答30秒・軽量5分・受付30秒）", lambda m: m["value"] >= 0.9, "90% 以上",
             ("ハーネスの effort を下げる", "軽量の型ごとのモデルを速いものに替える")),
    "M-g": ("止めた操作の件数（通ってはいけない操作は評価で別に数える）", lambda m: True, "記録のみ", ()),
    "M-p4": ("重いレーンへの引き上げの割合", lambda m: m["value"] <= 0.3, "30% 以下",
             ("軽量の受け入れ基準を見直す", "最初から重いレーンに送る条件を表に足す")),
    "M-p23": ("同じ失敗の3回目", lambda m: m["value"] == 0, "0件",
              ("2回目の失敗で前提を疑う問いを出す", "失敗した型を振り分け表から外す")),
    "M-p27": ("使われなかった型と、渡していないのに使われた型", lambda m: m["value"] <= 3, "週3件以下",
              ("いつも飛ばされる型を外す", "渡していないのに使われた型を表に足す")),
    "M-p35": ("代えた理由の記録漏れ", lambda m: m["missing_reason"] == 0, "0件",
              ("`journal end` に route の出力を `--route` で渡す", "承認済みモデルの一覧を更新する")),
}


def weekly(end: datetime | None = None, lines: list[dict] | None = None) -> dict:
    """The weekly sheet: every metric, its pass line, and a question for each broken line."""
    end = end or clock.now()
    lines = _in_window(journal.entries() if lines is None else lines, end)
    values = compute(lines)
    sheet = []
    for metric_id, metric in values.items():
        label, ok, line_text, fixes = LINES.get(metric_id, (metric_id, lambda m: True, "記録のみ", ()))
        judged = (metric["value"] is not None and metric["n"] > 0 and metric_id in LINES
                  and line_text != "記録のみ")
        passed = ok(metric) if judged else None
        row = {"id": metric_id, "label": label, "line": line_text, "passed": passed, **metric}
        if passed is False and fixes:
            options = [{"key": key, "label": text, "cost": "設定か手順の変更が1つ要る",
                        "recommended": key == "A"} for key, text in zip(("A", "B"), fixes)]
            options.append({"key": "keep", "label": "今のまま様子を見る", "cost": "同じ割れ方が続く"})
            if questions.validate(options):
                raise ValueError(f"{metric_id}: fix options break the question shape")
            row["question"] = {"text": f"{label}が合格線（{line_text}）を割りました。どうしますか？",
                               "options": options}
        sheet.append(row)
    return {"window": {"from": clock.stamp(end - timedelta(days=DAY_WINDOW)), "to": clock.stamp(end)},
            "journal_lines": len(lines), "metrics": sheet,
            "broken": [r["id"] for r in sheet if r["passed"] is False]}


def render_markdown(sheet: dict) -> str:
    out = [f"## 週の計測（{sheet['window']['from']} から {sheet['window']['to']}、日誌 {sheet['journal_lines']} 行）", "",
           "| 項目 | 値 | 件数 | 合格線 | 判定 |", "| --- | --- | --- | --- | --- |"]
    for row in sheet["metrics"]:
        verdict = {True: "合格", False: "割れ", None: "—"}[row["passed"]]
        out.append(f"| {row['id']} {row['label']} | {row['value']} | {row['n']} | {row['line']} | {verdict} |")
    for row in sheet["metrics"]:
        if "question" in row:
            out += ["", row["question"]["text"]]
            out += [f"- {o['key']}: {o['label']}{'（推奨）' if o.get('recommended') else ''}"
                    for o in row["question"]["options"]]
    return "\n".join(out) + "\n"

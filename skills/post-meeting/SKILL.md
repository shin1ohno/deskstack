---
name: post-meeting
description: Sort the minutes of a finished meeting into decisions, open points, actions and the user's own commitments, and check them against the brief. 「会議後の整理」「議事録から決まったことと宿題」「会議のまとめ」で使う。会議の事前準備には使わない。
---

# After the meeting

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it when a meeting is over and there are minutes or a transcript.
- Do not use it to prepare a meeting (`meeting-prep`).

## Steps

1. Find the minutes. When there are none, say so, ask for them and stop. Do
   not rebuild the meeting from memory.
2. Write four separate lists: decisions, open points, actions and the user's
   own commitments. Quote the minutes as evidence for each decision and
   action.
3. Write 要確認 for an owner, a deadline, a decider or a risk carrier that the
   minutes do not state. Do not make one up.
4. When there was a brief, say for each of its points whether it came up.
5. Draft the letters that the actions need in the form of
   `../b2-request-letter/SKILL.md`, and the announcement in the form of
   `../b3-decision-notice/SKILL.md`. Read the one that you need.

## Output

```
決まったこと:
- <内容>（決定者: … / リスク受容者: … / 根拠: 「引用」）
決まらなかったこと:
- <内容>（次の担当案: …）
アクション:
- <内容>（担当: … / 期限: … / 根拠: 「引用」）
自分の約束:
- <内容>（期限: …）
事前ブリーフとの答え合わせ:
- <論点>: <出た | 出なかった>
下書き: <依頼文、告知>
```

## Check before you hand it over

- Each decision and action has a quote from the minutes.
- Nothing without evidence has a name or a date. It has 要確認.
- An open point is not listed as a decision.
- Each point of the brief has an answer.

## Example (Sample Co.)

Request: 「Kite 定例の議事録を整理して」（議事録: 「リリースは 1/20 に段階的に行う（青木さん）。森さんが解約理由の集計を金曜までに出す。外部 API の件は次回。」 ブリーフの論点: リリース日、解約データの扱い、外部 API）

Good:

```
決まったこと:
- 1/20 に段階的にリリースする（決定者: 青木さん / リスク受容者: 要確認 / 根拠: 「リリースは 1/20 に段階的に行う（青木さん）」）
決まらなかったこと:
- 外部 API の件（次の担当案: 中村さん）
アクション:
- 解約理由の集計（担当: 森さん / 期限: 金曜 / 根拠: 「森さんが解約理由の集計を金曜までに出す」）
自分の約束:
- なし
事前ブリーフとの答え合わせ:
- リリース日: 出た
- 解約データの扱い: 出た
- 外部 API: 出たが、次回へ送り
下書き: リリースの告知1通
```

Bad: 「外部 API は中村さんが来週までに対応することになりました。」 The
minutes give no owner and no deadline.

## Rules and settings

- Rules: four separate lists, quotes as evidence, 要確認 instead of invention,
  no summary without minutes.
- Settings a person or a team may change: the order of the lists, where the
  minutes live, and the default deadline to propose.

## Measure

- Metric: the share of uses in which nobody corrected a decision, an owner or
  a deadline.
- Data: journal `skills_used`, and decision-log corrections with the category
  `post-meeting`.
- Pass line: 90%. Look at it weekly.

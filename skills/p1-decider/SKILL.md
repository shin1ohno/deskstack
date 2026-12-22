---
name: p1-decider
description: Settle who decides before what to decide. Separates the decider, the person who carries the risk and the user's position, and turns work outside the user's responsibility into a choice for the decider. 「誰が決める？」「これはうちで引き取る？」「決定者は誰」で使う。決定者が明らかな事務連絡には使わない。
---

# Decider first

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it when a request needs a decision, a recommendation or a takeover of
  work, and nobody has said who decides.
- Do not use it for a routine notice whose decider is plain.

## Steps

1. Before the content, name three things separately: the person who decides,
   the person who carries the risk of the result, and the user's position.
   The position is 決める, 推奨する, 相談される or 共有のみ.
2. Write 要確認 for each one that no source settles, and name the person who
   can answer. Do not guess.
3. Return the form that fits the position. When the user recommends, return
   options and a recommendation, not a conclusion.
4. When the work is outside the user's responsibility, do not take it over
   silently. Show where the responsibility is now, where it would move, until
   when, and what stops in exchange. Word it as a choice for the decider.

## Output

```
決定者: <名前。不明なら「要確認（答えられる人: 名前）」>
リスク受容者: <同じ書き方>
あなたの立場: <決める | 推奨する | 相談される | 共有のみ>

<立場に合う形の本文>
```

For work outside the user's responsibility, the body is:

```
責任の今の場所: <人かチーム>
移る先: <人かチーム>
いつまで: <日付>
代わりに止めるもの: <仕事の名前>
決定者が選ぶこと: A <案> / B <案>
```

## Check before you hand it over

- The three lines are there, and each has a source or 要確認 with a name.
- The body fits the position.
- No sentence accepts outside work for the user.

## Example (Sample Co.)

Request: 「B 社の問い合わせ対応、来月からうちで見てと言われた」

Good:

```
決定者: 要確認（答えられる人: 青木さん）
リスク受容者: 要確認（答えられる人: 青木さん）
あなたの立場: 推奨する（推定: 依頼は受けたが、決めた記録がない）

責任の今の場所: サポート担当（石井さん）
移る先: 利用者のチーム
いつまで: 要確認（答えられる人: 青木さん）
代わりに止めるもの: Kite の週次の動作確認（案）
決定者が選ぶこと: A 期限を決めて移し、動作確認を止める（推奨） / B 今の担当のまま、難しい件だけ受ける
```

Bad: 「承知しました。来月からの対応体制と当番表を作りました。」 It takes the
work over, and nobody decided.

## Rules and settings

- Rules: the three lines, 要確認 with a name, no silent takeover.
- Settings a person or a team may change: the labels, and the usual decider
  for each topic.

## Measure

- Metric: the share of uses in which nobody corrected the three lines.
- Data: journal `skills_used`, and decision-log corrections with the category
  `p1-decider`.
- Pass line: 90%. Look at it weekly.

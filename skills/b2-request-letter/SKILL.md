---
name: b2-request-letter
description: Draft a request to another person whose first line alone says what is needed by when. 「依頼文を書いて」「〇〇さんに頼みたい」「お願いの下書き」で使う。会議の準備と決定の告知には使わない。
---

# Request letter

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it to ask a person for work, data or an answer.
- Do not use it to prepare a meeting or to announce a decision
  (`b3-decision-notice`).

## Steps

1. Write the first line so that it alone says what is needed by when. When
   the deadline is unknown, write 期限: 要確認 there.
2. List what you need as numbered items.
3. Give the background: which decision the result is used for.
4. Say what is left to the recipient.
5. Hand over the purpose, not the method. Rewrite an instruction about how to
   work as the shape of the result.
6. For data, state the population, the base date, the period and the numbers
   you want.

## Output

```
<何を>を<いつまで>にお願いします。

1. <項目>
2. <項目>

背景: <何の判断に使うか>
お任せする範囲: <相手が決めてよいこと>
```

## Check before you hand it over

- The first line alone tells the recipient what to do by when.
- No item prescribes a method.
- A data request has the population, the base date, the period and the numbers.

## Example (Sample Co.)

Request: 「森さんに解約理由の集計を頼みたい。Excel のピボットで、木曜まで」

Good:

```
12月の解約理由の集計を、1/14（木）までにお願いします。

1. 解約理由ごとの件数と割合（母数: 12月に解約した全契約 / 基準日: 1/5 / 期間: 12/1〜12/31）
2. 上位3つの理由の、11月との差

背景: 1/14 の数字レビューで、どの理由から手を打つかを決めるために使います。
お任せする範囲: 集計の方法と道具、理由の分類のしかた
```

Bad: 「お疲れさまです。解約の件で少しご相談があります。Excel のピボットで
集計していただけると助かります。」 The first line has no request and no
deadline, and the letter prescribes the method.

## Rules and settings

- Rules: the first line, the order of the parts, purpose instead of method.
- Settings a person or a team may change: how to address the recipient, the
  greeting, the politeness level and the default deadline.

## Measure

- Metric: the share of letters whose recipient did not have to ask what was
  needed or by when.
- Data: journal `skills_used`, and decision-log corrections with the category
  `b2-request-letter`.
- Pass line: 90%. Look at it weekly.

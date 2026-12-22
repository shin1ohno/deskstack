---
name: b1-goal-ops
description: Provisional. Run a goal week by week, with the value needed each week, the gap, the trend over three to four weeks, and one action with one owner per gap. 「目標の進み具合」「今週の目標会議」「目標との差」で使う。単発の依頼には使わない。
---

# Goal operations (暫定)

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it for a goal that is reviewed repeatedly, with a target and a deadline.
- Do not use it for a one-off request.

## Steps

1. Work back from the goal and set the value needed for each week.
2. Show the gap between the actual and the needed value, and the trend over
   the last three to four weeks. Give numbers in the way `p3-numbers` does.
3. For each gap, write one action, one owner and a deadline. The deadline is
   the next review. Do not write an action that has no owner. List the gap
   under 担当が決まっていない差 instead.
4. Ask each owner to write ヘルプ必要 or ヘルプ不要. Silence is not
   ヘルプ不要. Write 未回答.

## Output

```
目標: <値と期限> / 今週の必要値: <値>（計算: …）
| 週 | 必要値 | 実績 | 差 |
傾向: <3〜4週の動き>
打ち手:
| 差 | 打ち手 | 担当 | 期限（次回） | ヘルプ |
担当が決まっていない差: <差と、担当を決められる人>
```

## Check before you hand it over

- The needed values of the remaining weeks add up to what is left of the goal.
- Each action has one owner and the next review as its deadline.
- ヘルプ is the owner's own answer or 未回答.

## Example (Sample Co.)

Request: 「Kite の導入、3月末までに60社。今週の状況をまとめて」（実績: 1週目4社、2週目3社、3週目2社。残り9週）

Good:

```
目標: 3月末までに60社 / 今週の必要値: 5.7社（計算: 残り51社÷残り9週）
| 週 | 必要値 | 実績 | 差 |
| 1 | 5 | 4 | -1 |
| 2 | 5 | 3 | -2 |
| 3 | 5 | 2 | -3 |
傾向: 3週続けて減少（4 → 3 → 2社）
打ち手:
| 差 | 打ち手 | 担当 | 期限（次回） | ヘルプ |
| 3週目 -3社 | 止まっている商談5件の理由を聞く | 森さん | 1/19 | 未回答 |
担当が決まっていない差: なし
```

Bad: 「やや遅れ気味ですが、全員で頑張って巻き返します。ヘルプの声は出て
いないので問題ありません。」 It has no weekly value and no owner, and it reads
silence as ヘルプ不要.

## Rules and settings

- Rules: weekly values from the goal, one action and one owner per gap, and
  the owner's own answer about help.
- Settings a person or a team may change: the review day, the length of a
  period, and the size of a gap that needs an action.

## Measure (暫定)

- Metric: the share of actions that were done by the next review.
- Data: the 打ち手 table of the previous review. The current review checks it.
- Pass line: 90%. Look at it at each review. Two weeks after the first use the
  user chooses to confirm, change or delete this skill.

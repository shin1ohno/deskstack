---
name: p4-reversibility
description: Decide between acting now and waiting by the difference in customer impact and by reversibility, and leave a conclusion, one owner and a dated next check. 「今やるか待つか」「戻せる？」「延期すべき？」で使う。戻せる小さな作業には使わない。
---

# Impact difference and reversibility

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it to choose between acting now and waiting, or between options that
  differ in how hard they are to undo.
- Do not use it for small work that can be undone.

## Steps

1. Compare acting now with waiting by the difference in customer impact:
   the number of cases, the amount of money and the time. Give numbers in the
   way `p3-numbers` does.
2. Do not choose by what is easier for the team.
3. Check whether it can be undone, how long that takes, and whether someone
   can watch the impact.
4. When it cannot be undone or cannot be watched, name the decider and give an
   alternative. Both are required. An unknown decider is written the way
   `p1-decider` does.
5. Always leave the conclusion, one person in charge, and the date and time of
   the next check. 「あとで」 is not a time.

## Output

```
結論: <1文>
影響の差: 
| | 件数 | 金額 | 時間 |
| 今やる | | | |
| 待つ | | | |
戻せるか: <はい | いいえ>（戻すのにかかる時間: …）
見張れるか: <はい | いいえ>（見る数字: … / 見る人: …）
決定者と代わりの手: <戻せないか見張れないときは必須>
担当: <1人>
次回確認: <日時>
```

## Check before you hand it over

- The reason for the conclusion is customer impact, not the team's effort.
- 担当 is one person, and 次回確認 is a date and a time.
- A decision that cannot be undone or watched has a decider and an alternative.

## Example (Sample Co.)

Request: 「Kite の通知の不具合、今夜直す？ 来週まで待つ？」

Good:

```
結論: 今夜直すことを推奨します。
影響の差:
| | 件数 | 金額 | 時間 |
| 今やる | 通知の遅れ 0件 | 0円 | 停止 10分 |
| 待つ | 通知の遅れ 1日40件×7日＝280件（推定） | 数値なし（出せる人: 林さん） | 7日 |
戻せるか: はい（戻すのにかかる時間: 15分）
見張れるか: はい（見る数字: 遅れた通知の件数 / 見る人: 中村さん）
担当: 中村さん
次回確認: 1/13 10:00
```

Bad: 「今夜は人が少なく大変なので、来週あらためて考えましょう。」 It chooses
by the team's effort, and it has no owner and no date.

## Rules and settings

- Rules: compare customer impact, require a decider and an alternative when it
  cannot be undone or watched, and leave the last three lines every time.
- Settings a person or a team may change: the default time until the next
  check, and what counts as a small reversible change.

## Measure

- Metric: the share of recorded decisions that have a dated next check.
- Data: `deskstack decide list`, the lines with `review_on`.
- Pass line: 90%. Look at it weekly.

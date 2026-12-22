---
name: p2-guardrails
description: Provisional. Fix one to three guardrail metrics first, then answer go, conditional go or stop. 「条件付きで進めていい？」「どこまで悪くなったら止める？」「ガードレール」で使う。単発の調べ物には使わない。
---

# Guardrails first (暫定)

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it before starting or widening something whose side effects could hurt
  customers.
- Do not use it for a one-off lookup.

## Steps

1. Before you judge, fix one to three guardrails. Each is a customer
   expectation or a risk metric.
2. Give each guardrail a threshold, a source and the person who watches it.
   Write an unknown value the way `p3-numbers` does.
3. Answer with one of three:
   - 進める
   - 条件付きで進める, with the condition and the stop criterion
   - 止める, with the condition for starting again

## Output

```
ガードレール:
1. <顧客の期待かリスク指標> / しきい値: … / 出典: … / 見る人: …
判断: <進める | 条件付きで進める | 止める>
条件: <条件付きのとき>
停止基準: <条件付きのとき。どの数字がいくつになったら止めるか>
再開条件: <止めるとき>
```

## Check before you hand it over

- There are one to three guardrails, each with all three fields.
- The guardrails come before the judgment.
- 条件付きで進める has a stop criterion, and 止める has a condition for
  starting again.

## Example (Sample Co.)

Request: 「Kite の新しい料金画面、全員に出していい？」

Good:

```
ガードレール:
1. 料金画面からの問い合わせ / しきい値: 1日20件（案） / 出典: 問い合わせ管理表 / 見る人: 石井さん
2. 申し込みの完了率 / しきい値: 60%（案） / 出典: 数値なし（出せる人: 林さん） / 見る人: 林さん
判断: 条件付きで進める
条件: まず利用者の10%に出し、3日間見る（案）
停止基準: 問い合わせが1日20件を超えるか、完了率が60%を下回ったら止める
```

Bad: 「問題なさそうなので進めましょう。何かあれば止めます。」 Nobody can tell
when to stop.

## Rules and settings

- Rules: one to three guardrails before the judgment, and three possible
  judgments.
- Settings a person or a team may change: the metrics, the thresholds and the
  people who watch them.

## Measure (暫定)

- Metric: the share of uses in which nobody corrected a guardrail or the
  judgment.
- Data: journal `skills_used`, and decision-log corrections with the category
  `p2-guardrails`.
- Pass line: 90%. Look at it weekly. Two weeks after the first use the user
  chooses to confirm, change or delete this skill.

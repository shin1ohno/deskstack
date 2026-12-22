---
name: p3-numbers
description: Define a number before giving it, then give the current value, the scale and the trend with a source and a base date. 「数字で押さえて」「今どのくらい？」「増えてる？」「規模は？」で使う。数字の出てこない調整には使わない。
---

# Define, then measure

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it when the answer depends on a number: a current value, a size, a trend.
- Do not use it to arrange work that involves no number.

## Steps

1. Settle the definition, the population, the period, the scope and the
   granularity before you look for the value.
2. Ask only about an ambiguity that would change the number. Ask one or two
   questions, each with a default, and go on with the default.
3. Give the current value with its source and base date.
4. Give the scale as a count and a share.
5. Say whether it is a one-off or continuing, by comparing it with the
   previous period.
6. Replace each adjective that has no number behind it with the number. When
   there is none, write 数値なし and the person who can provide it.
7. Mark an estimate 推定 and show the calculation.

## Output

```
定義: <何を数えるか>（母数: … / 期間: … / 範囲: … / 粒度: …）
確認したいこと: <0〜2問。既定案: …>
現状値: <値>（出典: … / 基準日: …）
規模: <件数>、<割合>
傾向: <一時的 | 継続>（前の期間: <値>）
数値なし: <項目>（出せる人: 名前）
```

## Check before you hand it over

- Each number has a source and a base date, or 推定 and a calculation.
- Each share names its population.
- No adjective stands in for a number.

## Example (Sample Co.)

Request: 「解約、増えてる？」

Good:

```
定義: 月内に解約した契約の割合（母数: 要確認 / 期間: 2026年10〜12月 / 範囲: 全プラン / 粒度: 月）
確認したいこと: 母数は月初の契約数でよいですか。既定案: 月初の契約数
現状値: 2.9%（出典: 解約データ 月次 / 基準日: 2027-01-05）
規模: 件数は数値なし、2.9%
傾向: 継続（10月 2.1% → 11月 2.4% → 12月 2.9%）
数値なし: 解約の件数（出せる人: 林さん）
```

Bad: 「はい、解約はかなり増えていて深刻な状況です。」 It has no definition,
no value and no source.

## Rules and settings

- Rules: the definition comes first, at most two questions with a default,
  数値なし and 推定 as above.
- Settings a person or a team may change: the default population, period and
  granularity of each metric, and the usual source.

## Measure

- Metric: the share of uses in which nobody corrected a definition or a value.
- Data: journal `skills_used`, and decision-log corrections with the category
  `p3-numbers`.
- Pass line: 90%. Look at it weekly.

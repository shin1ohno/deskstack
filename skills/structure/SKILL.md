---
name: structure
description: Turn a broad or vague problem into one question, a provisional answer and a tree of causes or options, in seven steps. 「構造化して」「論点を整理して打ち手を出して」「〜をどうにかしたい」で使う。事実を集めるだけの調べ物には使わない。
---

# Structure a problem

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it when the problem is broad and the user needs a recommendation.
- Do not use it for a lookup that only collects facts.

## Steps

Copy the seven steps into your checklist before you start.

1. Fix the question in one sentence: who decides what, the criteria for
   success, the constraints and the deadline. When the request is vague, write
   a provisional question and go on.
2. Split it into a tree with no gaps and no overlaps. Try two or three ways to
   cut it.
3. Narrow the branches by effect and by how easy they are to move. Find the
   one point that blocks the whole.
4. Write a provisional answer first.
5. Check it, starting from an order-of-magnitude estimate. Analyse in detail
   only the branches that could change the conclusion.
6. Answer 「だから何か」.
7. Add the confidence, the conditions that would change the answer, and the
   next step.

Recommend when you have 40 to 70 percent of the information. Write what is
missing as 前提.

## Output

```
問い（仮）: <1文>。違えば1行で直してください。
結論: <1文>
理由:
1. <重ならない理由。数字と出典>
2. …（2〜4本）
選択肢: <判断が要るときだけ。A / B / C と「今のまま」、推奨1つ、それぞれの代償>
木: <選んだ切り方の木。全体を止めている1点に印。試した別の切り方を1行>
前提: <足りない情報>
確かさ: <高 | 中 | 低> / 答えが変わる条件: … / 次の手: …
```

Drop （仮） and the sentence after it when the user gave the question.

## Check before you hand it over

- The conclusion is one sentence, and each reason has a number and its source.
- You tried two or more ways to cut it.
- You wrote the evidence against the answer first.
- You answered the opposite position.
- The conclusion holds when you move a premise.
- The evidence is not only the evidence that suits the answer.

## Example (Sample Co.)

Request: 「解約率を下げる打ち手を構造化して」（解約データ 月次: 10月 2.1%、11月 2.4%、12月 2.9%、上位の理由は価格、機能不足、サポート）

Good:

```
問い（仮）: 利用者が、3月末までに月次の解約率を 2.1% に戻す打ち手を、今の人数で1つ選ぶ。違えば1行で直してください。
結論: 価格を理由にした解約への打ち手から始めることを推奨します。
理由:
1. 解約率は2か月で 0.8 ポイント上がった（2.1% → 2.9%、解約データ 月次）
2. 価格は解約理由の1位である（解約データ 月次。理由ごとの件数は数値なし）
選択肢: A 下位プランへの変更を案内（推奨、代償: 単価が下がる） / B 機能の追加（代償: 3月に間に合わない見込み、推定） / 今のまま（代償: 上昇が続く）
木: 解約数 ＝ 契約数 × 解約率。解約率 ＝ 価格 ＋ 機能不足 ＋ サポート ＋ その他。★理由ごとの件数がなく、全体を止めている。別の切り方: 契約からの月数で分ける
前提: 理由の順位は件数の順と同じ
確かさ: 中 / 答えが変わる条件: 価格が解約の3割未満 / 次の手: 理由ごとの件数を林さんに頼む
```

Bad: 打ち手を20個並べて終わる。 It has no question, no choice and no reason.

## Rules and settings

- Rules: the seven steps, the order of the output and the five checks.
- Settings a person or a team may change: the default deadline of a question,
  and the depth of the tree.

## Measure

- Metric: the share of uses in which the user did not have the question or the
  conclusion redone.
- Data: journal `skills_used`, and decision-log corrections with the category
  `structure`.
- Pass line: 90%. Look at it weekly.

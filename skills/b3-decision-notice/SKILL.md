---
name: b3-decision-notice
description: Draft the announcement of a decision as five chat lines, with the detailed reasons in a document outline. 「決まったことを知らせて」「告知文」「決定の連絡」で使う。会議の準備と依頼文には使わない。
---

# Decision notice

Items 3, 4 and 6 of `../secretary/references/worker-rules.md` apply. Return a
draft. Do not send, post or create an issue.

## When to use

- Use it to tell people about a decision that was made.
- Do not use it to prepare a meeting or to ask for work
  (`b2-request-letter`).

## Steps

1. Check who decided and where that is recorded. When the decider is not
   confirmed, replace 【決定】 with 【未確定】 and do not word the text as if it
   were decided.
2. Write the chat message in five lines.
3. Move the detailed reasons to the document outline.

## Output

Chat:

```
【決定】<結論1文>
理由: <1〜2文>
影響範囲: <誰、何、いつから>
次: <再開条件か次の手と日時>
詳細: <リンク>
```

Document outline:

```
1. 結論と決定者
2. 比べた案
3. 影響と可逆性
4. 見直し日
5. 出典
```

## Check before you hand it over

- The chat message has five lines, and the first is one sentence.
- 影響範囲 says who, what and from when.
- The decider is confirmed by a source, or the text says 【未確定】.

## Example (Sample Co.)

Request: 「Kite のリリースを 1/20 に段階的にやると決まった。関係者向けの告知を書いて」（決定者: 青木さん、出典: Kite 定例 議事録 1/12）

Good:

```
【決定】Kite は 1/20 に段階的にリリースします。
理由: 問題が出たときに、影響が小さいうちに戻せるためです。
影響範囲: Kite の利用者全員、新しい画面、1/20 から順に
次: 1/21 10:00 に最初の結果を見て、広げるかを決めます。
詳細: https://sample.example/docs/release-plan-0113
```

The outline's first item is 「1/20 に段階的にリリースする。決定者: 青木さん
（Kite 定例 議事録 1/12）」.

Bad: 「いろいろ議論した結果、リリースの方向性がおおむね固まりました。詳細は
追ってご連絡します。」 It has no conclusion, no scope and no next step.

## Rules and settings

- Rules: five lines, reasons in the document, 【未確定】 without a confirmed
  decider.
- Settings a person or a team may change: the tag wording, the channel, the
  people who get it, and where the document lives.

## Measure

- Metric: the share of notices whose conclusion, decider or scope nobody
  corrected.
- Data: journal `skills_used`, and decision-log corrections with the category
  `b3-decision-notice`.
- Pass line: 90%. Look at it weekly.

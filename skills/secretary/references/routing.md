# 振り分けの表

`deskstack route` がこの表どおりに決めます。正本は `config/routing.json` と `config/models.json`、`config/skill-index.json` です。

## レーン

| 条件 | レーン | 実行 |
| --- | --- | --- |
| `writes_repo`、`outbound_or_irreversible`、`deliverables > 1`、`independent_check`、`unsure` のどれか1つ | heavy | 別セッションの chief-of-staff controller。受付を先に返す |
| 上がなく、`answerable_from_context` | direct | secretary 本体。ハーネスのモデル |
| それ以外 | light | 同じセッションのサブエージェント。型ごとのモデル |
| light で受け入れ基準を2回続けて満たさない | heavy | 3回目は light でやらない |
| 型が `develop` | heavy | 開発は常に controller |

## 型ごとのモデル

承認済みのモデルの中で最上位を使います。どれも承認されていなければハーネスのモデルを使い、代えた理由を日誌に書きます。

| 型 | 第1候補 | 第2候補 | 第3候補 |
| --- | --- | --- | --- |
| dig（忠実に掘る） | gpt-6.2-sol | gemini-4-neon | claude-opus-5.5 |
| write（書く） | gemini-4-neon | claude-opus-5.5 | gpt-6.2-sol |
| expand（広げる） | claude-opus-5.5 | gpt-6.2-astra | gemini-4-neon |
| structure（構造化する） | claude-fable-5.2 | gpt-6.2-astra | claude-opus-5.5 |
| review（見直す） | 作ったモデルと別ベンダーで dig の順位が最も高いもの | 同じベンダーの別モデル | なし |
| develop（開発） | chief-of-staff が選ぶ | | |

## スキル

`skills` に入ったものだけを worker に渡します。全部は渡しません（原則2）。どの依頼にどのタグを付けるかは `../SKILL.md` の「頼みごとの手順」3 の表で決めます。会議の準備（`--tag meeting_prep`）は `meeting-prep`、`p1-decider`、`p3-numbers`、`p4-reversibility` の4つです。`p2-guardrails` と `b1-goal-ops` は暫定です。

## 例

```
deskstack route --work-type dig --facts '{"writes_repo":false,"outbound_or_irreversible":false,"deliverables":1,"independent_check":false,"answerable_from_context":false}'
```

`lane` は `light`、`model.chosen` は承認済みの中の dig の最上位です。

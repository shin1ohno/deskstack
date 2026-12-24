---
description: 秘書に頼む。引数なしで状況ボード（初回は設定）、頼みごと、setup、loop L1、digest、board
argument-hint: "[頼みごと | setup | loop L1 | digest | board]"
---

secretary スキルを使って、次の入力を扱ってください。

入力: $ARGUMENTS

- 入力が空: `DESKSTACK_HOME/env.json` がなければ secretary の初回設定（`references/setup.md`）。あれば状況ボード（`deskstack board`）を出す。
- `setup`: 初回設定をやり直す（`references/setup.md`）。承認されたら定期実行の登録まで行う。
- `board`: 状況ボードを出す。
- `loop L1`: `references/loop-l1.md` の手順でループ L1 を1回回す。
- `digest`: 閉じている間に溜めた知らせを、今の状態で確かめてから出す（`deskstack digest flush`）。
- それ以外: 頼みごととして、secretary の「頼みごとの手順」で振り分ける。

外に出るものは下書きまでで止めてください。

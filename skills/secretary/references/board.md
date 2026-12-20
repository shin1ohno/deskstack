# 状況ボード

`deskstack board` が4列のボードを作ります。secretary は出力をそのまま見せ、台帳を読み上げません。

| 列 | 入るもの |
| --- | --- |
| 利用者がやること | CoS の needs_you、secretary の needs-user（判断待ち、承認待ちの下書き、返事が要るもの） |
| 作業中 | CoS の作業中（待ちを除く）、secretary の todo と doing（軽量 worker、約束） |
| 終わったこと | CoS の最近終わったもの、secretary の7日以内に終わったもの（見たと伝えたものを除く） |
| 待っているもの | CoS の waiting、secretary の waiting（返事待ち、追跡、決定者が他人の判断） |

## 使い方

- 見せる: `deskstack board`（markdown）。最後の行に、CoS と台帳をいつ読んだかが出ます。その時刻を添えて答えます。
- Agent Board と一緒に見る: `deskstack board --format agent-board-html` で `DESKSTACK_HOME/board.html` を作ります（`cos.board_rb` の設定が要ります）。
- 終わったものを見たと言われたら: `deskstack board --fold <id>`。
- 止まっている（10分動きのない軽量 worker、CoS の stalled）ものは「止まっている」と出ます。同じ失敗が2回続いたものは、前提を疑う問いを利用者に出します。

## CoS の台帳は読むだけ

CoS の台帳は Agent Board の JSON（`board.rb --dump-json --no-gh`）か、設定した dump ファイルからだけ読みます。CoS の状態ディレクトリのファイルを開かない、CoS のスクリプトを動かさない、CoS に書かない。CoS の行を変えたいときは、該当の controller に頼みます。

## ボードに載せないもの

本文、添付の中身、120字を超える文は載せません。件名、状態、次の一手、期限、相手、リンクだけです。

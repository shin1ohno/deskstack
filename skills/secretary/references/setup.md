# 初回設定

初めての `/secretary`（`DESKSTACK_HOME/env.json` がないとき）、または `/secretary setup` で行います。

1. `deskstack setup ask` を呼ぶ。環境（使える情報源、承認済みのモデル、ハーネスのモデル）を調べて `env.json` に書き、問いを1つ返す。
   `config.json` の `connector` が `harness` でなければ、本物の予定は読めない。先に、`DESKSTACK_HOME/config.json` に `"connector": "harness"` を書くよう利用者に伝える。
2. 返ってきた `question` と `options` を、ハーネスの質問ツールでそのまま出す。`missing` があれば、どのループが何の情報源がなくて使えないかを1行ずつ添える。`configure` があれば、情報源がまだ設定されていないので、その文を問いの前にそのまま伝える。利用者が設定したら手順1からやり直す。
   ほかの PC で定期実行が動いているかは、deskstack からは調べられない。A の「この PC だけ」を必ず読める形で出し、別の PC で登録した覚えがないかを利用者に確かめてもらう。
3. 利用者が A を選んだら `deskstack setup approve --source-ref "<この会話のどこか>"` で承認を記録する。判断ログに残り、2週間の見守り期間が始まる。A 以外（B、keep）を選んだら `deskstack setup decline --source-ref "<この会話のどこか>"` を呼び、手順6へ進む。前の承認があれば取り消され、この PC の定期実行も外れる。
4. 続けて `deskstack setup register` を呼ぶ。この PC に定期実行が1つ登録される。10分ごとに時刻を確かめ、時刻の来たループだけを動かす。利用者がすることはない。返ってきた `notes` は1行ずつそのまま伝える。
5. 古い `/loop` を探す。ハーネスに予定の一覧を出すツールがあれば、`/secretary loop` を回す予定がこのセッションに残っていないかを見る。残っていれば利用者に知らせ、止めるかを任せる。secretary は `/loop` を登録しない。
6. ガードレールの設定は `deskstack setup settings` が出す。利用者の設定ファイルには書かず、出力を見せて、適用するかを利用者に任せる。

承認の前や `decline` の後の `deskstack setup register` は終了コード3で止まり、何も登録しません。

## 承認の範囲

承認は一度だけです。範囲は「実装済みで、情報源がそろい、読み取りと下書きまで。今後増えるものも含む」です。新しいループが条件を満たすと、次の定期実行から自動で加わります。1本だけ止めるときは `deskstack loops off L1`、戻すときは `deskstack loops on L1` です。

## 動かす PC は1台

- 台帳は PC ごとにあるので、定期実行は1台だけに登録します。記録（`DESKSTACK_HOME/schedule.json`）も PC ごとなので、**別の PC に登録があっても `register` は止まりません**。1台だけかを確かめられるのは利用者だけです。
- `register` が止まる（終了コード3）のは、同じ `DESKSTACK_HOME` を別の PC が登録していたときと、この PC の定期実行が別の `DESKSTACK_HOME` のものだったときです。PC の名前を変えただけなら止まりません。
- PC を替えるときは、前の PC で `deskstack setup unregister` を実行してから、新しい PC で `register` します。`DESKSTACK_HOME` を引き継ぎ、前の PC がもうないときは `deskstack setup register --take-over` を使います。
- `register` は何度実行しても定期実行は1つのままです。プラグインの更新で場所が変わると、状況ボードに「別の場所の deskstack を使っています」と出ます。更新によるものなら `register` をもう一度実行します。`claude` の場所が変わったときも同じです。
- PC がスリープしている間は動きません。起きた後に1回だけ動きます。
- 勤務時間中に、PC が起きているのに30分を超えて成功していなければ、状況ボードの「利用者がやること」に1行出ます。定期実行が動いていないときと、ループが失敗し続けているときの両方です。行に書かれたコマンドを実行します。

## 見守り期間

承認から14日間は、ループが変化を見つけなかった回にも「変化なし」を1行出します。期間の終わりは `env.json` の `watch_until` です。

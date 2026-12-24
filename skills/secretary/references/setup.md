# 初回設定

初めての `/secretary`（`DESKSTACK_HOME/env.json` がないとき）、または `/secretary setup` で行います。

1. `deskstack setup ask` を呼ぶ。環境（使える情報源、承認済みのモデル、ハーネスのモデル）を調べて `env.json` に書き、問いを1つ返す。
2. 返ってきた `question` と `options` を、ハーネスの質問ツールでそのまま出す。`missing` があれば、どのループが何の情報源がなくて使えないかを1行ずつ添える。`configure` があれば、情報源がまだ設定されていないので、その文を問いの前にそのまま伝える。
3. 利用者が A を選んだら `deskstack setup approve --loops L1 --source-ref "<この会話のどこか>"` で承認を記録する。判断ログに残り、2週間の見守り期間が始まる。
4. `deskstack setup register` でループの登録コマンドを下書きにする。登録は利用者が行う。secretary は `/loop` もスケジュールも自分で登録しない。
5. ガードレールの設定は `deskstack setup settings` が出す。利用者の設定ファイルには書かず、出力を見せて、適用するかを利用者に任せる。

承認の前の `deskstack setup register` は終了コード3で止まり、何も作りません。

## 見守り期間

承認から14日間は、ループが変化を見つけなかった回にも「変化なし」を1行出します。期間の終わりは `env.json` の `watch_until` です。

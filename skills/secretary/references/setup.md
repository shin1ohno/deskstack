# 初回設定

初めての `/secretary`（`DESKSTACK_HOME/env.json` がないとき）、または `/secretary setup` で行います。

1. `deskstack loops begin L1` で run を始め、返ってきた `run` の番号を控える。手順4まで、`deskstack` コマンドの前に `DESKSTACK_RUN=<run>` を付ける。終了コード3なら L1 の別の run が動いているので、そう1行伝えて止まる。`reads` が空なら手順3へ進む。
2. カレンダーを読んで保存する。`setup ask` は、開いている run がカレンダーの読み取りを保存しているあいだだけ L1 を勧める。
   - `reads` のうちカレンダーの呼び出しを、書かれた `input` のまま行う。答えに次のページがあれば、同じ `input` に `pageToken` を足して読む。
   - 答えごとに `{"tool_name": "<reads の tool>", "tool_input": <使った input>, "tool_response": <ツールの答え>}` を自分だけが読めるファイルに書き、`deskstack ingest save < <ファイル>` で保存する。保存したらファイルを消す。
   - ツールがないか読めないときは、`deskstack ingest fail --store calendar --reason not_connected`（エラーなら `tool_error`）を呼び、カレンダーを読めなかったと1行で伝えて手順3へ進む。
3. `deskstack setup ask` を呼ぶ。環境（使える情報源、承認済みのモデル、ハーネスのモデル）を調べて `env.json` に書き、問いを1つ返す。
4. 問いを出す前に `deskstack loops end L1 --failed` で run を終える。読んだ本文が消え、返事を待つあいだ L1 をふさがない。L1 の仕事はしていないので `--failed` を付ける。
5. 返ってきた `question` と `options` を、ハーネスの質問ツールでそのまま出す。`missing` があれば、どのループが何の情報源がなくて使えないかを1行ずつ添える。`configure` があれば、情報源がまだ設定されていないので、その文を問いの前にそのまま伝える。利用者が設定したら手順1からやり直す。
6. 利用者が L1 を始める案を選んだら `deskstack setup approve --loops L1 --source-ref "<この会話のどこか>"` で承認を記録する。判断ログに残り、2週間の見守り期間が始まる。
7. `deskstack setup register` でループの登録コマンドを下書きにする。登録は利用者が行う。secretary は `/loop` もスケジュールも自分で登録しない。
8. ガードレールの設定は `deskstack setup settings` が出す。利用者の設定ファイルには書かず、出力を見せて、適用するかを利用者に任せる。

承認の前の `deskstack setup register` は終了コード3で止まり、何も作りません。

## 見守り期間

承認から14日間は、ループが変化を見つけなかった回にも「変化なし」を1行出します。期間の終わりは `env.json` の `watch_until` です。

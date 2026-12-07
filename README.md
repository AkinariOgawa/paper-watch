# paper-watch

航空宇宙ジャーナルの新着論文と、毎朝の高引用論文の推薦を iPhone にプッシュ通知します。
GitHub Actions(無料)で動き、通知は ntfy アプリに届きます。

- 新着チェック: 3時間おき(ジャーナル9誌 + AIAA 会議論文 + arXiv)
- 高引用論文の推薦: 毎朝 7:40 JST ごろに3本
- データ元: Crossref API と arXiv API

## セットアップ(約10分)

1. iPhone に **ntfy** アプリを入れ、「+」から推測されにくいトピック名を購読する
   (例: `akinari-papers-` の後ろにランダムな英数字を20文字ほど)。
   トピック名を知っている人は誰でも読めるので、合言葉として扱ってください。
2. GitHub で新しいリポジトリを作り、この一式をそのままアップロードする
   (`.github/workflows/watch.yml` を含めること)。
3. リポジトリの Settings → Secrets and variables → Actions → New repository secret で
   名前 `NTFY_TOPIC`、値に手順1のトピック名を登録する。
4. Actions タブ → paper-watch → Run workflow を1回実行する。
   「paper-watch 設定完了」の通知が届けば成功。初回は既存の論文を既読にするだけで、
   次回から新着だけが通知されます。

## カスタマイズ

すべて `config.toml` で変更できます。

| やりたいこと | 編集する場所 |
|---|---|
| ジャーナルを足す・減らす | `[[journal]]` (ISSN を指定) |
| 通知が多い・少ない | `notify_threshold`、`[keywords.*]` の `strong` |
| 推薦の傾向を変える | `[[recommend]]` の `query` と `weight` |
| 推薦の本数 | `recommend_count` |
| 実行時刻 | `.github/workflows/watch.yml` の `cron` (UTC) |

手元で試すには `python watcher.py new --dry-run` (通知せず結果だけ表示)。

## iPhone ショートカットから読む(任意)

リポジトリが公開なら、最新の一覧が `feed.json` に入っています。
ショートカットで「URLの内容を取得」
(`https://raw.githubusercontent.com/<ユーザー名>/<リポジトリ名>/main/feed.json`)
→「辞書の値を取得」(`new` または `recommend`) →「リストから選択」→「URLを開く」
と並べると、ホーム画面やウィジェットから一覧を開けます。

## 制限

- AAS と IAC の論文は DOI が無く API で取れないため、arXiv に出たものだけ拾います。
- Elsevier の雑誌 (Acta Astronautica など) は Crossref に要旨が無いことが多く、タイトルだけで判定します。
- GitHub の定期実行は混雑時に数十分遅れることがあります。
- 被引用数は Crossref の値で、Google Scholar より少なめに出ます。

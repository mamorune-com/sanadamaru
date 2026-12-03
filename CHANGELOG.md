# 変更の記録

版ごとの変更です。日付は [リリースの一覧](https://github.com/mamorune-com/sanadamaru/releases) にあります。

## v0.3.0

海外の開発者に使ってもらうため、表示を英語にしました。あわせて、記録と締め出しを外の置き場にも残せるようにしました。何も設定しなければ、守りの動きは変わりません。

- PyPI に載せる準備：GitHub でリリースを公開すると、`pip install sanadamaru` で入れられるよう PyPI へ自動で送ります（鍵やパスワードはどこにも置きません）。
- 記録と締め出しを、メモリの外の置き場（`store`）にも残せるようにしました。既定は今までどおりメモリだけです。置き場から読んだ締め出しにも、締め出しの決まり（オンの時だけ・Cloudflare と公開されていない番号は締め出さない・`never_block`・`ban_seconds` の上限）が効きます。置き場が故障しても、守りは止まらず、人を締め出しません。
- エラーの文・記録の行（WARNING・ERROR）・コマンドの表示を英語にしました。`python -m sanadamaru --lang ja demo` で、試しの表示は日本語になります。
- **気をつけること：** 記録の行の文言で絞り込んでいた時は、英語の文言に合わせてください（例：「知らせ：」は `ALERT:` に）。
- README を英語にし、日本語は README.ja.md に移しました。docs/en/ に英語の参考書を足しました。
- コードの中の説明（外から呼ぶ部分の説明文と注釈）と、Issue の投稿フォームを英語にしました。
- 説明書の入れ方を、古い版 v0.2.1 の固定から、GitHub の最新のコードに変えました（v0.2.1 には英語の表示と `--lang` が無いため）。
- 仕組みの解説の、偽の鍵の作り方の式に区切りの1バイト（0x00）を書き足しました。式とコードが一致することをテストで確かめます。
- 「どの扉から持ち出されたか正確に分かる」という説明を、「どの種類の扉（目印）か」に直しました（`/.env` と `/.env.production` は同じ鍵）。
- 偽の扉を7つ足しました（`/.env.dev`・`/.env.save`・`/api/.env`・`/app/.env`・`/backend/.env`・`/admin/.env`・`/laravel/.env`）。探りが実際によく試す形です。中身は `/.env` と同じ目印（env）です。あなたのアプリにこの住所の本物の窓口がある時は、その扉を外してください。
- 締め出しを強くしました（締め出しがオンの時だけ関わります）。
  - 偽の鍵を見出し（`Authorization`・`X-API-Key`・Basic 認証など）で出した相手は、ブラウザを名乗っていても締め出します。よそのサイトからの送信とブラウザが印を付けた時（`Origin`・cross-site）だけは除きます。
  - 印が無いのにブラウザを名乗る相手は、1つ目の扉では締め出さず、10分のうちに2つ目の違う扉に触れたら締め出します（`browser_strikes`・`SANADAMARU_BROWSER_STRIKES`。`0` で前の動き）。
  - 範囲での締め出しを足しました（`range_ban`・`SANADAMARU_RANGE_BAN`・既定はオフ）。同じ範囲（/24・/64）で決めた数の番号を締め出すと、範囲ごと締め出します。記録に `banned_range`、`report()` に `banned_ranges_now` が加わりました。
- 偽の扉の住所は、大文字と小文字を区別しなくなりました（`/.ENV` も扉）。偽の扉を8つ足しました（`/.env.staging`・`/.env.development`・`/.env.test`・`/.aws/credentials`・`/.npmrc`・`/.vscode/sftp.json`・`/.docker/config.json`・`/docker-compose.yml`）。あなたのアプリにこの住所の本物の窓口がある時は、その扉を外してください。
- **気をつけること：** 締め出しをオンにしていて、ブラウザを名乗る相手を締め出したくない時は `SANADAMARU_BROWSER_STRIKES=0` にしてください。
- 送り元が分からない時の警告文を「締め出せない。偽の扉と偽の鍵はふだんどおり答える」に直しました（偽の鍵には 403 を返すため）。

## v0.2.1

v0.2.0 への再レビューで見つかった2点を直しました。どちらも、締め出し（既定はオフ）をオンにした時だけ関わります。

- `trusted_proxies` に `::ffff:1.2.3.0/120` のような「IPv6 の形で書いた IPv4 の範囲」を書いた時、前に立つ仕組み自身を締め出していました。IPv4 の範囲としても比べるようにしました。
- http:// の住所への埋め込みや `referrerpolicy="no-referrer"` では、ブラウザの印（`Sec-Fetch-Site`・`Referer`・`Origin`）がすべて消えます。印が1つも無くても、UA がブラウザの名乗り（`Mozilla/…`）なら締め出さないようにしました。`Sec-Fetch-Site: none`（アドレス欄に打ち込んだ）の時は、これまでどおり締め出します。

## v0.2.0

外部のレビューで見つかった点を直しました。締め出し（既定はオフ）を使う時に、無関係な人を巻き込まないための変更が中心です。

- よそのページに埋め込まれた読み込み（`<img src=".../.env">` など）で扉や偽の鍵に触れた時は、記録だけして締め出しません。`Sec-Fetch-Site`（`none` 以外）・`Referer`・`Origin` で見分けます。記録に `from_page` が加わりました。
- 転送の見出しは、前に立つ仕組みから届いた時だけ読みます。`cloudflare` は直接の相手が Cloudflare の番号の時、`x-forwarded-for` は `trusted_proxies`（新しい設定・`SANADAMARU_TRUSTED_PROXIES`）の範囲か、指定が無ければ公開されていない番号の時です。
- `x-forwarded-for` で段数が合わない時（見出しが短い・間の番号が前に立つ仕組みでない）は、左側を読まずに空にします（締め出しません）。
- 記録の行（WARNING）に1分あたりの上限を付けました（`log_per_minute`・既定60・`SANADAMARU_LOG_PER_MINUTE`）。出さなかった数は次の行と `report()` の `log_lines_not_written` に残ります。
- 記録に残す住所と UA で、見えない書式文字（表示の向きを変える U+202E など）と行・段落の区切りも「?」に替えます。
- `%scope` などの飾りが付いた番号は読みません。

**気をつけること：** Cloudflare の後ろにロードバランサーがある構成（Render など）で `cloudflare` を使っていた時は、`x-forwarded-for` と `SANADAMARU_TRUSTED_HOPS=2` に切り替えてください（[docs/deploy.md](docs/deploy.md)）。そのままでは見出しを読まず、締め出しも働きません（無関係な人を巻き込む側には倒れません）。

## v0.1.0

はじめての版です。

- 偽の扉：攻撃がまず探す19の住所（`/.env`・`/.git/config`・`/wp-login.php`・`*.sql`・`/actuator/env` など）。中身はすべて作り物で、開くたびに同じです。
- 目印入りの偽の鍵：扉と欄ごとに違う鍵。`Authorization`（Bearer・Basic）・`X-API-Key` などと `?` より後ろで使われたら、記録して断ります。扉の外に置く鍵も作れます（`castle.bait_key`）。
- 記録と知らせ：メモリだけ・件数に上限・記録の行と知らせには番号の頭だけ・知らせは同じ扉につき1時間に1回まで（`log_alert` で ERROR として出せます）。
- 締め出し：既定はオフ。期限付き・止めない窓口（`never_block`）は止めない・Cloudflare 自身と公開されていない番号は締め出さない。
- 送り元の読み方：`direct`・`cloudflare`・`x-forwarded-for`（右から数える）。
- つなぎ：ASGI（FastAPI・Starlette・Django）と WSGI（Flask・Django）。
- 他社の鍵の形に似た書き出し（`AKIA`・`sk_live_` など）では起動しません。
- コマンド：`python -m sanadamaru demo`・`python -m sanadamaru doors`
- 参考書：越えない線・仕組み・入れる時の確かめ方・第2段の呼びかけ

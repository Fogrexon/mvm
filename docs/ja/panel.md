# mvm パネル

日本語 | [English](../panel.md) | [简体中文](../zh-CN/panel.md)

`mvm` 向けの、シングルページでダークテーマの「ミッションコントロール」型 Web UI です。標準ライブラリのみの小さな Python プロセスが配信し、そのプロセスが REST API をプロキシして、**ベアラートークンをサーバー側で挿入**します。ブラウザがトークンを受け取ることはありません。

```
browser ──HTTP──▶ mvm/panel.py (127.0.0.1:8790, root)
                     ├── static  → web/   (index.html, css/, js/, favicon.svg)
                     ├── /healthz → "ok"
                     └── /api/*  → http://127.0.0.1:8787/v1/*  + Authorization: Bearer ***
```

## ファイル

| パス | 目的 |
| --- | --- |
| `mvm/panel.py` | 静的ファイルサーバー + トークンを挿入する API プロキシ（標準ライブラリのみ） |
| `web/index.html` | SPA シェル、ナビゲーション、インラインのアイコンスプライト |
| `web/css/base.css` | トークン、背景レイヤー、トップバー、フッター、レイアウト |
| `web/css/components.css` | グラス調のパネル、ボタン、チップ、リング、トースト、モーダル、フィールド |
| `web/css/views.css` | 概要 / インスタンス / ボリューム / 作成のレイアウトとブレークポイント |
| `web/js/app.js` | ハッシュルーター、ポーリングループ、クローム（ステータス、同期） |
| `web/js/api.js` | 同一オリジンの fetch クライアント（`<base>/api/...`） |
| `web/js/store.js` | 共有状態と更新フック |
| `web/js/ui.js` | DOM ヘルパー、トースト、モーダル、フォーカストラップ、クリップボード |
| `web/js/format.js` | バイト/パーセント/時刻の整形、リングと数値のトゥイーン |
| `web/js/bg.js` | キャンバスの星空（非表示時やモーション低減時は一時停止） |
| `web/js/views/*.js` | 概要、インスタンス、ボリューム、作成 |
| `packaging/mvm-panel.service` | systemd ユニット（root、ループバック、ハードニング済み） |
| `tests/panel_smoke.sh` | 稼働中のパネルに対するエンドツーエンドのスモークテスト |

ビルド手順、npm、CDN、Web フォントはありません。ブラウザが読み込むものはすべて `web/` から配信されます。

## セキュリティモデル

API トークンは `/etc/mvm/token`（モード `0600`、root）にあります。`mvm-api.service` はすべてのリクエストでこれを要求します。パネルは、このファイルを読み取れるよう root で動作し、プロキシするすべての呼び出しにトークンを付与します:

* **ブラウザには送信されません。** どのルート、ヘッダー、エラーメッセージ、ログ行にもトークンは含まれません。`/api/*` のレスポンスは、API 自身の JSON がそのまま返されます。
* **リクエストごとに読み取り、stat のシグネチャでキャッシュします。** `/etc/mvm/token` をローテーションすると（API もリクエストごとに再読み込みします）、パネルを再起動しなくても次のプロキシ呼び出しで反映されます。
* **同一オリジンのみ。** ホストがリクエストの `Host` と一致しない `Origin` ヘッダーを持つ `/api/*` リクエストは、`403` で拒否されます。これにより、無関係な Web サイトが「単純な」クロスオリジンの POST でパネルを操作することを防ぎます。
* **書き込みは JSON でなければなりません。** `/api/*` への `POST`/`PUT`/`PATCH` には `Content-Type: application/json` が必要です（そうでなければ `415`）。これにより、クロスオリジンの書き込みでは CORS プリフライトが必要になりますが、パネルはそれに応答しません。
* **デフォルトはループバック。** `127.0.0.1:8790` にバインドします。systemd ユニットでは、さらに `ProtectSystem=strict`、`ProtectHome=yes`、`NoNewPrivileges=yes` を使用します。
* **トークンはログに記録されません。** 起動時にはパスのみがログに記録され、リクエストログにはメソッド、パス、ステータス、所要時間が含まれます。

これで**得られないもの**: パネルにはユーザーアカウントもセッションもありません。待ち受けアドレスへの TCP 接続を開けるものなら誰でも mvm を操作できます。ループバックに留め、リモートアクセスが必要な場合は、認証付きのリバースプロキシ（例: そのリバースプロキシ）を前段に置いてください。UI はプレフィックスに対応しています（後述）。また、プロキシ自身の認証を前段に置いてください。

パストラバーサルは、各リクエストを `web/` 配下で解決し、その外側を拒否することで防いでいます。ディレクトリ一覧は無効で、存在しないアセットには JSON の 404 が返されます。

## HTTP の公開面

| ルート | 動作 |
| --- | --- |
| `GET /` | `web/index.html`（`no-cache`、CSP、`nosniff`） |
| `GET /<asset>` | `web/` の静的ファイル、`ETag` + `Cache-Control: public, max-age=300` |
| `GET /healthz` | `ok`（プレーンテキスト、`no-store`）— 死活監視プローブ |
| `* /api/<path>` | ベアラートークンを付加して `<upstream>/v1/<path>` にプロキシ。レスポンスは `no-store` |

上流のステータスコードと JSON のエラーボディはそのまま渡されます。API に到達できない場合は `502 {"error": "mvm API is unreachable"}` になります。リクエストボディは 1 MiB が上限です。`POST`/`DELETE` には 300 秒の予算（コンテナのライフサイクル）、読み取りには 60 秒が与えられます。

### UI が使う API エンドポイント

`GET /v1/health`、`/v1/nodes`、`/v1/gpus`、`/v1/instances`、
`/v1/volumes`、`/v1/volumes/{name}`、`/v1/operations?limit=N`、`/v1/profiles`、
`POST /v1/instances`（`dry_run` 付き）、`POST
/v1/instances/{name}/start|stop|restart`、`DELETE /v1/instances/{name}`、
`POST /v1/volumes`、`POST /v1/volumes/adopt`、`POST
/v1/volumes/{name}/attach|detach`。

## 実行

### systemd（通常）

```sh
sudo install -m 0644 packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
sudo systemctl daemon-reload
sudo systemctl enable --now mvm-panel
systemctl status mvm-panel --no-pager
```

このユニットは、パッケージが `/opt/mvm` にあることを前提とし、次のコマンドを起動します:

```
/usr/bin/python3 -u /opt/mvm/mvm/panel.py --host 127.0.0.1 --port 8790
```

### 手動

```sh
sudo python3 mvm/panel.py --port 8790
# or, from the deployed tree:
sudo python3 /opt/mvm/mvm/panel.py
```

### 設定

| フラグ | 環境変数 | デフォルト |
| --- | --- | --- |
| `--host` | `MVM_PANEL_HOST` | `127.0.0.1` |
| `--port` | `MVM_PANEL_PORT` | `8790` |
| `--root` | `MVM_PANEL_ROOT` | パッケージの隣の `web/` |
| `--token-file` | `MVM_PANEL_TOKEN_FILE` | `/etc/mvm/token` |
| `--upstream` | `MVM_API_URL` | `http://127.0.0.1:8787` |
| `--prefix` | `MVM_PANEL_PREFIX` | なし |
| `--no-access-log` | — | アクセスログは有効 |

`--prefix /panel` を指定すると、サーバーはルーティングの前に `/panel` を取り除き（`/panel` → `/panel/` へリダイレクトもします）、UI 全体をパスのプレフィックスの下に置けます。フロントエンドはアセットを相対パスで解決し、API のルートを `document.baseURI` から導出するため、再ビルドは不要です。`/healthz` は、プレフィックスに関係なくルートに残ります。

## UI

* **概要** — フリート全体のメトリクス（稼働中/全体のインスタンス数、クラスターのゲスト、GPU リース、ボリュームのアタッチメント）、ノードごとのカード（CPU / RAM / rootfs のアニメーションするリングとストレージバー）、GPU ファブリックの一覧（空き対リース済み + モード）、そしてライブの操作フィード。
* **インスタンス** — mvm が所有するコンテナごとに 1 枚のカード: 動的に脈動する状態ピル、プロファイル、ノード/vmid、コア/メモリ/ディスク、ボリュームのマウント、GPU。カードごとの start / stop / restart / destroy（destroy では名前の入力が必要）と、コピーボタン付きで `mvm enter <name>` を表示する「shell」アクション。状態とフリーテキストで絞り込めます。
* **ボリューム** — ラック表示: 各ブレードにホストのパス、ノード、`shared` バッジ、およびそのアタッチメント（複数の場合もあります）がインラインで表示されます。アタッチ（インスタンス + マウントパス、デフォルトは `/workspace`、オプションで shared）、デタッチ、既存ディレクトリの取り込み、ボリュームの作成ができ、ブレードを展開すると、遅延取得されたディスク使用量 / ファイルシステムの数値を表示します。
* **作成** — リソースのライブプレビュー付きプロファイルピッカー、オプションの GPU リース、マウントごとのパスを指定できるオプションのボリュームマウント、詳細な上書き（テンプレート、コア、メモリ、IP、タグ、onboot）。さらに、何かが実行される前に、API が行う正確な配置/vmid/`pct create` の計画を表示する**ドライラン**があります。

ポーリング: アクティブなビューごとに 1 つの間隔（約 2.5 秒）。エンドポイントは `every` 乗数を宣言するため、Proxmox を利用する呼び出し（nodes、gpus）は 2〜4 ティックごとに実行されます。重なったティックはスキップされ、タブが非表示の間は間隔が停止し、DOM はキー付きで調整されるため、更新してもフォーカス/スクロール/アニメーションが維持されます。数値とリングはトゥイーンし、`prefers-reduced-motion` ではアニメーションと星空が無効になります。

「インスタンスなし」「ボリュームなし」「GPU なし」の空状態が用意されています。失敗時にはブロックしないトースト（スロットリング付き）が表示され、ヘッダーのステータスチップが *degraded* / *offline* に変わります。ページは約 360 px までレスポンシブで、アイコンのみのコントロールにはすべて `aria-label` があり、ダイアログはフォーカスをトラップして Escape で閉じ、インラインのイベントハンドラーはどこにもありません。

## デプロイに関する注意（deploy.sh）

`deploy.sh` はリリーススクリプトで、現在は `mvm/*.py`、CLI、`mvm-api.service` をインストールします。パネルを `/opt/mvm` から実行するには、次も必要です:

```sh
install -d -m 0755 /opt/mvm/web
cp -a "$HERE"/web/. /opt/mvm/web/
install -d -m 0755 /opt/mvm/docs
install -m 0644 "$HERE"/docs/panel.md /opt/mvm/docs/panel.md
install -m 0644 "$HERE"/packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
# and, with --restart or a separate step:
systemctl daemon-reload && systemctl enable --now mvm-panel
```

`mvm/*.py` は、既存のグロブによってすでに `panel.py` を含んでいます。

## 制限事項

* 独自の認証はありません（上記を参照）。このポートは root と同等として扱ってください。
* API のエージェントではありません。UI が要求したものを転送するだけです。SSE/ストリーミングはなく、更新はポーリングで行われます。
* destroy は `?force` なしで `DELETE /v1/instances/{name}` を使用するため、ディレクトリにデータがあるコンテナはパージを拒否する場合があります。これは意図的な動作です。
* ボリュームのアタッチ/デタッチはコンテナを再起動することがあります（API が判断します）。コンテナが操作の途中である場合、UI は API のエラーを表示します。
* 「Shared」ボリュームは、mvm の設定でボリュームバックエンドが共有であると宣言されている場合にのみ動作します。そうでない場合、API は 2 つ目のアタッチメントを拒否し、UI はそのメッセージを表示します。
* 作成フォームのテンプレート/コア/メモリのフィールドはパススルーの上書きです。プロファイルは依然として API が必須としています。

## トラブルシューティング

```sh
curl -s http://127.0.0.1:8790/healthz                  # ok
curl -s http://127.0.0.1:8790/api/health | head -c 200 # API health through the proxy
journalctl -u mvm-panel -n 50 --no-pager               # panel log (never contains the token)
systemctl status mvm-api mvm-panel --no-pager
```

* `503 API token is not available/readable` — パネルが `/etc/mvm/token` を読み取れません。root で実行するか、`--token-file` で読み取り可能なトークンファイルを指定して実行する必要があります。
* `502 mvm API is unreachable` — `mvm-api.service` と `--upstream` を確認してください。
* 200 の HTML レスポンスなのに空白のページが表示される — ブラウザのコンソールを確認してください。アセットは `index.html` の隣の `/css` と `/js` から配信されます。

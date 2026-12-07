# REST API

日本語 | [English](../rest-api.md) | [简体中文](../zh-CN/rest-api.md)

`mvm-api.service` は、`mvm api serve` を root として `127.0.0.1:8787` とオペレーターソケット `/run/mvm/mvm.sock` で実行します。TCP 経由では、すべてのエンドポイントに `Authorization: Bearer <token>` が必要です。ソケット経由では、呼び出し元の uid が認証情報になります（[アクセスモデル](access.md)を参照）。
レスポンスは JSON です。エラーは 200 以外のステータスと `{"error": "..."}` で返されます。

| メソッド | パス | 目的 |
| --- | --- | --- |
| GET | `/v1/health` | サービス、ノード、PVE への到達性、DB の件数 |
| GET | `/v1/nodes` | ノードごとの容量、ゲスト、GPU、ストレージ（同一の Proxmox ストレージには `aliases` が付きます）、配置フラグ |
| GET | `/v1/gpus` | GPU のインベントリ（ノードごと）とリース、VRAM の容量 / 予約 / 実使用量（`?usage=0` でプローブを省略） |
| GET | `/v1/profiles` | リソースプロファイル |
| POST | `/v1/exec` | 任意のゲストで exec（`{"guest":"301","command":["hostname"]}`） |
| POST | `/v1/logs` | ゲストのジャーナル（`{"guest":"301","lines":200}`） |
| POST | `/v1/console` | 対話型コンソール - **Unix ソケット専用**（端末の fd を `SCM_RIGHTS` で受け渡し） |
| POST | `/v1/instances/{name}/agent` | ゲスト内 CLI を（再）インストール |
| POST | `/v1/instances/{name}/gpu-mode` | GPU リースモードを切り替え（`{"mode":"shared"}`） |
| POST | `/v1/instances/{name}/gpu-mem` | VRAM の予約を設定（`{"mem":"6G"}`、`0` で解除） |
| POST | `/v1/instances/{name}/gpu` | 停止中のインスタンスに GPU をアタッチ（`{"gpu":"nvidia-gpu0","mode":"shared","mem":"6G"}`、すべて省略可） |
| DELETE | `/v1/instances/{name}/gpu` | 停止中のインスタンスから GPU をデタッチ |
| POST | `/v1/tokens` | トークンを発行（`"install": true` で稼働中のゲストに書き込み） |
| GET | `/v1/operators` | オペレーターソケットを使用できるユーザー |
| POST | `/v1/operators` | オペレーターを追加（`{"user": "alice"}`） |
| DELETE | `/v1/operators/{user}` | オペレーターを削除 |
| POST | `/v1/instances` | 作成（`dry_run` に対応。レスポンスにノードを含む） |
| GET | `/v1/instances` | 所有しているインスタンスの一覧（ノードを含む） |
| GET | `/v1/instances/{name}` | 詳細表示（DB + 実際の設定 + ノード） |
| DELETE | `/v1/instances/{name}` | 破棄（`?dry_run=true`、`?force=true`） |
| POST | `/v1/instances/{name}/start` | 起動 |
| POST | `/v1/instances/{name}/stop` | 停止 |
| POST | `/v1/instances/{name}/restart` | 再起動 |
| POST | `/v1/instances/{name}/exec` | 管理対象インスタンスで exec |
| POST | `/v1/volumes` | ボリュームを作成 |
| GET | `/v1/volumes` | ボリュームの一覧 |
| GET | `/v1/volumes/{name}` | ボリュームの詳細表示（ソース、使用量、アタッチメント） |
| DELETE | `/v1/volumes/{name}` | 削除（`?force=true`、`?keep_directory=true`） |
| POST | `/v1/volumes/{name}/attach` | アタッチ（`instance`、省略可能な `mount_path`、`no_restart`） |
| POST | `/v1/volumes/{name}/detach` | デタッチ（`instance` は省略可、`no_restart`） |
| GET | `/v1/templates` | キャッシュ内のビルド済みテンプレート（name/path/size_bytes） |
| POST | `/v1/templates/build` | ビルトインをベイク（`{"name":...,"source":{"kind":"builtin","template":"desktop-light"}}`。オペレーター、または `templates` アクション） |
| GET | `/v1/names` | インスタンス名 -> アドレス（`/etc/hosts` ブロック） |
| POST | `/v1/names/sync` | ブロックを書き換え（特定のゲストだけなら `{"name": "..."}`） |
| GET | `/v1/exposures` | 公開ポート |
| POST | `/v1/exposures` | 公開（`{"name","instance","guest_port","bind","listen_port"?}`。オペレーター専用） |
| DELETE | `/v1/exposures/{name}` | 公開を停止 |
| POST | `/v1/reconcile` | ドリフトレポート（修正するには `{"fix": true}`）。後続のアクションが失敗した場合、レスポンスに `ok` と `errors` が加わります |
| GET | `/v1/operations?limit=N` | 操作ログ |

2 つの exec ルート（`/v1/exec` と `/v1/instances/{name}/exec`）は、どちらも追加的なフィールドを 1 つ受け付けます。`stdin_b64` は、ゲストコマンドの stdin に渡す、base64 エンコードされたバイト列です。これを省略した場合、リクエスト、レスポンス、動作は 0.7.1 と同一です。不正な base64 には `400` が返されます。バイト列は呼び出し前にメモリ上にバッファリングされ、そのまま `pct exec` に渡されます。

`api.max_stdin_bytes`（デフォルトは `8388608`）は、**これら 2 つの exec ルートに限り**、**デコード後の stdin ペイロード**の上限を定めます。HTTP ボディの許容量は内部でこの値から導出され（`ceil(limit * 4/3)` に小さな JSON 用の余裕を加えたもの）、設定した数値は常にペイロードのバイト数を意味します。汎用の `api.max_body_bytes`（デフォルトは `1048576`）は、他のすべてのルートで変わりません。exec の stdout/stderr は、0.8.0 ではテキストのレスポンスのままです。`--stdin` を使う場合、バイナリの stdout は置換文字でデコードされ、保証されません。バイト単位で正確な双方向転送は 0.8.1 の `mvm cp` で提供されます。それまでは、ファイルをゲストに送る方法として `contrib/push2pod` が引き続き使えます。

例（`mvm` グループのメンバーとして、トークンなし）:

```sh
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/auth/whoami
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/instances
```

TCP 経由で管理者トークンを使う場合:

```sh
TOKEN=$(sudo cat /etc/mvm/token)
H="Authorization: Bearer $TOKEN"

curl -s -H "$H" http://127.0.0.1:8787/v1/health | python3 -m json.tool
curl -s -H "$H" http://127.0.0.1:8787/v1/nodes

curl -s -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"guest":"301","command":["hostname"]}' \
  http://127.0.0.1:8787/v1/exec

curl -s -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"name":"dev1","profile":"standard"}' \
  http://127.0.0.1:8787/v1/instances
```

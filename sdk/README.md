# mvm SDK（Python / Node.js）

`mvm` の REST API（`/v1/*`）を叩く、依存ゼロのクライアントライブラリ。CLI に依存せず、同じ HTTP 契約を別クライアントとして実装する。

| SDK | パッケージ名 | 依存 | 最低バージョン |
| --- | --- | --- | --- |
| Python | `mvm-client` | 標準ライブラリのみ（`urllib` / `http.client` / `socket` / `json`） | 3.11 |
| Node | `@fogrexon/mvm-client` | 組込み `fetch` / `node:http` のみ | 20 |

配布は当面 git 直参照（PyPI / npm は API 1.0 以降）。

```
pip install "git+https://github.com/Fogrexon/mvm.git@v4.0.0#subdirectory=sdk/python"
npm i github:Fogrexon/mvm#sdk/node
```

## 接続方式

2 方式を同じ表面で扱う（一度に 1 つだけ指定）。

```python
MvmClient(base_url="http://192.168.11.9:8787", token=os.environ["MVM_TOKEN"])
MvmClient(socket="/run/mvm/mvm.sock")            # トークン不要・peer uid 認証
```

Node は `base_url` / `socket`（camelCase の `baseUrl` も可）。JS のコンストラクタは待てないため、生成時の health チェックは `await client.ready` で完了を待つ（`check: false` でスキップ）。

## Python の例

```python
import os
from mvm_client import MvmClient, MvmError, VolumeAttachment

mvm = MvmClient(base_url="http://192.168.11.9:8787",
                token=os.environ["MVM_TOKEN"], timeout=30)
print(mvm.api_version)                                  # 生成時に /v1/health を 1 回
print([i.name for i in mvm.instances.list()])
mvm.volumes.create("data")
inst = mvm.instances.create("dsh-test", "lightweight",
                            volumes=[VolumeAttachment(name="data", path="/workspace")])
mvm.instances.start(inst.name)
res = mvm.instances.exec(inst.name, ["md5sum"], stdin=b"\x00\x01\x02")
print(res.stdout, res.returncode)
mvm.instances.destroy(inst.name)
```

## Node の例

```js
import { MvmClient, MvmError } from '@fogrexon/mvm-client';

const mvm = new MvmClient({
  base_url: 'http://192.168.11.9:8787',
  token: process.env.MVM_TOKEN, timeout: 30,
});
await mvm.ready;                            // 生成時の health チェックの完了待ち
console.log(mvm.apiVersion);
console.log((await mvm.instances.list()).map((i) => i.name));
await mvm.volumes.create('data');
const inst = await mvm.instances.create('dsh-test', 'lightweight',
  { volumes: [{ name: 'data', path: '/workspace' }] });
await mvm.instances.start(inst.name);
const res = await mvm.instances.exec(inst.name, ['md5sum'],
  { stdin: Buffer.from([0, 1, 2]) });
console.log(res.stdout, res.returncode);
await mvm.instances.destroy(inst.name);
```

## 約束

- **未知フィールドは保持する**: 各モデルは `extra` に未認識のキーを残す。API がフィールドを足しても SDK は壊れない。
- **バイナリ stdout**: API は `stdout` を JSON 文字列で返すため現在はロスy。`stdout_b64` が将来追加されれば `stdout_bytes` / `stdoutBytes` が正確なバイトを返す。
- **エラー**: 失敗はすべて `MvmError(status, code, message, payload)` に正規化。ネットワーク断・タイムアウトは `MvmTransportError(status=0)`。API が古ければ `MvmVersionError`（`min_api_version` 指定時、`check=False` で抑止可）。
- **リトライ**: `GET` と `start` / `stop` は冪等なので既定で最大 3 回（指数バックオフ）。接続エラーとタイムアウトに加え、5xx 応答もリトライする。`restart` / `exec` / `create` / `destroy` は既定でリトライしない（`restart` はタイムアウト後に再送すると二重に再起動するため）。`retry=` で上書き可。
- **名前は URL エンコードされる**: インスタンス名・ボリューム名などはパスの 1 セグメントとして送られる。`?` や `#` を含む名前がクエリを書き換えることはない。
- **フィールド名**: モデルの `Instance.gpu` / `created`、`Operation.time` / `status`、`Exposure.address`、`Volume.host_path` / `instances` は API の `gpu_id` / `created_at`、`ts` / `result`、`listen_address`、`path` / `attached_to` から埋まる（元のキーも `extra` に残る）。`instances.get()` は API の `{"instance": {...}, ...}` を平らにして返す。
- **`size_hint` は持たない**: 0.8.0 で API から削除済み。ボリューム作成・adopt に渡さない。
- **`stdin_b64` は加算的**: 0.8.0 で追加。`exec(..., stdin=b"...")` が自動で base64 化する。省略時は 0.7.1 と同一挙動。
- **operator socket 専用**: `console()` は HTTP では使えない（terminal fd 受け渡しのため socket 専用）。SDK から呼ぶと `MvmUnsupportedError` / `MvmUnsupportedError` が即座に返る。
- **operators**: `operators.list/add/remove`（admin トークンか socket）。`console` と違い HTTP でも使える。
- **templates**: `templates.list()` / `templates.build(template, name?)`（要 `templates` action）。bake は長いので既定タイムアウト 3600 秒、 per-call `timeout` で上書き可。
- **削除済み**: `guests`・`prune`・`providers`・`sessions`・`update`・`cpu` のラッパーは無い。routes.json に無いルートは SDK にも無い。
- **tokens.issue(..., install=True)**: 発行と同時に稼働中ゲストへ書き込む（要 `install` 対応 API）。

## 契約が変わったらどうするか

契約の単一情報源は `sdk/contract/routes.json`（生成物）で、正本は `mvm/api.py` のルート表。

1. `mvmコア` が `mvm/api.py` を変更する。破壊的変更（フィールド削除・意味変更）は 0.x でも事前に周知する。
2. `python3 scripts/gen-contract.py` で `routes.json` を再生成し、差分を PR 本文に書く。
3. 両 SDK に必要な resource メソッドを追加する（routes.json に無いルートは SDK にも無い）。
4. `sdk/contract/conformance/*.json` にケースを足す（要求と期待値だけを書き、言語固有のコードは書かない）。両 SDK のランナーが同じファイルを読む。
5. `tests/sdk_smoke.sh` を走らせる。`gen-contract.py --check` が古い `routes.json` を検出して失敗させる。CI から毎回実行される。

実 API に対する疎通確認では、読み取り系だけを使う。Pod を作る検証は同一ターン内で destroy すること。

## テスト

```
sh tests/sdk_smoke.sh
```

`tests/sdk_smoke.sh` は本物の `mvm.api.Api` ハンドラを in-process で起動し（Proxmox 側のオブジェクトだけスタブ）、両 SDK に同じ conformance ファイルを流す。モックサーバは使わない。Node が無い環境では Node 側を「skipped」と明示して通す。

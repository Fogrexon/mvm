# dsh ネイティブツールの mvm コンテナ・アタッチ：設計（2026-12-04）

`remote-harness-direction.md`・`harness-shell-decision.md` の後継。
前提の計測が変わったため、永続パイプ案（shell-decision）を置き換える。

## 目的

dsh のネイティブ実行・ファイルツール（`tool-bash`・`tool-fs`・`tool-fs-search`）が、
ツール改造なしに mvm 管理コンテナを直接操作できるようにする。

- bot ごとにアタッチ先コンテナを選べる。
- **複数 bot が同じコンテナを操作してよい**（多対1）。
- **アタッチ先を持たない bot もいる**。その bot は従来どおり dsh コンテナ内（ローカル）で作業する。

## 計測で分かったこと（前提の訂正）

| 経路 | 1回あたり |
|---|---|
| `pct exec <vmid> -- true` | 約 360 ms（Perl + PVE モジュール起動） |
| `lxc-attach -n <vmid> -- true` | 約 10 ms |
| `mvm exec`（3.0.0、pct 経由） | 約 470 ms |
| `mvm exec`（lxc-attach 化後） | 約 120 ms（大半が CLI の Python 起動） |
| dsh コンテナ → mvm-api 生 HTTP 往復 | 約 13 ms |

0.69 秒の主犯は「fork」ではなく `pct` の起動だった。`pve.guest_exec_argv()` で `lxc-attach` を直接呼ぶ形に変更済み
（`pct exec` と同じ semantics：config 存在・起動確認、`--keep-env`、`SSL_CERT_FILE/DIR` 除去）。
→ 永続 bash パイプのような仕組みは不要。1操作＝1回の lxc-attach で十分速い。

## dsh 側：seam 実装の差し替え

dsh のツールは抽象 seam 経由でしか外界に触れない。

- `ctx.fs`（`@deepseek-ai/dsh-fs` の `FileSystem`）：stat/lstat/readText/streamText/readBytes/readByteRange/
  listDir/writeText(FsWriteIntent)/editText/patchText/deleteFile/moveFile、FsVersion によるバージョン保護
- `ctx.subprocess`（`@deepseek-ai/dsh-subprocess` の `SubprocessRuntime`）：spawn（stdin/stdout/stderr ストリーム・terminate）、
  spawnTerminal（PTY）、resolveExecutable、terminalEnvironment

新規プラグイン：`dsh-fs-mvm`・`dsh-subprocess-mvm`。

### ルーティング（多対1・未アタッチ対応）

プラグインは「ローカル実装を包むルータ」として作る。

```
ctx.fs.readText(target)
  └─ セッション/bot のアタッチ先を引く
       ├─ なし        → 包んでいる fs-local にそのまま委譲（未アタッチ bot）
       └─ dsh-paper   → mvm-api の fs エンドポイントへ
```

- アタッチ情報は bot（セッション）単位の設定。同じコンテナ名を複数 bot が指してよい。
- 同一コンテナへの同時編集は `FsWriteIntent.replaceIfVersion` / `editText` の version 照合で衝突検知する
  （FsVersion = inode + mtime_ns + size。不一致は `FS_STALE_VERSION`）。ロックは取らない。
- bot ごとに seam を別インスタンス化できるか（cordis のコンテキスト分割）は**未確認**。
  できなければ上記ルータ方式（単一インスタンスがセッションごとに振り分け）で成立するので、ルータ方式を基本とする。

## mvm 側

### 1. 通信路：ゲスト専用 UNIX ソケット

- mvm-api がゲストごとに `/var/lib/mvm/guest-sockets/<name>/api.sock` を listen。
- そのディレクトリをゲストの `/var/lib/mvm-api` に bind mount（`mpN`）。ゲストからは `/var/lib/mvm-api/api.sock`。
  （`/run` 配下は不可：ゲストの init が後から tmpfs を被せて隠す）
- 呼び出し元ゲストは「どのソケットに来たか」で確定する。トークンを盗まれても別ゲストから使えない。
- ネットワーク（ブリッジ TCP）の公開が不要になる。既存 TCP は移行期間中は併存。
- PVE は稼働中コンテナへの bind mount をホットプラグできる（マウント先ディレクトリを先に作れば再起動不要。dsh で確認済み）。

### 2. 認可：ソケット（ゲスト）× トークン（bot）

- ソケットでゲスト、トークンで bot を識別する。同じゲスト内で同じ uid の bot 同士は同じ信頼範囲とみなす。
- bot のトークンは「アタッチ先コンテナ群」にだけ `exec`／fs を許す。未アタッチ bot にはトークン不要。
- 新ルートは `tokens.py classify()` に必ず分類（未分類は 403 に倒れる既存設計のまま）。

### 3. ストリーミング exec

`SubprocessRuntime.spawn` は stdin/stdout/stderr のストリームと terminate を要する。現行の `/v1/exec`（バッファ一括）では実装不可。

- `POST /v1/instances/<name>/spawn`（HTTP Upgrade、多重化フレーム：stdin/stdout/stderr/signal/exit）
- PTY 版（spawnTerminal 用）は resize フレームを追加
- 実体は `lxc-attach -n <vmid> --keep-env -- ...`。切断時はプロセスグループごと kill

### 4. fs エンドポイント

`POST /v1/instances/<name>/fs`（body の `op`：stat/lstat/read/readBytes/list/write/edit/delete/move/mkdir/user）。

- 当初案（ゲスト内で python ヘルパーを lxc-attach）は不採用：軽量テンプレに python3 が無い（dsh-paper で確認）。
- ホスト root から `/proc/<pid>/root` へ直接書く案も不採用：非特権コンテナではホスト uid 0 に対応付けが無く、作成が `EOVERFLOW` になる。
- **採用：コンテナごとの常駐ワーカー**。ホスト側 python がコンテナの user+mount 名前空間に setns し、
  chroot してコンテナ root として動く（参加 0.1ms）。API とはパイプで JSON をやり取り。
  所有者・権限・パス解決がゲスト自身と同一。コンテナごとに直列なので、版照合とその後の書き込みが原子的。
  init pid が変われば（再起動）作り直し、10 分無使用で終了。
- パス解決は `openat2(RESOLVE_IN_ROOT)` も併用（`..`・絶対 symlink がゲスト外に出ない）。
- 実測（dsh-paper、HTTP 込み）：read 中央値 1.9ms、spawn 往復 21〜28ms。

## 実装状況（2026-12-04）

- `mvm/attach.py`：GuestFs・ワーカー・SpawnSession（フレーム：stdin/EOF/signal/resize ↔ started/stdout/stderr/exit）・GuestSockets
- `mvm/api.py`：`/fs`、`/spawn`（`Connection: Upgrade` / `Upgrade: mvm-stream`）、`/v1/guest-sockets`、
  `/v1/instances/<name>/guest-socket`（POST/DELETE、オペレータ専用）、`authenticate()` 分離とゲストソケット識別規則
- `mvm/tokens.py`：`/fs`・`/spawn` は `exec`（＝`exec_targets` がアタッチ権限）、guest-socket はエージェント不可
- `mvm/cli.py`：`mvm guest-socket ls|enable [--restart]|disable`
- テスト：`tests/attach_smoke.sh`（53 項目）、実コンテナ統合テストは全項目通過

### dsh 側プラグイン `dsh-mvm-attach`（dsh コンテナ `~/dsh-plugins/dsh-mvm-attach`、web プロファイルに導入済み）

- `cordis.patch.yml`：`fs-sandbox`・`subprocess`・`bash-sandbox`・`working-directory` の行を無効化し、
  それぞれを継承したサブクラス行を挿入（行の改名はパッチで不可のため）。未アタッチなら全メソッドが親実装へ素通し
- ルーティング：`ctx.agents.currentInitiator().id`（＝Session id）→ `rt.selfOf` / `rt.taskOwners` → Bot id →
  `~/.dsh/mvm-attach.json`（Bot id → instance/cwd/user/home/shell）。ファイルは mtime で再読込するので手編集も即反映
- `lib/fs.js`：target を `mvm://<instance><path>` で表現。版ガード・createIfAbsent→FS_NOT_OBSERVED・CRLF 保持・
  edit/patch はクライアント側で適用して `replaceIfVersion` で書き戻す（他 Bot との競合は FS_STALE_VERSION）
- `lib/subprocess.js` + `bin/mvm-bridge.py`：ローカル runtime が「ブリッジ」を起動し、ブリッジが `/spawn` を中継
  （stdio・シグナル・PTY resize・終了コード）。締切・出力上限・kill エスカレーションは dsh 既存実装がそのまま効く。
  検索ツールが絶対パスで起動する ripgrep は static バイナリなので初回に `/usr/local/lib/mvm/bin/rg` へ転送
- `lib/shell.js`：アタッチ時は host サンドボックス（bwrap 等）を使わず素の bash を subprocess 経由で実行
- `lib/working-directory.js`：アタッチ中はコンテナ側 cwd を Session ごとに保持、プロンプトに「コンテナ X 内で動作中」を追記
- ツール：`container_status`（全 Bot）、`container_attach(bot, instance, cwd?, user?)`・`container_detach(bot)`（Main Bot のみ）。
  アタッチ時に mvm 経由でユーザー・ディレクトリを検証
- UI 表示：ブラウザ側 `client.js` が `/api/mvm-attach/attachments`（Connection 認証付き、オーナーのみ）を 5 秒ごとに読み、
  Bot レール行・細いレール・会話ピルに `data-mvm-attach` 属性を付けて CSS `::after` でコンテナ名を表示（ds-bot 本体は無改変）。
  テスト用 HTML（`test/client-fixture.html`）をヘッドレス Chromium で描画して確認済み
- テスト用コンテナ：`dsh-attach-test`（vmid 351、lightweight、dsh の子。検証専用）
- 権限は mvm 側：dsh のトークン（`/etc/mvm/agent-token`）が exec できるコンテナだけアタッチ可能
  （dsh が作った子、または `exec_targets` で付与）
- テスト：`test/attach.test.mjs`（`MVM_ATTACH_TEST_INSTANCE` で使い捨てコンテナを明示指定。初回は dsh-paper で実施し 10 項目通過、残骸は削除済み）。本番 dsh-web 起動ログで 4 seam の差し替えを確認済み

## 進め方

1. ✅ lxc-attach 化（3.0.0 にバックポートしてデプロイ済み、2026-12-04）
2. ✅ mvm：ゲストソケット、ストリーミング exec、fs エンドポイント、classify（3.1.0 と共にデプロイ済み、dsh に mp1 でソケット付与済み、2026-12-04）
3. ✅ dsh：`dsh-mvm-attach`（4 seam 差し替え＋ルーティング）、実機テスト通過、本番 dsh-web に導入（2026-12-04）
4. ✅ bot ごとのアタッチ：Main Bot のツール（container_attach/detach/status）＋手編集可能な `~/.dsh/mvm-attach.json`
5. ✅ 実 Bot での通しテスト（2026-12-04）：諸葛孔明が container_attach で 接続試験 を dsh-attach-test にアタッチ。UI にバッジ表示を確認。以降 mvm-api ログで dsh からの fs 約 120 件（2〜5ms）・spawn 5 件（約 40ms）を確認

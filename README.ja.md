# mvm — マネージド仮想環境コントロールプレーン

日本語 | [English](README.md) | [简体中文](README.zh-CN.md)

`mvm`（v4.0.0）は、Proxmox VE クラスター全体の非特権 LXC コンテナを管理します。

**インスタンス**とは、mvm が所有し追跡している LXC コンテナのことです。コマンドではインスタンスを直接名前で指定します。`mvm exec`、`mvm enter`、`mvm logs` は、mvm が管理するインスタンスに解決される場合、VMID も受け付けます。mvm が所有していないコンテナは対象外です。
mvm は、ライフサイクル全体（`create / start / stop / restart / destroy`）、ノードへの配置、リソースプロファイル、永続ボリューム、GPU リース、稼働中の Proxmox の状態とのリコンシリエーション、SQLite の状態データベース、そして小さな REST API を管理します。
また、`mvm enter` / `mvm exec` により、管理対象のコンテナにキー不要で入る手段も提供します（sshd もゲストの鍵も不要です）。
ノード上では、オペレーターは Unix ソケット経由で CLI を使います。**`sudo` も、グループも、共有シークレットも不要です**（[アクセスモデル](docs/ja/access.md)）。インスタンス同士は名前で互いを見つけます（`mvm dns`、管理対象の `/etc/hosts` ブロック）。オペレーターは、自分で選んだホストアドレスにインスタンスのポートを公開できます（`mvm expose --bind`）。mvm 自身はファイアウォールや NAT のルールを一切開かないため、それがどこまで到達するかはホストネットワークの判断であり、ホストの外へ出る手段はゲートウェイインスタンスです（[ネットワークと公開](docs/ja/networking.md)）。さらに、**グラフィカルな Web パネル**（`mvm panel`、boat.dev スタイルのミッションコントロール）も同梱しています。

**目次:** [インストール](#インストール) · [アーキテクチャ](#アーキテクチャ) ·
[設定](#設定) · [使い方](#使い方) · [Web パネル](#web-パネル)

**リファレンス**（`docs/` 内）: [セキュリティ上の不変条件](docs/ja/security.md) ·
[アクセスモデル](docs/ja/access.md) · [REST API](docs/ja/rest-api.md) ·
[エージェントトークン](docs/ja/agent-tokens.md) ·
[アドレス割り当て](docs/ja/address-allocation.md) ·
[ネットワークと公開](docs/ja/networking.md) ·
[リコンシリエーション](docs/ja/reconciliation.md) ·
[運用](docs/ja/operations.md) ·
[設計原則](docs/ja/design-principles.md) ·
[ライブラリ](docs/ja/library.md) · [パネル](docs/ja/panel.md)

この README では、mvm のインストールと日常的な使い方に必要なことを扱います。上記のリファレンスドキュメントは、それぞれ 1 つの領域をより深く掘り下げています。すべてではなく、必要なものだけを読んでください。

実装は Python 3 の標準ライブラリのみで、サードパーティの依存は PyYAML だけです。Proxmox とは `pct`、`pvesm`、`pvesh` のみを通じてやり取りし、`/etc/pve`、ストレージ設定、コンテナの設定ファイルを編集することはありません。

```
/opt/mvm/
├── README.md                 this file
├── pyproject.toml            packaging (pip install)
├── deploy.sh                 installer / upgrader for a Proxmox node
├── config.example.yaml       reference config (copied to /etc/mvm/config.yaml)
├── config.yaml               symlink -> config.example.yaml (reference only)
├── packaging/                systemd units (installed to /etc/systemd/system/)
├── tests/                    smoke scripts (bash, run against a live node)
├── bin/mvm                   CLI wrapper (installed to /usr/local/bin/mvm)
├── web -> mvm/web            panel assets, kept inside the package so a
│                             `pip install` from GitHub serves them too
└── mvm/                      the Python package
    ├── __main__.py           python3 -m mvm
    ├── config.py             YAML config, node pool, token handling
    ├── db.py                 SQLite schema, node migration
    ├── pve.py                node-aware pct / pvesm / pvesh adapter
    ├── profiles.py           resource profiles
    ├── gpu.py                per-node GPU inventory + safe attach plans
    ├── volumes.py            persistent volumes, move/restart semantics
    ├── provision.py          placement, lifecycle, guest resolution
    ├── dns.py                instance names: the managed /etc/hosts block
    ├── expose.py             port publishing (host address -> instance)
    ├── reconcile.py          cluster-wide DB ↔ Proxmox drift report and --fix
    ├── api.py                REST API (TCP + operator unix socket)
    ├── panel.py              web panel server (static + token-injecting proxy)
    └── cli.py                argparse CLI (api or direct backend)
```

インストールされるパス:

| パス | 目的 |
| --- | --- |
| `/opt/mvm` | パッケージ（root 所有） |
| `/usr/local/bin/mvm` | 薄いラッパー: `PYTHONPATH=/opt/mvm python3 -m mvm` |
| `/etc/mvm/config.yaml` | 設定（`0644`。シークレットは含まない） |
| `/etc/mvm/operators` | sudo なしでソケットを使える人（`0644`） |
| `/etc/mvm/token` | 管理者のベアラートークン、`root 0600`、初回使用時に生成 |
| `/run/mvm/mvm.sock` | オペレーターソケット（`mvm-api` が作成） |
| `/etc/systemd/system/mvm-api.service` | API サービス（root、`Type=simple`、失敗時に再起動） |
| `/var/lib/mvm/mvm.db` | SQLite の状態（モード `0600`） |
| `/var/lib/mvm/volumes/` | デフォルトのボリュームルート |
| `/opt/mvm/mvm/web/` | Web パネルのアセット（ビルド手順なし、ローカルから配信、パッケージデータとして同梱。`/opt/mvm/web` がここへのリンク） |
| `/etc/systemd/system/mvm-panel.service` | パネルサービス（root、`127.0.0.1:8790`） |

## インストール

ステップごとの詳細ガイド: **[INSTALL.md](INSTALL.ja.md)**（要件、設定、ベース LXC テンプレートのビルド、最初のインスタンス、ボリューム、パネル、アップグレード、アンインストール、トラブルシューティング）。

### Proxmox ノード上（コントロールプレーン）

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

これにより、コードが `/opt/mvm` に、CLI が `/usr/local/bin/mvm` に、両方の systemd ユニットがインストールされ、初回実行時には `config.example.yaml` から `/etc/mvm/config.yaml` が作成されます。`./deploy.sh --dry-run` は何が変更されるかを表示します。再実行がアップグレードの手順です（`git pull && sudo ./deploy.sh --restart`）。

`deploy.sh` は、`sudo` 経由で実行したユーザーも**オペレーター**として記録します。そのため、次のコマンドからは **sudo なし**で `mvm` を使えます。参加するグループも、再ログインもありません（[アクセスモデル](docs/ja/access.md)を参照）。

その後、ベーステンプレートを 1 つビルドし（[INSTALL.md §4](INSTALL.ja.md#4-ベース-lxc-テンプレートのビルド必須)を参照）、`mvm create demo --profile lightweight` を実行します。

`deploy.sh` がインストールするサービス:

| ユニット | 内容 | 待ち受け先 |
| --- | --- | --- |
| `mvm-api.service` | REST API: オペレーターソケット（uid 認証）+ TCP（ベアラートークン） | `/run/mvm/mvm.sock`、`127.0.0.1:8787` |
| `mvm-panel.service` | Web パネル（トークンを挿入するプロキシ） | `127.0.0.1:8790` |

### それ以外の場所（リモートノードに対するライブラリ / CLI）

GitHub から直接 — クローンも、`/etc/mvm` も、root も不要です:

```bash
pip install "git+https://github.com/Fogrexon/mvm.git"
```

```python
import mvm

cfg = mvm.load_config()                 # ~/.config/mvm/config.yaml when /etc/mvm is absent
with mvm.Database.open(cfg["db_path"]) as db:   # ~/.local/share/mvm/mvm.db
    print(db.counts())
```

再現性が必要な場合は、リビジョンを固定してください:

```bash
pip install "git+https://github.com/Fogrexon/mvm.git@v4.0.0"
```

クラスターを実際に変更するものは、依然としてノード上で実行する必要があります（`pct`/`pvesh` をシェル経由で呼び出すため）。**[docs/library.md](docs/ja/library.md)** を参照してください。

## アーキテクチャ

2 層の信頼できる情報源があります:

* **何が存在するかについては、Proxmox が信頼できる唯一の情報源です。** ゲストはクラスター API（`pvesh get /cluster/resources --type vm`）から、ノードの容量は `pvesh get /nodes` から、ストレージは `pvesh get /nodes/{node}/storage` から読み取ります。
* **所有権とリースについては、mvm のデータベースが信頼できる唯一の情報源です。** 各 `instances` 行は配置先のノードを記録します。`destroy` は `instances` に記録されていないものを拒否します。GPU リースとボリュームのアタッチメントは SQLite にのみ存在します。

`Provisioner` は、何かに触れる前に完全な*計画*を作成します。ノードへの配置、VMID の割り当て、正確な create の argv、GPU のデバイスオプション、ボリュームのマウントポイントです。`--dry-run` はその計画を表示して、DB への書き込みも Proxmox の呼び出しも行わずに終了します。状態を変更するすべての操作は、`operations` に 1 行を追加します（アクション、対象、ノード、結果、実行された argv を含む詳細）。

### マルチノードモデル

* 配置プールは、`pvesh get /nodes` のすべてのノード（`nodes: auto`）か、明示的な `nodes:` リストです。`node: X` は単一のノードを指定します。
* **配置**では、オフラインのノード、rootfs/テンプレートのストレージを持たないノード、要求されたコア/メモリ/ディスクに収まらないノード（設定可能な予備を含む）、および（GPU の要求では）一致する GPU を持たないノードが除外されます。残った候補は、空き容量の割合によってスコアリングされ（デフォルトは `0.5*free_cpu + 0.3*free_mem + 0.2*free_disk`）、最も高いものが選ばれます。オンラインのノードがちょうど 1 つの場合は、自明にそれが選ばれます。
* **すべてのライフサイクル操作は、`node` 列にあるそのインスタンス自身のノードに振り分けられます**: start/stop/restart/exec/destroy/config、ボリュームの `mp` の変更が対象です。
* **ディスパッチ**: ローカルノード（`hostname`）では mvm は `pct` を使い、リモートノードではクラスター API を使います（`pvesh create /nodes/{node}/lxc/{vmid}/status/start`、`pvesh delete /nodes/{node}/lxc/{vmid}` など）。リモートの呼び出しは、ローカルのショートカットではなく、本物のノード単位の API 呼び出しです。
* **対話的アクセスの制限**: `pct exec`/`pct enter`/`journalctl` にはリモート API の同等物がないため、`mvm enter`、`mvm shell`、`mvm exec`、`mvm logs` は**ローカルノード**のゲストに対して動作し、リモートノードのゲストに対しては明示的なエラーで拒否します（そのノードで mvm を実行するか、ノードローカルのエージェントを追加してください）。リモートノード上の通常のライフサイクル操作は、引き続き API 経由で動作します。
* **ストレージのローカリティ**: LXC テンプレートは、対象ノードの `storage.templates` ストレージに存在する必要があります（ノードごとの `local` ストレージは共有されません）。配置はこれをノードごとに確認します。
* **GPU**: ローカルノードでは、デバイスノードを直接調べます（`stat` から major/minor を取得）。リモートノードでは、`pvesh get /nodes/{node}/hardware/pci`（ベンダー 10de/1002、ディスプレイクラス）で GPU の存在を検出し、アタッチには設定されたデバイスパスの候補を使います。PVE は、コンテナの起動時に所有ノード上で major/minor と正確な cgroup 許可リストを解決します。計画はそのことを示し（`resolved_on_node: true`）、ドライランは警告を表示します。

### 2 台目のノードを参加させる方法

新しいホストに Proxmox をインストールし、一意のホスト名を設定してから、既存のクラスターに参加させます（例: 新しいノード上で `pvecm add <existing-node-ip>`、または方向に応じて `pvecm create`/`pvecm add`）。続いて、`mvm-base.tar.zst` をそのノードの `local` テンプレートストレージにコピーし、`local-lvm`（または `storage.rootfs` が指す名前のもの）がそこに存在することを確認します。`nodes: auto` であれば mvm の設定変更は不要です。次の `pvesh get /nodes` のポーリングでそのノードがプールに現れ、配置がスコアリングを始め、そこに新しいインスタンスを作成できるようになります。既存のインスタンスには影響しません（記録されているノードに留まります）。ノードに到達できても mvm のゲストをホストさせたくない場合は、`auto` の代わりに `nodes: [pve1]` を設定してください。`mvm nodes` は、各ノードの容量、ゲスト数、GPU の利用可否、そして配置がそのノードを使うかどうかを表示します。

### データベーススキーマ

```sql
instances(name PK, vmid UNIQUE, profile, template, gpu_id, gpu_mode,
          gpu_mem_mb, created_at, state, tags, node)
volumes(name PK, path, created_at, node)
volume_attachments(volume, instance, mount_path, PRIMARY KEY(volume, instance))
gpu_leases(gpu_id, instance, mode, acquired_at, mem_mb,
           PRIMARY KEY(gpu_id, instance))
operations(id PK, ts, action, target, result, detail)
```

古いデータベースはその場でマイグレーションされます。`node` 列が追加され、既存の行は初回使用時に設定済み/唯一のノードで埋め戻され、削除された機能の列は削除されます。GPU リース ID は `<node>:<gpu-id>`（例: `pve1:nvidia-gpu0`）です。マルチノード以前のリースには、自動的にプレフィックスが付与されます。

## 設定

`/etc/mvm/config.yaml` — すべてのキーは省略可能で、デフォルト値は `mvm/config.py` にあります。インストールされるリファレンス設定に各キーが記載されています。最も重要なものは次のとおりです:

| キー | デフォルト | 意味 |
| --- | --- | --- |
| `nodes` | `auto` | 配置プール: `auto`、ノード名、またはリスト |
| `node` | — | 単一ノードのエイリアス: `node: X` は `nodes: [X]` を意味し、検出は行わない |
| `mode` | `api` | CLI のバックエンド: `api`（direct にフォールバック）または `direct` |
| `db_path` | `/var/lib/mvm/mvm.db` | SQLite の状態 |
| `token_file` | `/etc/mvm/token` | API のベアラートークン、`0600` |
| `api.host` / `api.port` | `127.0.0.1` / `8787` | API のバインドアドレス |
| `api.socket` | `/run/mvm/mvm.sock` | オペレーターソケット（`''` で無効化） |
| `api.socket_operators_file` | `/etc/mvm/operators` | 使用を許可される人（[アクセスモデル](docs/ja/access.md)） |
| `api.socket_groups` | `[]` | 省略可: これらのグループも許可する |
| `api.socket_mode` | `0666` | `0666` = リクエストごとに認可、`0660` = グループで制限 |
| `storage.rootfs` | `local-lvm` | インスタンスの rootfs 用ストレージ |
| `storage.templates` | `local` | LXC テンプレートを保持するストレージ |
| `template_cache_dir` | `/var/lib/vz/template/cache` | ビルドしたテンプレートアーカイブのホスト側ディレクトリ |
| `template` | `local:vztmpl/mvm-base.tar.zst` | デフォルトの LXC テンプレート |
| `vmid_pool.start` / `.end` | `350` / `399` | mvm が所有する VMID の割り当て範囲 |
| `instance_prefix` | `mvm-` | 管理対象ゲストを示すホスト名のプレフィックス |
| `volumes_root` | `/var/lib/mvm/volumes` | 永続ボリュームのルート |
| `volume_node` | ローカルノード | `volumes_root` を所有するノード |
| `volumes_shared` | `false` | 共有ファイルシステム上でのノード間アタッチを許可する |
| `volume_default_mount` | `/workspace` | `volume attach` のデフォルトのマウントパス |
| `placement.reserve_mem_mb` / `_disk_gb` | `512` / `2` | 空けておく余裕分 |
| `placement.weights` | 0.5/0.3/0.2 | CPU/メモリ/ディスクのスコアリング重み |
| `network.bridge` | `vmbr0` | コンテナのブリッジ |
| `network.default_ip` | `dhcp` | `--ip` のフォールバック: `dhcp`、`manual`、または CIDR |
| `gpu.mode` | `exclusive` | デフォルトのリースモード: `exclusive` または `shared` |
| `api.expose.range` | `17000-17999` | `mvm expose` のポート範囲 |
| `gpu.allow_shared` | `true` | `gpu.mode` が exclusive でも `--gpu-mode shared` を許可する |
| `gpu.require_reservation` | `false` | `--gpu-mem` のない shared リースを拒否する |
| `gpu.usage` / `gpu.usage_timeout` | `true` / `5` | インスタンスごとの VRAM を計測する（`nvidia-smi`、amdgpu fdinfo） |
| `gpu.vendors.*.vram` | 計測値 | 予約の合計が上限とできる VRAM 容量（例: `16G`） |
| `gpu.vendors.amd.memory` | `unified` | `unified`（APU: VRAM + GTT）または `vram`（ディスクリートカード） |
| `gpu.device_mode` | `0666` | コンテナ内のデバイスノードのモード |
| `gpu.vendors.*.candidates` / `globs` | — | ローカルのインベントリのソース（stat される） |

プロファイル（`profiles:`）: `lightweight` 2c/2G、`standard` 4c/8G、`heavy` 8c/24G、`gpu` 8c/24G + GPU 1 基、`xl` 16c/48G。それぞれ `cores`、`memory_mb`、`swap_mb`、`disk_gb`、`gpu`、`unprivileged`、`features`、`description` を定義し、オプションで `gpu_mem`（デフォルトの VRAM 予約、例: `6G`）を定義します。

### トークン

API の起動時（および `mvm api serve` 時）に、`/etc/mvm/token` が存在しなければ `secrets.token_hex(32)` で生成され、モード `0600` に強制されます。ローテーションするには、ファイルを削除して `mvm-api` を再起動します。ローカルのオペレーターはこれを必要としません（ソケットを使います）。これは Web パネル、TCP 経由のスクリプト、リモートの呼び出し元のためのものです。

## 使い方

`mvm` は、API の薄いラッパー（`/usr/local/bin/mvm`）です。ノード上では、オペレーターソケット経由で `mvm-api` と通信するため、root と `/etc/mvm/operators` に登録されたユーザーは、`enter`、`logs`、`token issue --install` を含むすべてのコマンドを `sudo` なしで実行できます（[アクセスモデル](docs/ja/access.md)を参照）。ゲスト内では、同じバイナリがスコープ付きのエージェントトークンを使います。

すべてのコマンドは自己文書化されています: `mvm <command> [<action>] --help`。

グローバルオプション:

| オプション | 意味 |
| --- | --- |
| `-o, --output {table,json}` | 出力形式（デフォルトは `table`） |
| `--config PATH` | 設定ファイル（デフォルトは `/etc/mvm/config.yaml`、なければ `~/.config/mvm/config.yaml`） |
| `--mode {api,direct}` | 1 回の呼び出しのトランスポートの上書き（`direct` = プロセス内、root のみ） |
| `--version`, `--help` | バージョン / ヘルプ |

### 日常的な使い方

```sh
mvm ls                        # owned instances (aliases: list, instances)
mvm nodes                     # per-node capacity, guests, GPUs, placement flag
mvm gpu list                  # GPU inventory and leases (LEASED_TO / AVAILABLE)
mvm profile list              # lightweight / standard / heavy / gpu / xl
mvm ip pool                   # static address pool usage

mvm create dev1 --profile standard
mvm create gpu1 --profile gpu --gpu nvidia-gpu0
mvm create gpu2 --profile gpu --gpu amd-igpu0 --gpu-mode shared   # share one GPU
mvm gpu mode gpu1 shared     # switch an existing instance, no restart
mvm create llm1 --profile gpu --gpu-mode shared --gpu-mem 6G   # reserve VRAM
mvm gpu usage                 # VRAM per instance: reserved vs used now
mvm gpu mem llm1 8G           # change the reservation
mvm stop dev1 && mvm gpu attach dev1 nvidia-gpu0 --gpu-mem 6G   # only while stopped
mvm gpu detach dev1           # likewise refused while dev1 is running
mvm create dev2 --profile lightweight --dry-run   # placement + argv, no changes
mvm inspect dev1
mvm start dev1
mvm stop dev1
mvm restart dev1
mvm destroy dev1 --dry-run
mvm destroy dev1

mvm enter dev1                # interactive console: pct enter on this terminal
mvm enter dev1 --dry-run      # resolve the guest and print the pct argv
mvm exec dev1 -- hostname     # one command, no ssh (mvm instances only)
mvm logs dev1 --lines 200     # journal of the container

mvm volume create data
mvm create dev3 --profile standard --volume data:/workspace
mvm volume attach data dev1              # -> /workspace (stops/mounts/starts if running)
mvm volume attach data dev1 --path /data
mvm volume attach data dev2              # moves it (auto-detach from dev1)
mvm volume detach data
mvm volume ls
mvm volume inspect data
mvm volume rm data --force

mvm dns ls                               # instance name -> address
mvm dns sync                             # rewrite the managed /etc/hosts block
mvm expose add dsh-cast 7861 --bind 127.0.0.1        # host only
mvm expose add dsh-llm 8080 --bind 10.0.0.9 --as 18080
mvm expose ls                            # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861

mvm reconcile                            # drift report (read-only)
mvm reconcile --fix                      # repair DB drift, stale leases, state
                                         # fails with a non-zero exit if a follow-up action fails
mvm reconcile --prune                    # destroy in-pool mvm-named orphans
mvm operations -n 20                     # audit log of every write
```

### スコープ付きエージェントトークン

```sh
mvm token whoami                          # what this credential may do
mvm token issue worker --actions inspect,exec,logs --ttl 7d
mvm token issue worker --spawn-profile lightweight --max-children 2 --install
mvm token issue worker --actions '*' --target '*' # wildcard (operator-trusted sandbox)
mvm token ls                              # ids, owner, actions, expiry, revoked
mvm token revoke 12
mvm token install-cli dev1                # force-refresh the mvm CLI inside a guest
```

`--install` は、新しいトークンと CLI を稼働中のゲストに書き込みます（ローカルノードのみ）。完全なモデルについては[エージェントトークン](docs/ja/agent-tokens.md)を参照してください。

### オペレーター

```sh
mvm operator ls                           # who may use the socket right now
mvm operator add alice                    # no group, no re-login
mvm operator rm alice
```

### コマンドリファレンス

以下のオプションは長い形式です。どのアクションでも `--help` で同じ一覧が表示されます。

| コマンド | オプション |
| --- | --- |
| `create NAME` | `--profile`, `--volume NAME:PATH`（繰り返し可）, `--gpu ID`, `--gpu-mode {exclusive,shared}`, `--gpu-mem SIZE`, `--cores`, `--memory MB`, `--ip CIDR`, `--tags`, `--template`, `--onboot`, `--no-start`, `--dry-run` |
| `ls` / `list` / `instances` | — |
| `inspect NAME` | — |
| `start` / `stop` / `restart NAME` | — |
| `destroy NAME` | `--dry-run`, `--force`（ディスクとオプションを破棄） |
| `enter [GUEST]` / `shell` | `--dry-run`（ゲストを解決し、`pct enter` の argv を表示） |
| `exec GUEST -- CMD...` | `--timeout SECONDS`, `--stdin` |
| `logs GUEST` | `--lines N` |
| `nodes` / `ip pool` / `profile list` | — |
| `gpu list` | —（すべての保持者を表示します: `LEASED_TO` はリストです） |
| `gpu mode INSTANCE {shared,exclusive}` | 1 つのインスタンスのリースモードを切り替える |
| `gpu usage` | —（インスタンスごとの VRAM: 予約、実測の使用量、`over` / `unreserved`） |
| `gpu mem INSTANCE SIZE` | VRAM の予約を設定する（`6G`、`1536M`、`0` で解除） |
| `gpu attach INSTANCE [GPU]` | `--gpu-mode {shared,exclusive}`, `--gpu-mem SIZE`（停止中のインスタンスのみ。リースは起動時に取得される） |
| `gpu detach INSTANCE` | —（停止中のインスタンスのみ。他のパススルーデバイスは残る） |
| `volume create NAME` | — |
| `volume adopt PATH` | `--name` |
| `volume attach NAME [INSTANCE]` | `--path`, `--shared`, `--no-restart` |
| `volume detach NAME [INSTANCE]` | `--no-restart` |
| `volume ls` / `volume inspect NAME` | — |
| `volume rm NAME` | `--force`, `--keep-directory` |
| `reconcile` | `--fix`, `--prune`（`--fix` を含意） |
| `token whoami` / `ls` / `revoke ID` / `install-cli NAME` | — |
| `token issue NAME` | `--actions`, `--target`, `--ttl`, `--spawn-profile`, `--spawn-gpu`, `--spawn-volume`, `--spawn-template REF`, `--max-children`, `--note`, `--install` |
| `operator ls` / `add USER` / `rm USER` | — |
| `dns ls` / `dns sync [INSTANCE]` | — |
| `expose add INSTANCE PORT` | `--bind ADDR`（必須）, `--as PORT`, `--name LABEL` |
| `expose ls` / `expose rm NAME` | — |
| `template ls` | —（キャッシュ内の name/path/size_bytes） |
| `template build --builtin NAME` | `--name FILE.tar.zst`（デフォルトは `mvm-NAME.tar.zst`）。API ホスト上で実行され、呼び出し元に sudo は不要 |
| `operations` | `--limit N` |
| `api serve` | `--host`, `--port`（systemd がこれを実行する） |
| `panel` | `--host`, `--port`, `--prefix`, `--api-url` |

`create`/`destroy` の `--dry-run` は、実行するはずの正確な argv を表示します。該当する場合は、選択されたノード、配置スコア、理由付きでスキップされたノード、GPU の許可リストも含まれます。

`mvm exec instance -- CMD` は 1 つのコマンドを実行し、そのテキストの stdout/stderr を返します。ssh もゲストの鍵も不要です。`--stdin` は、このプロセスの stdin の**バイト列**を読み取り、ゲストのコマンドに渡します:

```sh
mvm exec instance --stdin -- md5sum < 1MB.bin
```

ペイロードはメモリ上にバッファリングされ、exec リクエストの 1 つの base64 フィールドとして送信されます。`--stdin` がない場合、exec は 0.7.1 とまったく同じ動作をします。exec の stdout/stderr は、0.8.0 ではテキストのレスポンスのままであり、バイナリの stdout は保証されません。バイト単位で正確な双方向転送は、0.8.1 の `mvm cp` で提供されます。

### GPU の共有

GPU はノードではなくインスタンスによってリースされ、そのリースは稼働状態に従います。リースが `shared` の場合、2 つのインスタンスが同じ GPU を保持できます:

```bash
mvm create llm1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm create cast1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm gpu list                  # LEASED_TO: llm1, cast1   MODE: shared, shared
mvm gpu mode cast1 exclusive  # refused while llm1 still shares it
```

- `gpu.mode`（設定）は、`--gpu-mode` なしの `create` のデフォルトです。`gpu.allow_shared: false` にすると、すべてが exclusive に固定されます。
- **exclusive** の保持者はすべての人をブロックします。shared の保持者がいる間に exclusive を要求すると拒否されます（稼働中のインスタンスの足元から GPU の共有を解除することはできません）。
- `mvm gpu list` は、*デフォルト*のモードに対して `AVAILABLE` を報告します。shared リースで保持されている GPU は、`gpu.mode: exclusive` の間は `no` と表示されます。通常の `create` は拒否されるためです。その場合は `--gpu-mode shared` を渡すか（またはデフォルトを設定してください）。
- mvm は GPU 内部の競合を考慮したスケジューリングは行いません。1 つの iGPU 上の 2 つの推論サーバーは、単に VRAM とキューを共有します。`shared` は、それが許容できる場合（小さなモデルを使う iGPU、または MPS/MIG を使う GPU）にのみ使ってください。VRAM の予約（後述）は*サイズ*を適正に保ちますが、計算時間は保証しません。

#### VRAM の予約と使用量

shared リースは VRAM を予約でき、mvm は各インスタンスが実際に保持している量を計測します:

```bash
mvm create llm1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 10G
mvm create img1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 8G
# -> refused: 16G GPU, 10G reserved, 8G would overcommit it (free: 6G)
mvm gpu usage
# fogrex-pve:nvidia-gpu0: ...  used 5.7G / 15.9G  reserved 10G  free to reserve 5.9G
# GPU                     INSTANCE  MODE    RESERVED  USED  STATUS
# fogrex-pve:nvidia-gpu0  llm1      shared  10G       5.7G  ok
mvm gpu mem llm1 6G          # shrink (or grow, if it still fits)
```

- **予約は帳簿上のものです。** GPU の shared 保持者の予約の合計が、そのメモリを超えてはなりません。超える場合、`create`、`start`、`gpu mem` は拒否されます。GPU の内部でこの数値が強制されることはなく、プロセスは依然としてそれを超えて割り当てることができるため、`mvm gpu list` / `gpu usage` は、超過しているインスタンスにフラグを立てます（`over`）。ワークロードにも予算を伝えてください（例: vLLM の `--gpu-memory-utilization`、PyTorch の `set_per_process_memory_fraction`）。
- exclusive リースは GPU 全体を所有します。その `--gpu-mem` は、後で shared に切り替えるときのために記憶されるだけです。予約のない shared リースは数えられません（`unreserved`）。`gpu.require_reservation: true` にすると、これは拒否されます。
- 予約はインスタンスに紐付きます。`stop` はリースを解放し、`start` は同じサイズで再取得します（その間に GPU が埋まっていた場合は拒否されます）。
- **容量**は、`gpu.vendors.<vendor>.vram` が設定されていない限り、計測されます（`nvidia-smi` の memory.total、amdgpu の `mem_info_vram_total`、`memory: unified` の APU では GTT も加算）。別のノードにある GPU には、設定に `vram` が必要です。容量がない場合、予約は記録されますが、検証されません。
- **使用量**はプロセス単位で、cgroup（`/lxc/<vmid>/`）を通じてインスタンスに帰属されます: `nvidia-smi --query-compute-apps`（CUDA プロセス。グラフィックス専用のクライアントはボード全体の合計にのみ計上されます）または amdgpu の `fdinfo`（API が動作するのと同じく root が必要）。ホスト、または mvm が所有していないコンテナが使用しているメモリは別に一覧表示されます。`gpu.usage: false` でプローブをオフにできます。
- デバイスはコンテナの起動時にアタッチされるため、稼働中のインスタンスでのモードの切り替えは帳簿上の変更です。どちらのインスタンスもすでに `/dev/kfd` などを持っています。

### ボリュームの使い勝手の詳細

* `volume attach` は、マウントパスのデフォルトを `volume_default_mount`（`/workspace`）にします。
* 別の場所にアタッチされているボリュームをアタッチすると、自動的に先にデタッチされてから、新しいインスタンスにアタッチされます（`moved from` として報告されます）。
* PVE はコンテナのマウントポイントをホットリムーブもホットアドもできないため、**稼働中**のインスタンスに対するアタッチ/デタッチは、インスタンスを停止し、`mp[n]` の変更を適用して、再び起動します（`restarted: true` を報告）。起動に失敗した場合は、設定の変更がロールバックされ、コンテナが再び起動され、コマンドは両方のエラーとともに明示的に失敗します。`--no-restart` を指定すると、稼働中のコンテナを再起動する代わりに拒否されます。
* ボリュームごとのクォータはありません。ボリュームは単なるホストのディレクトリなので、唯一の制限はそれが置かれているファイルシステムです。`volume inspect` は、ソースディレクトリ、ノード、ディスク使用量、空き容量を表示します。

## Web パネル

`mvm panel`（または `mvm-panel` サービス）が配信する、シングルページのコントロールパネルです:

```bash
mvm panel                       # http://127.0.0.1:8790/
mvm panel --port 8790 --prefix /mvm   # mount under a URL prefix behind a proxy
```

- **トークンはブラウザに届きません。** パネルのプロセスが API のベアラートークン（`/etc/mvm/token`）を保持し、`/api/*` → `http://127.0.0.1:8787/v1/*` をサーバー側でプロキシします。SPA が通信するのは、同一オリジンの `/api` のみです。
- ビュー: **概要**（アニメーションする CPU/RAM/rootfs のリング、ストレージバー、GPU ファブリックのリース、操作フィード）、**インスタンス**（カード、start/stop/restart/destroy、シェルのヒント）、**ボリューム**（attach/detach/adopt 付きのラック表示）、**作成**（プロファイルカード + ドライラン計画のプレビュー）。
- ビルド手順なし、CDN なし、フォントの取得なし: `/opt/mvm/web/` 配下のプレーンな ES モジュールと CSS だけです。`prefers-reduced-motion` を尊重します。
- API を約 2.5 秒ごとにポーリングします。

**セキュリティ**: パネルは、トークンを保持している*ため*、設計上認証を行いません。ループバックに留めるか、認証を追加するプロキシ（例: ログインを必須とするリバースプロキシ）の背後でのみ公開してください。同一オリジン + JSON のみの
ガードはブラウザの CSRF を防ぎますが、ポートに到達できる人は防げません。

リクエストフロー、フラグ、エンドポイント一覧については、`docs/panel.md` を参照してください。

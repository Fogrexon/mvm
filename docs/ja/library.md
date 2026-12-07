# ライブラリとしての mvm

日本語 | [English](../library.md) | [简体中文](../zh-CN/library.md)

`mvm` は通常のインポート可能な Python パッケージです。ビルド手順も、コンパイルが必要な拡張もなく、サードパーティの依存はちょうど 1 つ（`PyYAML`）だけです。CLI、REST API、Web パネルは、自分で操作できるのと同じオブジェクトの上に載った薄いレイヤーです。

このページでは、**別のマシン上の別の Python プログラムから** `mvm` を使う方法を扱います。Proxmox のコントロールプレーンを実行する方法については扱いません。

---

## 1. インストール

ソースのチェックアウトから（これは `/opt/mvm` のレイアウトでもあります）:

```bash
pip install /opt/mvm              # or: pip install .
pip install -e /opt/mvm           # editable, for hacking
```

または、配布用の wheel をビルドして任意の場所にコピーします:

```bash
pip install build && python -m build   # -> dist/mvm-<version>-py3-none-any.whl
pip install dist/mvm-*.whl
```

これで、パッケージ、`mvm` コンソールスクリプト、`mvm-panel`、および `site-packages/mvm/web/` 配下のパネルのアセットが手に入ります。

何もインストールしたくない場合は、`PYTHONPATH` でも動作します。`/usr/local/bin/mvm` がこの方法を使っています:

```bash
PYTHONPATH=/opt/mvm python3 -c 'import mvm; print(mvm.__version__)'
```

要件: Python 3.11 以上、`PyYAML>=6`。パッケージのインポートに Proxmox は必要**ありません**。ノードと実際に通信する操作だけが `pct`/`pvesh` を必要とします。

---

## 2. 設定と状態の取得元

特定のホスト、ユーザー、パスにハードコードされたものはありません。解決順序は次のとおりです:

**設定ファイル** — `mvm.default_config_path()`

1. `$MVM_CONFIG`
2. `/etc/mvm/config.yaml`（存在し、読み取り可能な場合）
3. `$XDG_CONFIG_HOME/mvm/config.yaml`（デフォルトは `~/.config/mvm/config.yaml`）
4. エラーメッセージ用のフォールバックの*名前*としての `/etc/mvm/config.yaml`

ファイルがなくてもエラーにはなりません。`load_config()` がデフォルト値を下敷きとして統合するため、`import mvm; mvm.load_config()` は常に完全なマッピングを返します。Proxmox 固有のデフォルト（`storage.rootfs: local-lvm`、`network.bridge: vmbr0`、`nodes: auto`）は単なるデフォルトです。設定で上書きしてください。

**状態ストア（SQLite）** — `mvm.default_db_path()`

1. そのディレクトリが存在し、書き込み可能な場合は `/var/lib/mvm/mvm.db`
2. root で実行している場合は `/var/lib/mvm/mvm.db`（初回使用時に作成）
3. それ以外の場合は `$XDG_DATA_HOME/mvm/mvm.db`（デフォルトは `~/.local/share/mvm/mvm.db`）

このため、`/etc/mvm` もなく root でもないノート PC では、すべてがホームディレクトリの下に配置され、そのまま動作します。

---

## 3. 状態の読み取り（どこでも動作）

レジストリは単なる SQLite であり、*所有権*（mvm がどのゲストを破棄できるか）、ボリュームのアタッチメント、GPU リース、操作ログの信頼できる唯一の情報源です。これを読み取るのに Proxmox へのアクセスはまったく必要ありません:

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    print(db.counts())                       # {'instances': 13, 'volumes': 13, ...}
    for inst in db.list_instances():
        print(inst["name"], inst["vmid"], inst["node"])
    for vol in db.list_volumes():
        print(vol["name"], vol["node"])
    for op in db.list_operations(limit=20):
        print(op["ts"], op["action"], op["target"], op["result"])
```

スキーマはオープン時にその場でマイグレーションされるため、古いデータベースは自動的にアップグレードされます（また、読み取り専用の利用ではマイグレーションエラーで失敗することはありません）。

---

## 4. コントロールプレーンの操作

CLI が使うオブジェクトは公開されています:

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    pve = mvm.pve.Pve()                      # thin wrapper around pct/pvesh/pvesm
    volumes = mvm.volumes.Volumes(cfg, db, pve)
    prov = mvm.provision.Provisioner(cfg, db, pve)

    print(prov.default_node())               # placement / nodes: auto
    print(prov.nodes_overview())             # per-node capacity
    print(volumes.owner_node())              # node holding volumes_root
```

| モジュール | 目的 |
| --- | --- |
| `mvm.config` | 設定の読み込み、デフォルト値、`*_settings()` ノーマライザー |
| `mvm.db` | SQLite レジストリ（`Database`）、マイグレーション、操作ログ |
| `mvm.pve` | `pct` / `pvesh` / `pvesm` のラッパーと、ノードおよびゲストの検出 |
| `mvm.provision` | `Provisioner`: 作成、起動、停止、破棄、配置 |
| `mvm.volumes` | `Volumes`: コンテナにバインドマウントされるホストディレクトリ |
| `mvm.gpu` | ハードウェアのインベントリとリース |
| `mvm.tokens` | スコープ付き API トークン |
| `mvm.reconcile` | DB と Proxmox の間のドリフト検出 |
| `mvm.dns` | `Hosts`: インスタンスに名前を付ける、管理対象の `/etc/hosts` ブロック |
| `mvm.expose` | `Exposures`: インスタンスに転送するホスト側のリスナー |

**サブモジュールは遅延してインポートされます。** `import mvm` は軽量で副作用がありません。`mvm.volumes`（またはその他）は最初に属性へアクセスしたときにインポートされるため、使うものの分だけコストを支払います。`mvm.__all__` のすべての名前は直接利用できます。

---

## 6. 組み込みの API / パネル

どちらのサーバーもインポート可能なので、プロセス内で実行できます（テスト、プレビュー環境、別のフロントエンドなど）:

```python
import mvm

cfg = mvm.load_config()
mvm.api.serve(cfg, host="127.0.0.1", port=8787)      # REST API
mvm.panel.main(["--host", "127.0.0.1", "--port", "8790"])
```

パネルのアセットは次の順序で探索されるため、wheel でインストールしても設定なしで動作します:

1. `<package parent>/web` — ソースのチェックアウト、`/opt/mvm`
2. `<package>/web` — インストールされたパッケージデータ
3. `<sys.prefix>/share/mvm/web`
4. `/usr/local/share/mvm/web`

`$MVM_PANEL_ROOT` はすべてを上書きします。

---

## 7. Proxmox ノードがまだ必要なもの

インフラを変更するものはすべて `pct`、`pvesh`、`pvesm` をシェル経由で呼び出すため、**ノード上で root として**実行する必要があります。ゲストの作成/起動/停止/破棄、ボリュームのアタッチ（バインドマウントは `/etc/pve` にあります）、テンプレートのビルド、GPU パススルーがこれに当たります。レジストリ、設定、トークンの処理、名前の検証、HTTP クライアントはホストに依存しません。

ノート PC 上で動作するツールにとって便利な分け方は、レジストリはローカルで読み取り、変更はノードから（`mvm exec` または REST API 経由で）行うことです。

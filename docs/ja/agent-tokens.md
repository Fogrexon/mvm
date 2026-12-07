# エージェントトークン

日本語 | [English](../agent-tokens.md) | [简体中文](../zh-CN/agent-tokens.md)

mvm には **管理者** トークン（`/etc/mvm/token`）が 1 つあります。このトークンは何でもできるため、コンテナにコピーしてはいけません。そこで動作する信頼できないコードを実行するエージェントが、すべてのインスタンスを破棄し、GPU をリースし、ボリュームを削除できてしまうからです。

**エージェントトークン**は 1 つのインスタンス向けに発行され、意図的に弱い権限になっています。これは boat.dev のスコープ付きサンドボックス内キーと同じ考え方です。アクションの集合とサンドボックスの集合を持ち、デフォルトは拒否で、`delete` はそのトークン自身が作成した子に限られます。

オペレーターが信頼する単一のサンドボックス（ここでは **agent** と呼びます）については、アクションと対象の集合をワイルドカード `*` に広げることができます。これにより、後のリリースで追加されるものも含め、すべてのインスタンスに対するすべてのアクションが許可されます:

```bash
mvm token issue agent --actions '*' --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-profile heavy --spawn-profile xl --spawn-gpu \
    --spawn-volume apps --spawn-volume models \
    --max-children -1 --install
```

```bash
mvm token issue agent --actions inspect,exec,start,stop,restart,logs \
    --ttl 30d --install                 # self only
mvm token issue agent --target web ...             # may also operate web
mvm token issue agent --target '*' ...             # every instance, now and later
mvm token issue agent --actions '*' ...            # wildcard
mvm token issue agent --spawn-profile lightweight --max-children 2 ... --install
mvm token issue agent --spawn-profile gpu --spawn-gpu \
    --spawn-volume models --max-children 2 ... --install   # GPU + data disk
mvm token issue agent --spawn-profile lightweight \
    --spawn-template local:vztmpl/mvm-desktop-light.tar.zst \
    --max-children 2 ... --install          # also needs the config gate
mvm token issue agent --spawn-profile standard --max-children -1 ... --install
                                    # -1 = unlimited children (stored as 0)
mvm token ls
mvm token revoke 6
```

`--install` は、認証情報を稼働中のインスタンス（ローカルノード）に書き込みます:

| パス | 内容 |
| --- | --- |
| `/etc/mvm/agent-token` | トークン、モード 0600 |
| `/etc/mvm/agent.env` | `MVM_API_URL`、`MVM_INSTANCE`、`MVM_AGENT_TOKEN_FILE` |
| `/usr/local/bin/mvm-remote` | `mvm-remote METHOD PATH [JSON]` — curl ラッパー |

```bash
# inside the container
mvm-remote GET  /v1/auth/whoami
mvm-remote POST /v1/instances/web/exec '{"command":["hostname"]}'
mvm-remote POST /v1/instances '{"name":"agent-t1","profile":"lightweight"}'
mvm-remote DELETE /v1/instances/agent-t1
```

### トークンができること・できないこと

| 許可される操作 | 拒否される操作 |
| --- | --- |
| 自身のインスタンス（および子/対象）を `inspect` する | トークンの管理: `/v1/tokens`（発行/失効） |
| 自身、その子、その `--target` に対して `exec` する | 自分が所有も対象にもしていないインスタンスでの exec |
| それらに対する `start` / `stop` / `restart` / `logs` | **自分自身**の停止/再起動/削除 |
| `create`（`--spawn-profile` + `--max-children` を伴う） | オペレーターが許可していないプロファイル |
| **自身の子のみ**の `delete`（`delete-own`） | 別のトークンの子への操作 |
| `volumes`: ホストボリュームの作成/取り込み/アタッチ/デタッチ/削除 | 自分が所有していないボリュームの対象へのアタッチ |
| `templates`: ビルトインの LXC テンプレートをサーバー側でビルド（`mvm template build`） - ノードの root | カスタムのプロビジョニングスクリプト、キャッシュ済みテンプレートの削除（ホスト管理者のみ） |
| `tokens`: **自分が所有するインスタンス向けの**トークンの発行/失効（自身の権限の範囲内に制限される） | 自分が所有していないインスタンス向けの発行、または自分が持つ以上の権限の付与 |
| — | ポートの公開（`mvm expose` はオペレーター専用です。ホストのアドレスを開くため） |
| 読み取り専用の `nodes` / `gpus` / `profiles` / `guests` / `operations` / 読み取り専用の `reconcile` | |
| `api.spawn.allow_gpu` が有効な場合の `--spawn-gpu` | 許可のない GPU、または設定上のゲートが無効な場合の GPU |
| `api.spawn.allowed_volumes` にある名前の `--spawn-volume NAME` | それ以外のボリューム、およびトークンに許可されていないボリューム |
| `api.spawn.allowed_templates` にある参照の `--spawn-template REF` | トークンに許可されていないテンプレート、またはホストの設定が許可していないテンプレート（設定が空 = 誰も選択できない） |
| `*`（ワイルドカードのアクション）= 上記すべてと将来のアクション | それでも不可: 自己停止/自己削除、`reconcile --fix` |

`*` トークンであっても 2 つの制限は残ります。自身のインスタンスを停止/再起動できないこと（再び起動するものが内部に残らないため）と、自分自身を削除できないことです。どちらも「元に戻れない」唯一のケースであり、オペレーターは管理者トークンを使ってホストからそれらを行います。

`templates` は、Proxmox のオブジェクトだけでなくノードの root に到達する許可です。テンプレートをビルドすると、root で動作する API としてテンプレートキャッシュへの書き込みと `pct create` が実行されます。そのため、Unix ソケット上のオペレーター（uid 認証）は呼び出し側で sudo が不要です。エージェントトークンには `templates` アクションが必要です。これは、すでにそのノードを信頼されているインスタンスにのみ与え、信頼できないコードを実行するサンドボックスには決して与えないでください。ワイルドカード `*` にはこれが含まれます。

### 新しいインスタンスが自動的に受け取るトークン

誰かがインスタンスにキーを手渡す必要はありません。コンテナが作成されたとき（およびゲストにまだトークンファイルがない場合は `start` のたびに）`mvm.agent.provision()` が実行され、認証情報と CLI がゲストの**内部**に書き込まれます:

| ステップ | 内容 |
| --- | --- |
| トークン | そのインスタンス専用に発行: `targets` なし、有効期限なし |
| `/etc/mvm/agent-token` | トークン、モード 0600、ゲストの最初の一般ユーザー（`api.agent_user`）が所有 |
| `/etc/mvm/agent.env` | `MVM_API_URL`、`MVM_INSTANCE`、`MVM_AGENT_TOKEN_FILE` |
| `/etc/mvm/config.yaml` | そのトークンファイルを指す API モードの設定 |
| `/usr/local/bin/mvm` + `/usr/local/lib/mvm` | CLI 本体（およびホストからベンダリングされた PyYAML） |

そのため、新しいインスタンスの中では `mvm ls`、`mvm exec ...`、`mvm token whoami` がそのまま動作します。この処理は冪等です（有効なトークンは維持され、CLI だけが更新されます）。また、古いトークンファイルがない状態で同じ名前のインスタンスが再作成された場合は、古い行を失効させます。この処理が実行される時点でコンテナはすでに起動しているため、ブートストラップの失敗は隠されず、架空の create 失敗にもされません。`operations` に `token.provision failed` として記録され、`agent.error` として返され、CLI が警告として表示します。

**自動トークンが受け取る権限**

| インスタンスの作成者 | トークン |
| --- | --- |
| オペレーター（管理者トークン） | `api.agent_actions` - デフォルトでは `inspect, exec, start, stop, restart, logs`。`create`、ボリューム、対象はなし |
| 別のトークン（例: agent の内部から `mvm create agent-worker-1`） | *作成した側*のトークンの権限。明示的な委譲と同様に厳密に制限されます: 同じアクション、同じスポーンプロファイル/GPU/ボリューム、`max_children` はそれ以下、`ttl` はそれより長くならず、**対象はなし**（子は隣接するものに口出しできません） |

`api.child_inherit: false` にすると、2 行目が厳格な最小権限に切り替わります。スポーンされたインスタンスは、オペレーターが作成したインスタンスと同様に `api.agent_actions` を受け取るため、インスタンスがスポーンしたものは、あとで `mvm token issue` で許可しない限り、自らスポーンしたり、トークンを発行したり、ボリュームを移動したりできません。いずれの場合も、子が作成元のトークンを超えることはなく、`api_tokens.parent_token` が発行者を記録します。

`create` 自体はデフォルトで拒否です。トークンが `create` / `--spawn-profile` / `*` とともに発行された場合にのみ、それを持ちます。自動トークンには、作成者が持っていない限り `create` は含まれません。

### ゲスト内 CLI を最新に保つ

インスタンスは自身の mvm のコピーを実行するため、ホストをアップグレードしても、そのままではエージェントが古い CLI（`mvm dns`、`mvm expose` などがない）のまま残ってしまいます。コントロールプレーンがこれを同期します:

- `create` と `start` は CLI をインストールし、`/usr/local/lib/mvm/VERSION` を書き込みます。
- `reconcile --fix`（手動）は、稼働中のすべてのゲストでそのマーカーを読み取り、異なる場合にのみ再インストールします。
- `./deploy.sh --restart` はアップグレードの最後に同じことを行い、更新されたインスタンスを表示します（`guest CLI refreshed: dsh: 0.5.0 -> 0.7.0`）。
- `mvm token install-cli instance` は、手動で更新を強制します。

比較は稼働中のゲストごとに `cat` を 1 回行うだけなので、タイマーの負荷は小さく抑えられます。

### 委譲: インスタンスは子に必要なキーを発行できる

`tokens` アクションを持つエージェントトークンは、自分が所有するインスタンス（自身、その `--target`、自分が作成した子）のトークンを発行・失効できます。エージェントトークンは `*` によってこれを持つため、インスタンスはホスト上のオペレーターなしで、自身のインスタンスをブートストラップできます:

```bash
# inside agent
mvm token ls                                   # only tokens it owns
mvm token issue agent-worker-01 --actions inspect,exec,logs --ttl 7d --install
mvm token revoke <id>
```

委譲によって権限が昇格することはありません。子は発行者自身の権限の範囲内に制限されます:

| フィールド | 制限 |
| --- | --- |
| `actions` | 発行者のアクションの部分集合でなければなりません（`*` は `*` トークンからのみ） |
| `targets` | 発行者が所有するインスタンス。`*` は `targets '*'` を持つトークンからのみ |
| `spawn_profiles` | 発行者のスポーンプロファイルおよび `api.spawn.allowed_profiles` の部分集合 |
| `spawn_gpu` | 発行者自身が GPU の許可を持つ場合のみ |
| `spawn_volumes` | 発行者のスポーンボリュームの部分集合 |
| `spawn_templates` | 発行者のスポーンテンプレートの部分集合（ボリューム ID に解決した後で比較） |
| `max_children` | 最大でも発行者自身の許容数まで（`-1` へのアップグレードは不可） |
| `ttl` | 発行者の残りの有効期間が上限となるため、子が親より長く存続することはありません |

発行者は `api_tokens.parent_token`（0 = 管理者トークンによる発行）と操作ログに記録されるため、キーの連鎖をさかのぼって追跡できます。

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "SELECT id,instance,actions,parent_token,revoked FROM api_tokens WHERE parent_token<>0;"
```

スポーンの制限は `api.spawn`（`allowed_profiles`、`max_children_cap`、`max_cores`、`max_memory_mb`、`name_prefix`）で決まります。トークン自身の `--spawn-profile`
/ `--max-children` は、それらの上限との共通部分になります。子はデフォルトで `<parent>-<suffix>` という名前になり、`instances.created_by_token` を持ちます。

`--max-children -1` は*無制限*を意味し（`api_tokens` には `0` として保存されます）、`api.spawn.max_children_cap: 0` は設定側の上限を無効にします。両方を 0 にすると、残る上限は `vmid_pool`、IP プール、ホストの容量だけです。既存のトークンを（平文を失う再発行をせずに）拡張するには次のようにします:

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "UPDATE api_tokens SET max_children=0 WHERE id IN (37,38);"
sudo systemctl restart mvm-api     # required after config.yaml changes
```

ハードウェアの許可は二重に制限されます。設定が厳格な上限であり、トークンがそれをさらに絞ります。どちらもデフォルトは拒否のため、設定で `allow_gpu` を有効にするだけでは、既存のトークンが GPU を取得できるようにはなり**ません**:

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, gpu]  # `gpu` profile for GPU instances
    allow_gpu: true                                # config gate
    allowed_volumes: [models]                      # volume names a token may attach
    allowed_templates: [mvm-desktop-light.tar.zst] # template refs a token may pick
    max_memory_mb: 24576                           # gpu profile default memory
```

テンプレートも同様に二重に制限されます。`--spawn-template REF` 付きで発行されたトークンは、`api.spawn.allowed_templates` にも掲載されているテンプレートだけを選択できます。両側とも最初に `template_volid()` で解決されるため、ファイル名だけの指定と完全なボリューム ID のどちらも一致します。どちらかのリストが空の場合、エージェントが `--template` を渡しても、従来どおり `403 a spawn token cannot choose a template` になります。エージェントが DESKTOP/BROWSER イメージを選択できるようにするには、サービス側のリストを設定し、トークンを再発行（または更新）してください。

### 例: オペレーター相当のエージェントサンドボックス

1 つのサンドボックス（ここでは `agent`）がオペレーターと同様に信頼される場合、そのトークンには `actions=*`、`targets=*`、すべてのプロファイル、選択したボリューム、`--spawn-gpu`、無制限の子を持たせることができます:

```bash
mvm token issue agent --actions '*' --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-gpu --spawn-volume models --max-children -1 --install
mvm token ls | awk '$2=="agent" && $NF=="no"'   # find the live row
mvm token whoami                                 # from inside agent
```

設定側（`/etc/mvm/config.yaml`）:

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, heavy, gpu, xl]
    max_children_cap: 0     # 0 = the token's own --max-children is the only limit
    max_cores: 0            # 0 = no cap
    max_memory_mb: 0        # 0 = no cap
    allow_gpu: true
    allowed_volumes: [models, data]
    name_prefix: true
```

`name_prefix: true` は、子の名前を `agent-*` に保ちます。これは整理のためのルールであり、セキュリティのためのものではありません。

> `targets='*'` / `volumes` トークンはホストボリュームを移動できます。すでに別の場所にマウントされているボリュームに対して `mvm volume attach` を実行すると、**先にそこからデタッチされます**。他のゲストが使用するボリュームは `--shared` を付けてアタッチしてください（またはアタッチしないでください）。

登録するボリュームは `volumes_root` または `volumes_extra_roots` のいずれかの配下にある必要があります。`volumes_root` の外にあるディレクトリ（たとえば `/mnt/data` のようなデータディスク）は、mvm によって chown されることも、`mvm volume remove` によって削除されることもありません。登録が失われるだけです。

```bash
mvm volume adopt /mnt/data/models --name models  # needs volumes_extra_roots: [/mnt/data]
mvm create demo-gpu --profile gpu --volume models:/models   # operator path
```

### API がブリッジで待ち受ける理由

コンテナは `127.0.0.1` に到達できないため、`api.agent_host` はブリッジアドレス上に、同じトークン検査を行う 2 つ目のリスナーを追加します:

```yaml
api:
  host: 127.0.0.1          # the host itself (and any proxy you run)
  agent_host: 192.0.2.9    # containers reach this one
```

2 つのリスナーは同じハンドラーを共有します。管理者トークンは引き続きホスト上にしか存在せず、前段に置くプロキシは引き続きループバックのリスナーを指します。

> `mvm-api.service` は `0077` ではなく `UMask=0022` で実行する必要があります。Proxmox は非特権の rootfs をマッピングされた uid として展開するため、`0077` では `/var/lib/lxc/<vmid>` ディレクトリが読み取り不能な状態で作成され、`pct create` が `tar: ... Cannot open: Permission denied` で失敗します。

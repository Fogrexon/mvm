# mvm のインストール

日本語 | [English](INSTALL.md) | [简体中文](INSTALL.zh-CN.md)

`mvm` は、**Proxmox VE** 上の使い捨て LXC コンテナ向けのコントロールプレーンです。プレーンな Python（標準ライブラリ + PyYAML）で書かれており、`pct`、`pvesm`、`pvesh` を通じて Proxmox を操作します。`/etc/pve` を自分で編集することはありません。

**インスタンス**とは、mvm が所有し追跡している LXC コンテナのことです。日常のコマンドにはその名前を使います。`mvm exec`、`mvm enter`、`mvm logs` は、mvm が管理するインスタンスに解決される場合、VMID も受け付けます。

インストールは 4 つの作業からなります。Proxmox ホストにコードを配置し、設定を与え、**1 つ**のベース LXC テンプレートをビルドし、2 つの小さなサービス（API + オプションの Web パネル）を起動します。

---

## 1. 要件

| 項目 | 備考 |
| --- | --- |
| Proxmox VE | 8.x または 9.x、ノードへの root アクセス |
| Python | 3.11 以上（Proxmox には適切なインタプリターが同梱されています） |
| PyYAML | `apt install python3-yaml` |
| ストレージ | コンテナの rootfs 用に `rootdir` コンテンツを持つストレージ（例: `local-lvm`） |
| テンプレート | `vztmpl` コンテンツを持つストレージ（例: `local`） |

知っておくべき 8.x/9.x のノードの違い: PVE 9 の `pct stop` には `--force` フラグが**なく**、生の `lxc.*` キーを `pct set` 経由で渡すこともできません。`mvm` はすでにその両方に対応しています。

---

## 2. クイックスタート

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

これにより、パッケージが `/opt/mvm` に、CLI が `/usr/local/bin/mvm` に、そして両方の systemd ユニットがインストールされ、API の初回起動時に `/etc/mvm/token` が生成されます。インスタンスを作成する前に、**ベーステンプレート**（ステップ 4）がまだ必要です。

また、あなた（`sudo` を実行したユーザー）が **`/etc/mvm/operators`** に記録されます。オペレーターは `sudo` なしで `mvm` を実行します。CLI は `/run/mvm/mvm.sock` 経由で `mvm-api` と通信し、そこで uid によって認証されます。トークンのコピーや共有はなく、参加するグループも、再ログインもありません:

```bash
mvm token whoami      # kind admin, via socket, user <you>
```

他のオペレーターを、通常のシェルから追加できます（即座に有効になります）:

```bash
mvm operator ls
mvm operator add alice
mvm operator rm alice
```

`sudo ./deploy.sh --grant alice` は、インストール/アップグレード中に同じことを行い、`--no-grant` は自分自身の追加をスキップします。オペレーターであることは管理者トークンを保持していることと同等です。ゲストの root を与えてよい相手だけを追加してください。

---

## 3. 設定

```bash
sudo cp /etc/mvm/config.yaml /etc/mvm/config.yaml.orig   # keep the example around
sudoedit /etc/mvm/config.yaml
```

デフォルト値は妥当なものですが、変更する可能性が最も高い値は次のとおりです:

```yaml
nodes: auto                 # or a list: [pve1] to restrict placement
storage:
  rootfs: local-lvm         # must have content 'rootdir'
  templates: local          # must have content 'vztmpl'
  backups: local            # only used by backups; 'local' is always right
template: local:vztmpl/mvm-base.tar.zst
vmid_pool:
  start: 300                # keep this clear of your hand-made containers
  end: 399
network:
  bridge: vmbr0
  default_ip: dhcp          # dhcp | manual | pool | CIDR
  nameserver: ''            # leave empty to let Proxmox fill it in
  cidr: 24
  ip_pool:                  # used by `--ip pool` / default_ip: pool
    start: 192.0.2.200      # keep OUTSIDE the router's DHCP range
    end: 192.0.2.249
    exclude: []
```

> **DHCP の落とし穴。** ほとんどの家庭用ルーターは小さな DHCP 範囲（多くは 64 リース）で出荷されています。スマートフォン、ノート PC、コンテナがこれを共有するためすぐに埋まってしまい、`dhclient` が `No DHCPOFFERS` をログに出力する中で、新しいコンテナがアドレスなしで起動します。ルーターで範囲を広げるか、`network.ip_pool` + `mvm create --ip pool` で mvm に静的アドレスを割り当てさせてください。`mvm ip pool` で使用状況を確認できます。

> **ネームサーバーの落とし穴。** ホスト自身のリゾルバーが、ブリッジ接続されたゲストから到達できないアドレス（`100.100.100.100` のような VPN 提供のリゾルバーや、`127.0.0.1` にバインドされた DNS サーバー）である場合、新しいコンテナ内の `apt` はリクエストごとに 1 分間ハングします。`network.nameserver` には、ゲストが実際に到達できるリゾルバー（通常は LAN のルーター）を設定してください。

API トークンは、サービスの初回起動時に `/etc/mvm/token`（モード `0600`）に自動的に生成されます。ホスト上のオペレーターはこれを必要としません（ソケットを使います）。これは Web パネルと、TCP/リモートの呼び出し元のためのものです。設定ファイル自体にシークレットは含まれないため、誰でも読み取り可能（`0644`）で、ローカルユーザーなら誰でもそこからソケットを見つけられます。認可はファイルのモードではなく `/etc/mvm/operators` によって行われます。

編集後に再起動します:

```bash
sudo systemctl restart mvm-api
mvm nodes               # should list your node(s) with capacity
```

---

## 4. ベース LXC テンプレートのビルド（必須）

`mvm create` は、通常の Proxmox `vztmpl` tarball からコンテナを起動します。1 つビルドして、`template:` が指す場所に置いてください。

**ステップ 1 — 標準のテンプレートからコンテナを作成する**（ノードにある Debian/Ubuntu のテンプレートを任意に選んでください。`pveam available` で一覧表示できます）:

```bash
pveam update
pveam available --section system | grep -i debian
pveam download local debian-13-standard_13.6-1_amd64.tar.zst

pct create 900 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst \
  --hostname mvm-base --cores 2 --memory 1024 --swap 512 \
  --rootfs local-lvm:8 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --start 1
```

**ステップ 2 — ワークロードに必要なものをインストールし、クリーンアップする:**

```bash
pct exec 900 -- bash -c 'apt-get update && apt-get install -y --no-install-recommends \
  sudo openssh-server curl ca-certificates git jq htop tmux rsync unzip \
  python3 python3-venv python3-pip'

# optional: a login user for containers that people will enter
pct exec 900 -- useradd -m -s /bin/bash -G sudo admin
pct exec 900 -- bash -c 'echo "admin ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-admin'
# optional: inject an SSH key (only needed if you want ssh; mvm enter/exec do not)

pct exec 900 -- bash -c 'apt-get clean; rm -rf /var/lib/apt/lists/*; \
  truncate -s0 /etc/machine-id; rm -f /root/.bash_history; \
  rm -f /var/lib/dhcp/*.leases /var/lib/dhcpcd/* /run/dhclient*.pid; \
  rm -rf /var/lib/systemd/network/*; rm -f /etc/resolv.conf'
```

**ステップ 3 — テンプレートの tarball としてエクスポートする。**

このステップは、多くの人が間違える部分です。コンテナのボリュームをホスト上にマウントして tar で固めては**いけません**。ファイルがホスト側の ID（`uid+100000`）を持ってしまい、`pct create` が `Cannot change ownership to uid 100000` で拒否するからです。代わりに、稼働中のクローンの*内部*からエクスポートしてください。そうすればコンテナから見た ID が得られます:

```bash
pct clone 900 901 --full 1 --hostname mvm-base-export
pct start 901 && sleep 5

pct exec 901 -- tar -C / --numeric-owner --acls --xattrs -cf - \
    --exclude=./proc --exclude=./sys --exclude=./dev \
    --exclude=./run  --exclude=./tmp --exclude=./var/log/journal . \
  | zstd -q -19 -o /var/lib/vz/template/cache/mvm-base.tar.zst

pct stop 901 && pct destroy 901      # the throwaway clone
pct stop 900                          # keep 900 as your reference/rollback copy
```

アーカイブが正しい ID を持ち、かつ **setuid ビットを保持している**ことを確認してください（`-rwsr-xr-x` になっていない `sudo` は、新しいコンテナ内で動作しません）:

```bash
zstd -dc /var/lib/vz/template/cache/mvm-base.tar.zst | tar -tvf - --numeric-owner \
  | grep -E 'usr/bin/(sudo|su)$'
# expect:  -rwsr-xr-x 0/0 ...  ./usr/bin/sudo
```

テンプレートのストレージが `local` でない場合は、出力パスを調整し、設定の `template:` もそれに合わせて設定してください（`<storage>:vztmpl/mvm-base.tar.zst`）。

---

## 5. 最初のインスタンス

```bash
mvm profile list          # lightweight / standard / heavy / gpu / xl
mvm create demo --profile lightweight
mvm list
mvm enter demo            # interactive shell — no ssh, no guest keys
mvm exec demo -- hostname
mvm destroy demo
```

`mvm enter` / `mvm exec` は **mvm が管理するインスタンス**にのみ動作します。`pct create` で手動作成したコンテナは対象外です。mvm の名前、PVE のホスト名、または VMID を渡してください。

---

## 6. 永続ボリューム

ボリュームは、アタッチされたコンテナよりも長く存続する単なるディレクトリです。

```bash
mvm volume create data
mvm volume attach data demo               # mounts at /workspace by default
mvm volume attach data demo --path /srv   # or somewhere else
mvm volume detach data
mvm volume attach data other-instance     # MOVES it (auto-detach first)
mvm volume attach data third --shared     # or share it with several at once
mvm volume adopt /srv/existing-dir        # register an existing directory
mvm volume ls
mvm volume inspect data                   # path, node, disk usage, free space
```

*稼働中の*コンテナにアタッチすると、コンテナを停止し、マウントポイントを編集して、再び起動します（PVE はマウントポイントをホットリムーブできません）。`--no-restart` を指定すると、代わりに拒否されます。

> `volumes_root` は、**マウントされた**ファイルシステム上にある必要があります。そうでない場合、ボリュームのデータが黙ってルートファイルシステムに書き込まれてしまうため、`mvm` は動作を拒否します。

---

## 7. ネットワーク: インスタンス間通信と、外部への 1 つの出口

すべてのコンテナにはブリッジ接続のアドレスが与えられ、コンテナ同士はブリッジ越しに直接通信できます。これでパイプラインや内部 API は賄えます。mvm はトラフィックをプロキシせず、ファイアウォール / NAT のルールにも触れません。これは意図的な設計です。

別のマシンから何かに到達したい場合は、TLS を終端してゲストのアドレスに転送する**ゲートウェイコンテナ**（Caddy、nginx、Traefik）を実行し、外向きのアドレスはそのゲートウェイに持たせます。外部から到達できるのはゲートウェイだけになるため、証明書とアクセス制御を一か所にまとめられます:

```yaml
# gateway instance's Caddyfile, inside the container
app.example.com {
    reverse_proxy dsh-cast.mvm:8080
}
api.example.com {
    reverse_proxy dsh-llm.mvm:3000
}
```

mvm が面倒な管理作業を引き受けます:

```bash
mvm dns sync                        # write name -> address into every instance's /etc/hosts
mvm dns ls                          # dsh-cast -> 10.0.0.32
mvm expose add dsh-cast 7861 --bind 127.0.0.1   # stable host address for one instance port
mvm expose ls
```

`mvm dns sync` は、create/start 時と `reconcile --fix` から自動的に実行されます。

`mvm expose` は、`--bind` に渡したホストアドレス上にリスナーを開きます。これは必須です。`127.0.0.1` ならホスト内に留まり（前段にプロキシまたは SSH トンネルを置きます）、外部ネットワーク上のホストアドレスならそこに公開されます。`0.0.0.0` は拒否されます。mvm はファイアウォールのルールを追加**しない**ため、そのリスナーがどこまで到達するかはホスト自身のネットワークとファイアウォールの設定次第です。別のマシンへの公開は、やはりゲートウェイで行うのが最善です。

インスタンスの現在のアドレスは、`mvm inspect <name> -o json`（フィールド `guest_ip`）または `mvm exec <name> -- hostname -I` で確認できます。インスタンスが新しいアドレスで再作成された場合、ゲートウェイの設定にある名前は次回の `mvm dns sync` の後に再び解決されるため、ゲートウェイの設定を変更する必要はありません。

## 8. Web パネル（オプションですが推奨）

```bash
sudo systemctl enable --now mvm-panel
```

→ ホスト上の `http://127.0.0.1:8790/`。パネルのプロセスが API トークンを保持し、`/api/*` をサーバー側でプロキシするため、トークンがブラウザに届くことはありません。

別のマシンからは、SSH トンネルで到達できます（追加の公開は不要です）:

```bash
ssh -L 8790:127.0.0.1:8790 root@your-pve
# then open http://127.0.0.1:8790/
```

または、独自の認証付きプロキシの背後で公開します。プロキシがパスのプレフィックスを取り除く場合は、`mvm panel --prefix /mvm` で UI をパスのプレフィックスの下にマウントできます。[docs/panel.md](docs/ja/panel.md) を参照してください。

> パネルは**設計上、認証を行いません**（あなたに代わって API に対して認証します）。ループバックに留めるか、ユーザーを認証するプロキシの背後に置いてください。

---

## 10. アップグレード

```bash
cd /root/mvm-src && git pull
sudo ./deploy.sh --restart
```

`deploy.sh` は、コード、ユニット、Web アセットを再インストールします。`/etc/mvm/`（設定 + トークン）や `/var/lib/mvm/mvm.db` には**触れません**。また、コピーがホストのものより古い、稼働中のすべてのインスタンス内の mvm CLI も更新し（インスタンスは自身のコピーを実行するため、アップグレードをそこまで届ける必要があります）、どれが更新されたかを報告します。

## 11. アンインストール

```bash
sudo systemctl disable --now mvm-panel mvm-api
sudo rm -f /etc/systemd/system/mvm-{api,panel}.service
sudo systemctl daemon-reload
sudo rm -rf /opt/mvm /usr/local/bin/mvm /run/mvm
# decide for yourself:
#   /etc/mvm/           config.yaml + token + operators
#   /var/lib/mvm/       database + volumes  (contains your data!)
```

データベースを削除する前に、`mvm` が所有するコンテナを破棄してください（`mvm ls` の後に `mvm destroy <name>`）。その後に残ったものは `mvm reconcile --prune` で報告されます（そうしないと、引き続き mvm のゲストのように見え続けます）。

---

## 12. トラブルシューティング

| 症状 | 原因 / 対処 |
| --- | --- |
| `unable to create CT … Cannot change ownership to uid 100000` | テンプレートの tarball にホスト側の ID が含まれています — ステップ 4 のコンテナ内部からのエクスポートで再ビルドしてください |
| 新しいコンテナに IP が割り当てられず、`No DHCPOFFERS received` / `DHCPNAK` になる | テンプレートの元になったコンテナの古い `/var/lib/dhcp/dhclient.*.leases` がテンプレートに含まれていたため、すべてのクローンがその古いアドレスを要求しています。テンプレートをビルドするときにリースファイルを消去してください（ステップ 4） |
| 新しいコンテナ内で `sudo: must be owned by uid 0 and have the setuid bit set` | tarball から setuid ビットが失われています。ステップ 4 の `tar -tvf` コマンドで確認してください |
| 新しいコンテナがネットワークに到達できない / `apt` がハングする | `network.nameserver` が、ゲストから到達できないリゾルバー（VPN の DNS、`127.0.0.1`）を指しています |
| `no node can host this instance: … insufficient memory` | 配置が正しく拒否されました。メモリを空けるか、`vmid_pool` を広げるか、ノードを追加してください |
| ディスクが消えた後に、`store-bulk` 型のストレージがルートファイルシステムのサイズを報告する | そのストレージの `/etc/pve/storage.cfg` のスタンザに `is_mountpoint <path>` を追加してください。`mvm` は `volumes_root` に対して同等のガードを行います |
| `pct stop: Unknown option: force` | PVE 9 で削除されました。`mvm` ではすでに対処済みです |
| `mvm gpu list` では GPU が空きと表示されるが、コンテナが明らかに使用している | リースが失われました（ゲストが mvm の外で起動された、または `start` に失敗した）。`mvm reconcile --fix` で、再起動せずにリースを再取得します |
| `mvm reconcile --prune` に、残しておきたいコンテナが表示される | mvm 名で、`vmid_pool` 内にあり、データベースにありません。明示的にプルーニングするか、`mvm-` プレフィックスから外れるよう名前を変更してください |
| パネルに「offline」と表示される | `mvm-api` が停止しているか、トークンファイルが読み取れません: `systemctl status mvm-api`、`ls -l /etc/mvm/token` |
| `uid 1000(you) is not an mvm operator on this host` | オペレーターが `mvm operator add you`（または `sudo mvm operator add you`）を実行します。再ログインは不要です |
| `permission denied on /run/mvm/mvm.sock` | `api.socket_mode: '0660'` が設定されていて、`api.socket_groups` のいずれにも属していません: 0666 を使うか、グループを追加してください |
| `/run/mvm/mvm.sock does not exist` | `mvm-api` が動作していません（またはこのリリースより古いバージョンです）: `sudo systemctl restart mvm-api` |
| `mvm enter` が、コンソールにはオペレーターソケットが必要だと表示する | API と TCP 経由（ゲスト内、または `api.socket: ''`）で通信しています。そこでは `mvm exec` を使ってください |

診断:

```bash
mvm reconcile            # DB vs. live Proxmox drift, ownership, stale leases
mvm reconcile --prune     # destroy in-pool mvm-named guests with no DB row
mvm nodes
mvm operations           # audit log of every write
journalctl -u mvm-api -n 100
journalctl -u mvm-panel -n 100
```

---

## 13. セキュリティに関する注意

- `mvm` が作成するコンテナは、デフォルトで**非特権**であり、ワイルドカードのデバイス許可リストを持つことはありません。GPU は、明示的なデバイスごとの `c <major>:<minor>` 許可リストでアタッチされます。
- API は `127.0.0.1:8787` にバインドされ、ベアラートークンを必要とします。非公開に保てるもの（SSH トンネル、VPN、認証付きプロキシ）を通じてのみ公開してください。
- `mvm` は、自分が所有していないものの破棄を拒否し、`reconcile --fix` が Proxmox のゲストを削除することはありません。
- `/etc/mvm/token` や実際の `config.yaml` を絶対にコミットしないでください — `.gitignore` はすでに `*.token`、`*.db`、`config.yaml` を除外しています。

---

## 14. mvm をライブラリとして使う（他のマシン）

このパッケージは `pip` でインストールでき、Proxmox ノードだけでなく、Python 3.11 以上のあらゆるマシンでインポートできます:

```bash
pip install /opt/mvm              # console scripts: mvm, mvm-panel
python -c 'import mvm; print(mvm.__version__)'
```

`/etc/mvm` が利用できない場合、設定と SQLite レジストリはユーザーごとに解決される（`$XDG_CONFIG_HOME/mvm/config.yaml`、`$XDG_DATA_HOME/mvm/mvm.db`）ため、`import mvm` は root もセットアップもないノート PC で動作します。インフラを実際に変更する操作は、依然としてノード上で実行する必要があります。

API については [`docs/library.md`](docs/ja/library.md) を参照してください。公開されているオブジェクト（`Database`、`Provisioner`、`Volumes`、`Pve`）、遅延サブモジュールの構成、組み込みの API/パネルのエントリポイントについて説明しています。

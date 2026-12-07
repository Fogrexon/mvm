# ネットワークと公開

日本語 | [English](../networking.md) | [简体中文](../zh-CN/networking.md)

すべてのインスタンスには、`network.bridge`（`vmbr0`）上のブリッジ接続インターフェースとアドレス（DHCP、`--ip`、または静的プール）が割り当てられます。インスタンス同士はそのブリッジ越しに通信します。mvm はその上に名前解決と、オペレーターが制御する外部への出口を 1 つ追加します:

### 名前（`/etc/hosts`）

`mvm dns sync` は、稼働中のすべての管理対象ゲストに、管理ブロックを 1 つ書き込みます:

```
# >>> mvm names (managed by mvm, edits are overwritten) >>>
10.0.0.31	dsh-llm dsh-llm.mvm
10.0.0.32	dsh-cast dsh-cast.mvm
# <<< mvm names <<<
```

- `mvm dns ls` は、名前 -> アドレスの対応表を表示します（静的な `--ip` が優先され、それがなければゲストが `hostname -I` で報告した値を使います）。
- `mvm dns sync [INSTANCE]` はブロックを書き換えます。`create` と `start` は自動的にブロックを更新し、手動の `reconcile --fix` でも最新の状態が保たれます。
- ブロックは区切られているため、`/etc/hosts` のそれ以外の内容は保持されます。ゲスト自身が自分の名前を持つことはなく、停止中のゲストはスキップされます。
- `<name>` と `<name>.mvm` の両方が解決できるため、`curl http://dsh-cast:7861` は他のどのインスタンスからでも動作します。

DNS サーバー、リゾルバーの変更、デーモンは一切関与しません。

### 対話型コンソール（`mvm enter`）

`mvm enter` は、あなた自身の端末をゲスト内の `pct enter` に引き渡します。対話型シェルが 1 つ得られるだけで、それより長く残るセッションはありません:

```
client ──terminal fds (SCM_RIGHTS) over the operator socket──► mvm-api
                                                                  │ pty
                                                                  ▼
                                                     pct enter in the guest
```

- `mvm enter instance`（またはそのエイリアス `mvm shell`）はコンソールを 1 つ開始し、その終了コードを返します。再度実行すると新しいシェルが開きます。実行と実行の間に何かが維持されることはありません。
- デーモンは呼び出し元の stdin/stdout/stderr を `SCM_RIGHTS` で受け取り、pty 上で `pct enter` を実行して双方向に中継します（ウィンドウサイズの変更も含みます）。そのため、バイト列がプロキシされることはなく、余分なレイテンシーもありません。
- コンソールはオペレーターソケット専用です（ファイルディスクリプターは TCP を越えられません）。TCP 経由の場合は `mvm exec` を使ってください。`guest.enter` の呼び出しは操作ログに記録されます。
- 端末を閉じる、シェルを終了する、または `mvm-api` を再起動すると、コンソールは終了します。
- `mvm enter --dry-run` は、ゲストを解決して `pct enter` の argv を表示するだけです。

### 公開ポート（`mvm expose`）

オペレーターは、インスタンスのポートにホスト上の安定したアドレスを与えます。リスナーは接続のたびにゲストのアドレスを再解決するため、インスタンスを作り直しても公開ポートは維持されます:

```bash
mvm expose add dsh-cast 7861 --bind 127.0.0.1               # -> 127.0.0.1:17000
mvm expose add dsh-llm  8080 --bind 10.0.0.9 --as 18080     # pick the port yourself
mvm expose ls                                               # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861
```

- `--bind` は必須で、誰がリスナーに到達できるかを指定します。ホスト上のプロキシ向けには `127.0.0.1`、外部ネットワークに公開する場合はそのネットワーク上のホストアドレスを指定します。デフォルトはなく、`0.0.0.0`（およびあらゆる IPv6 アドレス）は拒否されます。
- **mvm はファイアウォールや NAT のルールを追加しません。** 公開によってホスト上でソケットが開かれるだけです。他のマシンから到達できるかどうかは、ホスト自身のネットワークとファイアウォールによって決まります。ホストの外へ出るトラフィックについては、前段にゲートウェイインスタンスを置いてください。
- インスタンス同士が互いに到達するために公開は必要ありません。管理対象の `/etc/hosts` ブロックを通じて、`dsh-cast:7861` で直接アクセスできます。
- ポートは `api.expose.range`（デフォルトは `17000-17999`）から割り当てられます。
- 公開設定はデータベースに保存され、`mvm-api` の起動時に復元されます。`mvm destroy` はそのインスタンスの公開設定を削除します。
- オペレーター専用です。エージェントトークンではポートを公開できません。どのホストアドレスを開くかはホストのネットワークに関する判断であり、インスタンスの判断ではないからです。

典型的な構成:

```
instance-a ──► dsh-cast:7861          (names, direct)
host proxy ──► 127.0.0.1:17000        (mvm expose, stable across instance recreation)
outside ──► gateway instance (Caddy) ──► instance addresses   (the only public thing)
```

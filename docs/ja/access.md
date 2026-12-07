# アクセスモデル

日本語 | [English](../access.md) | [简体中文](../zh-CN/access.md)

誰が何をできるか、そしてそれをどのように証明するか:

| 呼び出し元 | トランスポート | 認証情報 | 権限 |
| --- | --- | --- | --- |
| root、またはホスト上の `/etc/mvm/operators`（または `api.socket_groups`）に登録されたユーザー | `/run/mvm/mvm.sock` | なし - カーネルが uid を報告します（`SO_PEERCRED`） | オペレーター（すべて） |
| スクリプト / Web パネル / リモートの mvm | TCP `api.host:api.port` | 管理者トークン（`/etc/mvm/token`、root 0600） | オペレーター |
| ゲスト内のエージェント | TCP `api.agent_host:api.port` | スコープ付きエージェントトークン | トークンが許可する範囲（[エージェントトークン](agent-tokens.md)） |

参加する手続きもログアウトも必要ありません。`deploy.sh` は実行したユーザーを記録します。その後は次のようになります:

```bash
mvm token whoami            # kind=admin via=socket uid=... user=alice
mvm ls && mvm enter dev1    # no sudo, no group, no re-login

mvm operator ls             # who is allowed right now
mvm operator add bob        # ... or: sudo mvm operator add bob
mvm operator rm bob         # effective immediately
```

`docker` 式のグループではなくこの方式を採る理由:

* **グループがなければ再ログインも不要です。** グループはログイン時にしか読み込まれないため、新しく権限を付与してもユーザーがログアウトして再ログインするまで動作しないように見えます。また、新しいマシンごとに `groupadd` と `usermod` が必要になります。ここではデーモンがリクエストごとに小さなテキストファイルを 1 つ読み込むため、`mvm operator add` は現在のシェルで、どのマシンでも、`/etc/group` に触れることなく機能します。
* **監査とコピーが可能です。** `/etc/mvm/operators` は設定ファイルの隣にある 1 行 1 名のファイルです。`usermod` を実行した副作用としてではなく、ファイルとしてプロビジョニング（Ansible、cloud-init、dotfiles スクリプト）に組み込めます。
* **グループも引き続き使えます。** `api.socket_groups: [mvm]` を指定すると、それらのグループのメンバーも許可されます（アカウントデータベースに対して確認されるため、`gpasswd -d` は即座に反映されます）。`socket_mode: '0660'` にすると、ソケットファイル自体が関門になります。

設計上の注意:

* **一覧に載っていることは管理者トークンと同等です。** オペレーターは任意のゲスト内で root として exec でき、ボリュームルート配下のホストディレクトリをアタッチでき、GPU をパススルーできます。ゲストの root を与えてよい相手だけを追加してください。
* **ソケットには接続できますが、誰でも使えるわけではありません。** `api.socket_mode:
  '0666'` を指定すると、ローカルユーザーなら誰でも*接続*できます。認可はリクエストごとに行われ、拒否されたピアには 403 が返されて接続が閉じられます。これは、すべてのローカルユーザーがすでに到達できる（トークンがなければ拒否される）ループバック TCP ポートと同じ露出です。ファイルシステムでも関門を設けたい場合は `0660` に設定してください。
* **`direct` モードが必要なものはもうありません。** すべてのコマンドは API を経由します。`logs` は `POST /v1/logs` で、`token issue --install` / `token install-cli` はデーモンが行い、対話型コンソール（`mvm enter`/`shell`）は呼び出し元の端末を `SCM_RIGHTS` でデーモンに渡します。デーモンはその端末を中継する pty 上で `pct enter` を実行します（リサイズも中継され、終了コードも返されます）。`--mode direct` は API が停止しているときのための非常用経路として **root 専用** で残されています。root 以外のユーザーには、正確な理由（API が動作していない、またはオペレーターとして登録されていない）が示されます。
* **監査。** 状態を変更するすべてのリクエストは、呼び出し元とともに `mvm-api` のジャーナルに記録されます（`by uid=1000(alice) via socket`、`by token #12 (worker)`）。コンソールは操作ログに `guest.enter` を記録します。
* **エージェントにソケットは渡されません。** ゲストから `/run/mvm` へのパスはなく、インストールされた CLI 設定は `socket: ''` に固定されており、エージェントトークンではコンソールやオペレーター用ルートには一切到達できません。

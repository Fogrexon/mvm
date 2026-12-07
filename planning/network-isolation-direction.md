# mvm ネットワーク隔離：expose の位置づけ再定義（2026-12-05）

- 作成： mvm 調査（2026-12-05）
- 対象： mvm 3.1.0（`/home/fogrex/mvm`、`/opt/mvm` に同版がデプロイ済み）
- 状態： 方向性の記録。実装指示ではない。推奨案を含む。

## 1. 背景

`mvm expose` は「インスタンス間専用の内部ポート公開」として実装されている。
調査の結果、この前提は実態と一致していない。

### 実測（fogrex-pve、2026-12-05）

| 項目 | 実測値 |
|---|---|
| コンテナ NIC | `vmbr0`（物理 `nic0` にブリッジ）に DHCP で直接接続 |
| コンテナのアドレス | `192.168.11.10`〜`.215`（LAN 側サブネット） |
| expose の listen | `192.168.11.9:17000`（ホストの bridge address） |
| `network.firewall` | `0`、PVE ファイアウォールは active だがルールなし |
| `net.bridge.bridge-nf-call-iptables` | `0` |
| `net.ipv4.ip_forward` | `0` |
| `iptables filter` ポリシー | INPUT / FORWARD / OUTPUT すべて ACCEPT、DROP なし |
| `iptables -t nat` | 空（`ts-postrouting` の MASQUERADE は Tailscale 用のみ） |
| 実 listener の例 | `dsh-audio` は `0.0.0.0:8088` で listen |
| 外部公開の現状 | Tailscale serve が `192.168.11.215:3080` を直接プロキシ |

したがって、現状は **expose しなくてもコンテナが LAN から直接到達可能**であり、
expose は「公開範囲を狭める機能」ではなく「ポート番号を安定させる機能」に
過ぎない。README の「cluster-internal only」「Nothing is exposed outside the
cluster」（README:17, 254, 1101-1103）は `vmbr0` 構成では事実と異なる。

### 既存実装の主張と実態の差

`mvm/expose.py:20` の docstring：

> Deliberately *not* a public exposure feature: the listener binds the bridge
> address only (`api.agent_host` by default), never 0.0.0.0

`0.0.0.0` を避けているのは事実だが、`vmbr0` は物理 NIC にブリッジされた
LAN 側インターフェースなので、bridge address への bind は LAN への公開と
同義である。

## 2. 決定した方向

**コンテナを内部ブリッジに隔離し、`mvm expose` を外部公開の唯一の出口とする。**
Docker の既定（公開は明示操作まで閉じている）と同じ思想に合わせる。

- コンテナ間通信：`mvm dns` の managed hosts ブロック（`NAME` / `NAME.mvm`）で
  直接到達する。expose を経由しない。
- 外部公開：`mvm expose` のみ。bind アドレスを明示的に選ぶ。

`dsh-gw` など特定インスタンスの構成は mvm の設計に含めない。mvm は
「インスタンスが外部に出たい場合は expose を使う」という一般的な機能だけを
提供する。

## 3. 推奨する設計

### 3.1 ホスト側（mvm の範囲外。PVE の設定）

1. 内部ブリッジを追加する。物理 NIC を割り当てない（`bridge-ports` 空）。
2. ホスト側の NAT を有効化する。
   - `net.ipv4.ip_forward = 1`
   - 内部ブリッジ → 外部ブリッジ方向の MASQUERADE
3. コンテナは内部ブリッジに DHCP または mvm の `network.ip_pool` から
   静的アドレスを受け取る。

この 3 点で「外からコンテナに届かない」状態になる。mvm のコード変更なしで
公開範囲を絞れる唯一の層であり、Docker の `docker0` + NAT に相当する。

### 3.2 mvm 側

**ネットワーク設定（`network:`）**

- `network.bridge` を内部ブリッジに向ける（新規インスタンスの既定）。
- `network.ip_pool` / `gateway` / `nameserver` を内部サブネットに合わせる。
- 既存インスタンスの移行は別途（§5）。

**expose の再定義**

- bind アドレスを `api.agent_host` 固定から、リクエストごとに選べるようにする。
  - `127.0.0.1`：ホスト内のみ（リバースプロキシや `tailscale serve` の
    バックエンド用）
  - 外部ブリッジのアドレス：LAN へ公開
- CLI：`mvm expose add INSTANCE PORT [--bind ADDR] [--as PORT] [--name LABEL]`
- API：`POST /v1/exposures` に `bind` を追加（`listen_address` カラムは
  既存なので DB スキーマ変更は不要）
- 実装：`mvm/expose.py` の `_bind_host()`（現在 `api.agent_host` を
  必須とする）を、`Exposures.add()` の引数として受ける形に変える。
  `free_port()` も bind アドレス引数を取る。
- bind アドレスの既定値は設けない。**省略はエラー**にする
  （「うっかり LAN に開いた」を防ぐため。設計原則「No hidden fallbacks」
  および「一つの操作は一つのことをする」に合わせる）。

**DNS（`mvm dns`）**

変更不要。managed hosts ブロックはインスタンスの実アドレスを配るので、
内部 IP に変わっても追随する。既存の `.mvm` 参照はそのまま動く。

**README の修正**

- 「cluster-internal only」「Nothing is exposed outside the cluster」を
  実態に合わせて書き直す。
- expose を「外部公開の唯一の手段」として位置づけ、bind アドレスの選び方を
  明記する。

## 4. 触らない箇所

- `mvm/tokens.py`：expose の分類（`expose` アクション、自インスタンスのみ）は
  そのまま。bind アドレスの選択はホスト側ネットワークの判断なので、
  エージェントトークンには開放しない（operator 専用）。
- GPU（`mvm/gpu.py`）：コンテナ内のデバイスアクセスはネットワークと無関係。
- volumes（`mvm/volumes.py`）：ホストディレクトリマウントはネットワークと無関係。

## 5. 移行

既存インスタンスは `vmbr0` 上に DHCP で乗っている。内部ブリッジへ移すには
停止と NIC 変更が必要で、アドレスも変わる。

推奨手順：

1. まず §3.1 を実施し、内部ブリッジ + NAT を用意する。
2. `network.bridge` と `network.ip_pool` を内部ブリッジに向ける。
   以降の新規インスタンスは内部に載る。
3. 既存インスタンスは 1 台ずつ、`mvm destroy` → `mvm create` で作り直すか、
   PVE 側で NIC を付け替える。**どちらを選ぶかは mvm のコード外**で、
   運用側の判断とする（`mvm` に一括移行機能は追加しない。
   設計原則「reconcile と prune は安全網であって日常運用ではない」に合わせ、
   移行を自動化する機能を持たせない）。
4. 既存の exposure（`tts-api`：`192.168.11.9:17000` → `dsh-audio:8088`）は、
   bind を明示して再登録する。
5. 外部からコンテナ IP を直接参照している箇所を、`mvm expose` 経由または
   `.mvm` 名に書き換える。これはホスト外の設定なので mvm の範囲外。

## 6. 検証

- 内部ブリッジ上のコンテナ間で `.mvm` 名による疎通が取れること。
- LAN の別機器から内部ブリッジのコンテナ IP に届かないこと。
- `mvm expose add ... --bind 外部アドレス` で LAN から届くこと。
- `--bind 127.0.0.1` で LAN からも届かないこと。
- `mvm expose add` で bind を省略するとエラーになること。
- 既存テスト：`tests/net_smoke.sh`（`agent_host="127.0.0.1"` で
  Exposure を直接検証）、`tests/bugfix_smoke.sh`、`tests/panel_scale_smoke.sh`
  の expose 関連項目を、bind 引数版に合わせて更新する。

## 7. 未確定点

- 内部ブリッジのサブネット（`10.10.0.0/24` など）と、DHCP と静的プールの
  どちらを既定にするか。
- IPv6：コンテナの IPv6（`2404:7a80:...` は LAN 側の SLAAC）は
  内部ブリッジでどうなるか。IPv6 を無効化するか、内部ブリッジで
  ULA を配るか。
- `api.agent_host`（mvm-api の TCP listen）を残すか。残すなら
  expose と同じ bind 思想に揃えるか。
- 内部ブリッジ上のコンテナから外部インターネットへの NAT を許すか
  （apt / pip のため通常是認されるが、方針として明記すべき）。
- 移行時に GPU インスタンス（`nvidia-gpu0` / `amd-igpu0` のリースを持つ）が
  停止するため、GPU リースの扱いを移行手順に含めるか。

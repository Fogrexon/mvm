# アドレス割り当て

日本語 | [English](../address-allocation.md) | [简体中文](../zh-CN/address-allocation.md)

デフォルトでは、`mvm create` はコンテナに **DHCP** のリースを取得させます。少数のゲストであれば問題ありませんが、規模が大きくなると 2 つの障害パターンがあります:

- ルーターの DHCP 範囲が枯渇する（`/24` ルーターのデフォルトである 64 リースは、スマートフォンやノート PC、コンテナですぐに使い切れます）。
- 多数のコンテナが同時に起動するとリースを奪い合い、起動が遅くなる、または起動できなくなる。

どちらもコンテナには手を加えずに解決できます。ルーターの DHCP 範囲を広げるか、mvm が自身のプールから**静的**アドレスを割り当てるようにします。

```yaml
network:
  default_ip: dhcp          # dhcp | manual | pool | CIDR
  cidr: 24
  ip_pool:
    start: 192.0.2.200   # keep OUTSIDE the router's DHCP range
    end: 192.0.2.249
    exclude: []
```

```bash
mvm create web-01 --ip pool       # static from the pool
mvm create web-02                 # DHCP (default)
mvm create web-03 --ip 192.0.2.60/24
mvm ip pool                       # usage: total / used / free + allocations
```

`default_ip: pool` を指定すると、プールがすべての新規インスタンスのデフォルトになります。アロケーターは、すでに記録されているアドレス、いずれかのゲストに設定されているアドレス、LAN 上で応答のあるアドレスをスキップし、割り当てたアドレスをインスタンスに永続化します。これにより `mvm inspect` で確認でき、`mvm ip pool` で使用状況を報告できます。

> **テンプレートの落とし穴。** 稼働中のコンテナから作成したベース LXC テンプレートには、そのコンテナの `/var/lib/dhcp/dhclient.*.leases` が含まれていることがあります。その場合、すべてのクローンが同じ古いアドレスを要求して `DHCPNAK` を受け取り、最終的に IP を持たなくなります。テンプレートを作成するときにリースファイルを消去してください（INSTALL.md のステップ 4 を参照）。この件はトラブルシューティングの表にも記載されています。

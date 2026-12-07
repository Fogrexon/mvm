# 地址分配

简体中文 | [English](../address-allocation.md) | [日本語](../ja/address-allocation.md)

默认情况下，`mvm create` 让容器获取一个 **DHCP** 租约。对于少数
客户机这没有问题，但在规模较大时有两种失败模式：

- 路由器的 DHCP 范围耗尽（路由器默认 `/24` 的 64 个租约，
  很容易被手机、笔记本电脑和容器用完），以及
- 许多容器同时启动时争抢租约，启动缓慢甚至根本无法启动。

这两个问题都无需触碰容器即可解决：要么扩大路由器的
DHCP 范围，要么让 mvm 从它自己的池中分配**静态**地址。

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

`default_ip: pool` 会让该池成为每个新实例的默认选择。分配器
会跳过已被记录、已在任一客户机上配置，或
在局域网上有应答的地址，并把该地址持久保存在实例上，这样
`mvm inspect` 能显示它，`mvm ip pool` 也能报告使用情况。

> **模板陷阱。** 由运行中容器构建的基础 LXC 模板
> 可能带有该容器的 `/var/lib/dhcp/dhclient.*.leases`。随后每个克隆
> 都会请求同一个旧地址，收到 `DHCPNAK`，最终没有 IP。构建模板时
> 请清除租约文件（参见 INSTALL.md 第 4 步）；故障排除表中
> 也涵盖了这一点。

# 安全不变量

简体中文 | [English](../security.md) | [日本語](../ja/security.md)

1. **默认使用非特权容器。** 每个配置都设置
   `unprivileged: true`；`pct create` 始终收到 `--unprivileged 1`。
2. **绝不使用通配的设备允许。** GPU 挂载会为每个设备节点生成一行
   `lxc.cgroup2.devices.allow: c <major>:<minor> rwm`，并为每个设备节点生成
   一个绑定挂载；`gpu.assert_allowlist_safe()` 会拒绝任何
   不是确切设备对的内容，因此永远不会生成 `a` 或 `*:*`。
3. **销毁会检查所有权。** `destroy` 要求 `instances` 中有一行记录，并
   重新检查该 VMID/节点上的实时容器是否仍带有 `mvm-`
   主机名前缀（防止 VMID 被复用）。`reconcile --fix` 从不
   销毁任何东西。
4. **强制卷的本地性。** 目录卷只能挂载到
   拥有该目录的节点上的容器。跨节点挂载会以
   明确的错误失败，除非 `volumes_shared: true` 声明每个节点上的
   同一路径都是共享文件系统。mvm 从不复制或移动卷数据。
5. **没有 shell。** 所有 Proxmox 调用都接收 argv 列表。
6. **访问不要求 sshd。** `enter`/`exec` 通过特权本地套接字使用 `pct enter`/`pct exec`；
   不需要客户机 ssh、密钥或密码。
7. **本地操作员没有共享机密。** 在主机上，CLI 通过 `/run/mvm/mvm.sock`
   与 `mvm-api` 通信；内核会告知守护进程调用方的
   uid（`SO_PEERCRED`），守护进程在每次请求时对照
   `/etc/mvm/operators`（或 `api.socket_groups`）检查该 uid。管理员
   令牌始终不必离开 `root 0600`。参见[访问模型](access.md)。
8. **GPU 租约**默认是 `exclusive`（每个节点 id 同一时间只有一个持有者），
   并随**运行**状态而变：`stop` 会释放该实例的租约，
   这样已停放的实例就不会阻塞其他所有 GPU 实例，而 `start` 会重新获取它
   （当独占持有者先一步获得时，会以明确的错误拒绝）。
   `shared` 模式允许多个实例持有同一个 GPU：此时硬件会被
   它们争用，这是操作员的决定（把 `gpu.mode: shared` 设为
   默认值，或按实例使用 `create --gpu-mode shared` / `gpu mode NAME shared`）。
   独占租约总是优先：它会阻止新的持有者，并且在存在共享持有者时
   请求 `exclusive` 会被拒绝。`create --no-start`
   同样不会占用 GPU。

9. **mvm 不会意外打开端口。** `mvm expose` 需要显式的
   `--bind` 地址（绝不能是 `0.0.0.0`），并且 mvm 从不编辑防火墙或 NAT
   规则。该地址能否从主机外部访问，取决于主机
   网络自身的配置。向另一台机器发布是网关
   实例的工作；实例之间通过名称互相访问
   （[网络](networking.md)）。

### PVE 9 设备直通说明

在 PVE 9 上，`pct create`/`pct set` 会依据 PVE API 模式校验选项，并
拒绝原始的 `lxc.mount.entry` / `lxc.cgroup2.*` 选项，而且 `/etc/pve` 不在
此组件的写入范围之内。因此 mvm 使用 PVE 9 原生的
`--devN path=/dev/...,mode=...` 直通来挂载 GPU 设备，它在内部写入
确切的逐设备允许列表，并在启动时把设备节点绑定到容器中。
`gpu.plan_attach()` 仍会生成规范的 `lxc.mount.entry` /
允许列表行，并且每次试运行都会打印它们，因此预期的配置
是可审计的。卷挂载使用带主机目录的 `mp[n]`，PVE 会在启动时把它渲染为
`lxc.mount.entry` 绑定挂载；对于非特权容器，卷目录会被 chown 为
`volume_uid:volume_gid`（默认 `100000:100000`）。

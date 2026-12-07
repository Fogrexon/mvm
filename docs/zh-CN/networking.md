# 网络与暴露

简体中文 | [English](../networking.md) | [日本語](../ja/networking.md)

每个实例都会在 `network.bridge`（`vmbr0`）上获得一个桥接接口和一个
地址（DHCP、`--ip` 或静态池）。实例之间通过该
网桥互相通信；mvm 在其之上添加了名称，以及一条由操作员控制的出路：

### 名称（`/etc/hosts`）

`mvm dns sync` 会向每个运行中的受管客户机写入一个受管理的块：

```
# >>> mvm names (managed by mvm, edits are overwritten) >>>
10.0.0.31	dsh-llm dsh-llm.mvm
10.0.0.32	dsh-cast dsh-cast.mvm
# <<< mvm names <<<
```

- `mvm dns ls` 打印名称 -> 地址的映射（优先使用静态 `--ip`，否则
  使用客户机通过 `hostname -I` 报告的地址）。
- `mvm dns sync [INSTANCE]` 重写该块；`create` 和 `start` 会自动
  刷新它，手动执行 `reconcile --fix` 也能保持其为最新。
- 该块有分隔符，因此 `/etc/hosts` 中的其他内容都会保留。客户机
  从不给自己命名，已停止的客户机会被跳过。
- `<name>` 和 `<name>.mvm` 都能解析，因此 `curl http://dsh-cast:7861` 可以
  在任何其他实例上工作。

不涉及 DNS 服务器、解析器更改或守护进程。

### 交互式控制台（`mvm enter`）

`mvm enter` 把你自己的终端交给客户机内的 `pct enter`——一个
交互式 shell，没有比它存活更久的会话：

```
client ──terminal fds (SCM_RIGHTS) over the operator socket──► mvm-api
                                                                  │ pty
                                                                  ▼
                                                     pct enter in the guest
```

- `mvm enter instance`（或其别名 `mvm shell`）启动一个控制台并返回
  其退出码。再次运行就会得到一个新的 shell；两次运行之间
  不会保持任何东西存活。
- 守护进程通过 `SCM_RIGHTS` 接收调用方的 stdin/stdout/stderr，在 pty 上运行
  `pct enter` 并双向转发（包括窗口大小的变化），
  因此没有字节被代理，也没有额外的延迟。
- 控制台仅限操作员套接字（文件描述符无法跨 TCP 传递）；通过
  TCP 请使用 `mvm exec`。`guest.enter` 调用会记录在操作日志中。
- 关闭终端、退出 shell 或重启 `mvm-api` 都会结束
  控制台。
- `mvm enter --dry-run` 只解析客户机并打印 `pct enter` 的 argv。

### 已发布的端口（`mvm expose`）

操作员为实例端口在主机上指定一个稳定的地址；监听器
会对每个连接重新解析客户机地址，因此重新创建的实例会保留
其已发布的端口：

```bash
mvm expose add dsh-cast 7861 --bind 127.0.0.1               # -> 127.0.0.1:17000
mvm expose add dsh-llm  8080 --bind 10.0.0.9 --as 18080     # pick the port yourself
mvm expose ls                                               # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861
```

- `--bind` 是必需的，并指明谁可以访问监听器：`127.0.0.1` 供
  主机上的代理使用，或使用外部网络上的主机地址将其发布到
  那里。没有默认值，并且 `0.0.0.0`（以及任何 IPv6 地址）会被拒绝。
- **mvm 不添加防火墙或 NAT 规则。** 暴露只是在
  主机上打开一个套接字；其他机器能否访问它，由主机自身的
  网络和防火墙决定。对于离开主机的流量，请在前面放置一个网关实例。
- 实例之间互相访问不需要暴露：通过受管理的 `/etc/hosts` 块，
  `dsh-cast:7861` 可以直接工作。
- 端口从 `api.expose.range` 分配（默认 `17000-17999`）。
- 暴露记录存储在数据库中，并在 `mvm-api` 启动时恢复；
  `mvm destroy` 会移除实例的暴露记录。
- 仅限操作员。智能体令牌不能发布端口：选择打开哪个主机
  地址是关于主机网络的决定，而不是关于实例的。

典型布局：

```
instance-a ──► dsh-cast:7861          (names, direct)
host proxy ──► 127.0.0.1:17000        (mvm expose, stable across instance recreation)
outside ──► gateway instance (Caddy) ──► instance addresses   (the only public thing)
```

# 访问模型

简体中文 | [English](../access.md) | [日本語](../ja/access.md)

谁可以做什么，以及他们如何证明自己：

| 调用方 | 传输方式 | 凭据 | 权限 |
| --- | --- | --- | --- |
| root，或主机上列在 `/etc/mvm/operators`（或 `api.socket_groups`）中的用户 | `/run/mvm/mvm.sock` | 无 - 由内核报告 uid（`SO_PEERCRED`） | 操作员（一切权限） |
| 脚本 / Web 面板 / 远程 mvm | TCP `api.host:api.port` | 管理员令牌（`/etc/mvm/token`，root 0600） | 操作员 |
| 客户机内部的智能体 | TCP `api.agent_host:api.port` | 受限范围的智能体令牌 | 令牌所允许的操作（[智能体令牌](agent-tokens.md)） |

没有需要加入的东西，也没有需要退出登录的东西。`deploy.sh` 会记录运行它的
用户；此后：

```bash
mvm token whoami            # kind=admin via=socket uid=... user=alice
mvm ls && mvm enter dev1    # no sudo, no group, no re-login

mvm operator ls             # who is allowed right now
mvm operator add bob        # ... or: sudo mvm operator add bob
mvm operator rm bob         # effective immediately
```

为什么采用这种方式而不是 `docker` 风格的组：

* **没有组就无需重新登录。** 组只会在登录时读取，因此新授予的权限
  在用户退出再重新登录之前看起来似乎没有生效，而且每台新机器
  都需要 `groupadd` + `usermod`。而这里守护进程在每次请求时读取一个小文本文件，
  因此 `mvm operator add` 在当前 shell 中、在每台机器上都能生效，
  且无需触碰 `/etc/group`。
* **可审计、可复制。** `/etc/mvm/operators` 是每行一个名称，位于
  配置旁边；它作为一个文件进入你的预置流程（Ansible、cloud-init、dotfiles
  脚本），而不是运行 `usermod` 的副作用。
* **如果你想要，组仍然可用：** `api.socket_groups: [mvm]` 同样接受
  这些组的成员（对照账户数据库检查，因此
  `gpasswd -d` 立即生效）。`socket_mode: '0660'` 则让套接字文件本身
  成为门控。

设计说明：

* **被列入名单等同于拥有管理员令牌。** 操作员可以在任何客户机内以
  root 身份执行 exec，在卷根目录下挂载主机目录，并
  直通 GPU。只添加那些你愿意授予其某个客户机 root 权限的人。
* **套接字可以连接，但并非人人可用。** `api.socket_mode:
  '0666'` 允许任何本地用户*连接*——授权在每次请求时进行，
  被拒绝的对端会收到 403 并被关闭连接。这与回环 TCP 端口的暴露程度相同，
  每个本地用户本来就可以访问该端口（并且没有令牌会被拒绝）。如果你希望文件系统
  也来把关，请设置 `0660`。
* **不再有任何东西需要 `direct` 模式。** 每条命令都通过 API：
  `logs` 是 `POST /v1/logs`，`token issue --install` / `token install-cli` 由
  守护进程完成，而交互式
  控制台（`mvm enter`/`shell`）通过 `SCM_RIGHTS` 把调用方的终端交给守护进程，
  守护进程在它所转发的 pty 上运行 `pct enter`（窗口大小调整会被转发，
  退出码会返回）。当 API 宕机时，`--mode direct` 仍作为**仅限 root** 使用的应急
  路径保留；非 root 用户则会得到确切的原因
  （API 未运行，或未被列为操作员）。
* **审计。** 每个会修改状态的请求都会连同其调用方记录在 `mvm-api` 日志中
  （`by uid=1000(alice) via socket`、`by token #12 (worker)`）；控制台会在操作日志中
  记录 `guest.enter`。
* **智能体永远得不到套接字。** 客户机没有通往 `/run/mvm` 的路径，其
  已安装的 CLI 配置固定为 `socket: ''`，并且智能体令牌根本无法访问
  控制台或操作员路由。

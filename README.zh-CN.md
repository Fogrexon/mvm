# mvm — 托管虚拟环境控制平面

简体中文 | [English](README.md) | [日本語](README.ja.md)

`mvm`（v4.0.0）用于管理 Proxmox VE 集群中的非特权 LXC 容器。

**实例**是由 mvm 拥有并跟踪的 LXC 容器。命令直接使用实例名称；`mvm exec`、`mvm enter` 和 `mvm logs` 在 VMID 能解析为 mvm 管理的实例时也接受 VMID。mvm 不拥有的容器不在范围之内。
它负责完整的生命周期（`create / start / stop / restart / destroy`）、节点
放置、资源配置、持久卷、GPU 租约、与
Proxmox 实时状态的对账、SQLite 状态数据库以及一个小型 REST API。
它还通过 `mvm enter` / `mvm exec` 为你提供进入其所管理容器的无密钥途径
（无需 sshd，无需客户机密钥）。
在节点上，操作员通过 unix 套接字使用 CLI：**无需 `sudo`、无需组，也无需
共享机密**（[访问模型](docs/zh-CN/access.md)）。实例之间通过名称相互发现
（`mvm dns`，一个受管理的 `/etc/hosts` 块）。操作员可以把实例
端口发布到自己选定的主机地址上（`mvm expose --bind`）——mvm 自身不开放任何
防火墙或 NAT 规则，因此能触达多远由主机网络决定，而网关实例是离开主机的出路
（[网络](docs/zh-CN/networking.md)）。它还附带一个**图形化 Web
面板**（`mvm panel`，boat.dev 风格的任务控制中心）。

**目录：** [安装](#安装) · [架构](#架构) ·
[配置](#配置) · [用法](#用法) · [Web 面板](#web-面板)

**参考文档**（位于 `docs/`）：[安全不变量](docs/zh-CN/security.md) ·
[访问模型](docs/zh-CN/access.md) · [REST API](docs/zh-CN/rest-api.md) ·
[智能体令牌](docs/zh-CN/agent-tokens.md) ·
[地址分配](docs/zh-CN/address-allocation.md) ·
[网络与暴露](docs/zh-CN/networking.md) ·
[对账](docs/zh-CN/reconciliation.md) ·
[运维](docs/zh-CN/operations.md) ·
[设计原则](docs/zh-CN/design-principles.md) ·
[库](docs/zh-CN/library.md) · [面板](docs/zh-CN/panel.md)

本 README 涵盖安装 mvm 并日常使用所需的内容。上面的
参考文档各自深入讲解一个方面——按需阅读，
不必全部读完。

实现仅使用 Python 3 标准库；PyYAML 是唯一的
第三方依赖。它只通过 `pct`、`pvesm`
和 `pvesh` 与 Proxmox 交互——从不编辑 `/etc/pve`、存储配置或容器
配置文件。

```
/opt/mvm/
├── README.md                 this file
├── pyproject.toml            packaging (pip install)
├── deploy.sh                 installer / upgrader for a Proxmox node
├── config.example.yaml       reference config (copied to /etc/mvm/config.yaml)
├── config.yaml               symlink -> config.example.yaml (reference only)
├── packaging/                systemd units (installed to /etc/systemd/system/)
├── tests/                    smoke scripts (bash, run against a live node)
├── bin/mvm                   CLI wrapper (installed to /usr/local/bin/mvm)
├── web -> mvm/web            panel assets, kept inside the package so a
│                             `pip install` from GitHub serves them too
└── mvm/                      the Python package
    ├── __main__.py           python3 -m mvm
    ├── config.py             YAML config, node pool, token handling
    ├── db.py                 SQLite schema, node migration
    ├── pve.py                node-aware pct / pvesm / pvesh adapter
    ├── profiles.py           resource profiles
    ├── gpu.py                per-node GPU inventory + safe attach plans
    ├── volumes.py            persistent volumes, move/restart semantics
    ├── provision.py          placement, lifecycle, guest resolution
    ├── dns.py                instance names: the managed /etc/hosts block
    ├── expose.py             port publishing (host address -> instance)
    ├── reconcile.py          cluster-wide DB ↔ Proxmox drift report and --fix
    ├── api.py                REST API (TCP + operator unix socket)
    ├── panel.py              web panel server (static + token-injecting proxy)
    └── cli.py                argparse CLI (api or direct backend)
```

安装路径：

| 路径 | 用途 |
| --- | --- |
| `/opt/mvm` | 软件包（root 所有） |
| `/usr/local/bin/mvm` | 精简包装器：`PYTHONPATH=/opt/mvm python3 -m mvm` |
| `/etc/mvm/config.yaml` | 配置（`0644`；不含机密） |
| `/etc/mvm/operators` | 谁可以无需 sudo 使用套接字（`0644`） |
| `/etc/mvm/token` | 管理员持有者令牌，`root 0600`，首次使用时生成 |
| `/run/mvm/mvm.sock` | 操作员套接字（由 `mvm-api` 创建） |
| `/etc/systemd/system/mvm-api.service` | API 服务（root，`Type=simple`，失败时重启） |
| `/var/lib/mvm/mvm.db` | SQLite 状态（模式 `0600`） |
| `/var/lib/mvm/volumes/` | 默认的卷根目录 |
| `/opt/mvm/mvm/web/` | Web 面板资源（无构建步骤，在本地提供服务，作为包数据发布；`/opt/mvm/web` 链接到此处） |
| `/etc/systemd/system/mvm-panel.service` | 面板服务（root，`127.0.0.1:8790`） |

## 安装

完整的分步指南：**[INSTALL.md](INSTALL.zh-CN.md)**（要求、配置、
构建基础 LXC 模板、第一个实例、卷、面板、
升级、卸载、故障排除）。

### 在 Proxmox 节点上（控制平面）

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

这会把代码安装到 `/opt/mvm`，把 CLI 安装到 `/usr/local/bin/mvm`，安装两个 systemd
单元，并在首次运行时根据 `config.example.yaml` 创建 `/etc/mvm/config.yaml`。
`./deploy.sh --dry-run` 会显示将要发生的更改；重新运行它就是
升级路径（`git pull && sudo ./deploy.sh --restart`）。

`deploy.sh` 还会把通过 `sudo` 运行它的用户记录为**操作员**，
这样从下一条命令起，他们就可以**无需 sudo** 使用 `mvm`——无需加入组，无需
重新登录（参见[访问模型](docs/zh-CN/access.md)）。

然后构建一个基础模板（参见 [INSTALL.md §4](INSTALL.zh-CN.md#4-构建基础-lxc-模板必需)），
并执行 `mvm create demo --profile lightweight`。

`deploy.sh` 安装的服务：

| 单元 | 作用 | 监听地址 |
| --- | --- | --- |
| `mvm-api.service` | REST API：操作员套接字（uid 认证）+ TCP（持有者令牌） | `/run/mvm/mvm.sock`、`127.0.0.1:8787` |
| `mvm-panel.service` | Web 面板（注入令牌的代理） | `127.0.0.1:8790` |

### 其他任何位置（针对远程节点的库 / CLI）

直接从 GitHub 安装——无需克隆，无需 `/etc/mvm`，无需 root：

```bash
pip install "git+https://github.com/Fogrexon/mvm.git"
```

```python
import mvm

cfg = mvm.load_config()                 # ~/.config/mvm/config.yaml when /etc/mvm is absent
with mvm.Database.open(cfg["db_path"]) as db:   # ~/.local/share/mvm/mvm.db
    print(db.counts())
```

如果需要可复现性，请固定一个修订版本：

```bash
pip install "git+https://github.com/Fogrexon/mvm.git@v4.0.0"
```

任何真正会修改集群的操作仍必须在节点上运行（它会
调用 `pct`/`pvesh`）。参见 **[docs/library.md](docs/zh-CN/library.md)**。

## 架构

两层事实来源：

* **Proxmox 是“存在什么”的事实来源。** 客户机从
  集群 API 读取（`pvesh get /cluster/resources --type vm`），节点容量来自
  `pvesh get /nodes`，存储来自 `pvesh get /nodes/{node}/storage`。
* **mvm 数据库是归属关系和租约的事实来源。** 每个
  `instances` 行记录其被放置到的节点；`destroy` 会拒绝任何
  未记录在 `instances` 中的对象；GPU 租约和卷挂载关系只存在于
  SQLite 中。

`Provisioner` 在触碰任何东西之前先构建一份完整的*计划*：节点放置、
VMID 分配、确切的 create argv、GPU 设备选项以及卷挂载
点。`--dry-run` 会打印该计划然后退出，不写入数据库，也不调用 Proxmox。
每个会修改状态的操作都会向 `operations` 追加一行（动作、目标、
节点、结果，以及包含所执行 argv 的详情）。

### 多节点模型

* 放置池是 `pvesh get /nodes` 返回的每个节点（`nodes: auto`），或
  显式的 `nodes:` 列表。`node: X` 指定单个节点。
* **放置**会过滤掉离线节点、没有 rootfs/模板
  存储的节点、无法容纳所请求的核数/内存/磁盘的节点（带有
  可配置的预留），以及（针对 GPU 请求）没有匹配 GPU 的节点。
  其余候选节点按比例空闲容量打分
  （默认为 `0.5*free_cpu + 0.3*free_mem + 0.2*free_disk`），得分最高者胜出。
  恰好只有一个在线节点时，自然就选中它。
* **所有生命周期操作都会路由到实例自己的节点**，依据是
  `node` 列：start/stop/restart/exec/destroy/config，以及卷 `mp` 的更改。
* **分发**：在本地节点（`hostname`）上，mvm 使用 `pct`；在远程节点上，它
  使用集群 API（`pvesh create /nodes/{node}/lxc/{vmid}/status/start`、
  `pvesh delete /nodes/{node}/lxc/{vmid}` 等）。远程调用是真正限定于节点的
  API 调用，而不是本地捷径。
* **交互式访问的限制**：`pct exec`/`pct enter`/`journalctl` 没有
  对应的远程 API，因此 `mvm enter`、`mvm shell`、`mvm exec` 和 `mvm logs`
  适用于**本地节点**上的客户机，而对远程节点上的
  客户机会以明确的错误拒绝（请在该节点上运行 mvm，或添加节点本地代理）。
  远程节点上的普通生命周期操作仍可通过 API 工作。
* **存储本地性**：LXC 模板必须存在于目标节点的
  `storage.templates` 存储上（各节点的 `local` 存储不共享）；放置时
  会按节点检查这一点。
* **GPU**：在本地节点上，直接检查设备节点（主/次设备号
  来自 `stat`）。在远程节点上，通过
  `pvesh get /nodes/{node}/hardware/pci`（厂商 10de/1002，显示类设备）检测 GPU 是否存在，
  挂载则使用配置的设备路径候选；PVE 会在容器启动时于所属节点上解析主/次设备号
  以及确切的 cgroup 允许列表。计划中会注明这一点
  （`resolved_on_node: true`），试运行也会对此发出警告。

### 第二个节点如何加入

在新主机上安装 Proxmox，设置唯一的主机名，然后加入现有
集群（例如在新节点上执行 `pvecm add <existing-node-ip>`，或者
根据方向使用 `pvecm create`/`pvecm add`），把 `mvm-base.tar.zst` 复制到
该节点的 `local` 模板存储中，并确保 `local-lvm`（或 `storage.rootfs`
所指定的存储）在那里存在。使用 `nodes: auto` 时无需更改 mvm 配置：
在下一次 `pvesh get /nodes` 轮询时该节点就会出现在池中，
放置会开始为它打分，新实例也可能在那里创建。现有
实例不受影响（它们仍留在其记录的节点上）。如果某个节点
可以访问但不应承载 mvm 客户机，请设置 `nodes: [pve1]` 而不是
`auto`。`mvm nodes` 会显示每个节点的容量、客户机数量、GPU 可用性，以及
放置是否会使用它。

### 数据库模式

```sql
instances(name PK, vmid UNIQUE, profile, template, gpu_id, gpu_mode,
          gpu_mem_mb, created_at, state, tags, node)
volumes(name PK, path, created_at, node)
volume_attachments(volume, instance, mount_path, PRIMARY KEY(volume, instance))
gpu_leases(gpu_id, instance, mode, acquired_at, mem_mb,
           PRIMARY KEY(gpu_id, instance))
operations(id PK, ts, action, target, result, detail)
```

旧数据库会就地迁移：添加 `node` 列，并在首次使用时用已配置/唯一的节点
回填现有行，同时删除已移除功能所对应的列。GPU 租约 id 的形式为 `<node>:<gpu-id>`（例如
`pve1:nvidia-gpu0`）；多节点支持之前的租约会自动加上前缀。

## 配置

`/etc/mvm/config.yaml` — 每个键都是可选的；默认值位于
`mvm/config.py`。已安装的参考配置对每个键都有说明。最
重要的几个：

| 键 | 默认值 | 含义 |
| --- | --- | --- |
| `nodes` | `auto` | 放置池：`auto`、单个节点名或一个列表 |
| `node` | — | 单节点别名：`node: X` 等价于 `nodes: [X]`，不做发现 |
| `mode` | `api` | CLI 后端：`api`（回退到 direct）或 `direct` |
| `db_path` | `/var/lib/mvm/mvm.db` | SQLite 状态 |
| `token_file` | `/etc/mvm/token` | API 持有者令牌，`0600` |
| `api.host` / `api.port` | `127.0.0.1` / `8787` | API 绑定地址 |
| `api.socket` | `/run/mvm/mvm.sock` | 操作员套接字（`''` 表示禁用） |
| `api.socket_operators_file` | `/etc/mvm/operators` | 谁可以使用它（[访问模型](docs/zh-CN/access.md)） |
| `api.socket_groups` | `[]` | 可选：同时接受这些组 |
| `api.socket_mode` | `0666` | `0666` = 逐请求授权，`0660` = 组门控 |
| `storage.rootfs` | `local-lvm` | 实例 rootfs 所用的存储 |
| `storage.templates` | `local` | 存放 LXC 模板的存储 |
| `template_cache_dir` | `/var/lib/vz/template/cache` | 存放已构建模板压缩包的主机目录 |
| `template` | `local:vztmpl/mvm-base.tar.zst` | 默认 LXC 模板 |
| `vmid_pool.start` / `.end` | `350` / `399` | 由 mvm 拥有的 VMID 分配范围 |
| `instance_prefix` | `mvm-` | 标记受管客户机的主机名前缀 |
| `volumes_root` | `/var/lib/mvm/volumes` | 持久卷根目录 |
| `volume_node` | 本地节点 | 拥有 `volumes_root` 的节点 |
| `volumes_shared` | `false` | 允许在共享文件系统上跨节点挂载 |
| `volume_default_mount` | `/workspace` | `volume attach` 的默认挂载路径 |
| `placement.reserve_mem_mb` / `_disk_gb` | `512` / `2` | 保持空闲的余量 |
| `placement.weights` | 0.5/0.3/0.2 | CPU/内存/磁盘打分权重 |
| `network.bridge` | `vmbr0` | 容器网桥 |
| `network.default_ip` | `dhcp` | `--ip` 的回退值：`dhcp`、`manual` 或 CIDR |
| `gpu.mode` | `exclusive` | 默认租约模式：`exclusive` 或 `shared` |
| `api.expose.range` | `17000-17999` | `mvm expose` 使用的端口范围 |
| `gpu.allow_shared` | `true` | 即使 `gpu.mode` 为 exclusive，也允许 `--gpu-mode shared` |
| `gpu.require_reservation` | `false` | 拒绝没有 `--gpu-mem` 的共享租约 |
| `gpu.usage` / `gpu.usage_timeout` | `true` / `5` | 按实例测量 VRAM（`nvidia-smi`、amdgpu fdinfo） |
| `gpu.vendors.*.vram` | 实测值 | 预留量之和可达到的 VRAM 容量（例如 `16G`） |
| `gpu.vendors.amd.memory` | `unified` | `unified`（APU：VRAM + GTT）或 `vram`（独立显卡） |
| `gpu.device_mode` | `0666` | 容器内设备节点的模式 |
| `gpu.vendors.*.candidates` / `globs` | — | 本地清单来源（执行 stat） |

配置（`profiles:`）：`lightweight` 2c/2G，`standard` 4c/8G，`heavy` 8c/24G，
`gpu` 8c/24G + 1 个 GPU，`xl` 16c/48G。每个配置定义 `cores`、`memory_mb`、
`swap_mb`、`disk_gb`、`gpu`、`unprivileged`、`features`、`description`，以及
可选的 `gpu_mem`（默认的 VRAM 预留，例如 `6G`）。

### 令牌

在 API 启动时（以及 `mvm api serve` 时），如果 `/etc/mvm/token` 不存在，就会用
`secrets.token_hex(32)` 生成它，并强制设为模式 `0600`。通过删除
该文件并重启 `mvm-api` 来轮换。本地操作员不需要它（他们使用
套接字）；它用于 Web 面板、通过 TCP 的脚本以及远程调用方。

## 用法

`mvm` 是围绕 API 的一个精简包装器（`/usr/local/bin/mvm`）。在节点上，它通过操作员套接字
与 `mvm-api` 通信，因此 root 和列在
`/etc/mvm/operators` 中的用户运行每条命令——包括 `enter`、`logs` 和
`token issue --install`——都无需 `sudo`（参见
[访问模型](docs/zh-CN/access.md)）。在客户机内部，同一个二进制文件使用受限范围的
智能体令牌。

每条命令都可自我说明：`mvm <command> [<action>] --help`。

全局选项：

| 选项 | 含义 |
| --- | --- |
| `-o, --output {table,json}` | 输出格式（默认 `table`） |
| `--config PATH` | 配置文件（默认 `/etc/mvm/config.yaml`，否则为 `~/.config/mvm/config.yaml`） |
| `--mode {api,direct}` | 单次调用的传输方式覆盖（`direct` = 进程内，仅限 root） |
| `--version`, `--help` | 版本 / 帮助 |

### 日常使用

```sh
mvm ls                        # owned instances (aliases: list, instances)
mvm nodes                     # per-node capacity, guests, GPUs, placement flag
mvm gpu list                  # GPU inventory and leases (LEASED_TO / AVAILABLE)
mvm profile list              # lightweight / standard / heavy / gpu / xl
mvm ip pool                   # static address pool usage

mvm create dev1 --profile standard
mvm create gpu1 --profile gpu --gpu nvidia-gpu0
mvm create gpu2 --profile gpu --gpu amd-igpu0 --gpu-mode shared   # share one GPU
mvm gpu mode gpu1 shared     # switch an existing instance, no restart
mvm create llm1 --profile gpu --gpu-mode shared --gpu-mem 6G   # reserve VRAM
mvm gpu usage                 # VRAM per instance: reserved vs used now
mvm gpu mem llm1 8G           # change the reservation
mvm stop dev1 && mvm gpu attach dev1 nvidia-gpu0 --gpu-mem 6G   # only while stopped
mvm gpu detach dev1           # likewise refused while dev1 is running
mvm create dev2 --profile lightweight --dry-run   # placement + argv, no changes
mvm inspect dev1
mvm start dev1
mvm stop dev1
mvm restart dev1
mvm destroy dev1 --dry-run
mvm destroy dev1

mvm enter dev1                # interactive console: pct enter on this terminal
mvm enter dev1 --dry-run      # resolve the guest and print the pct argv
mvm exec dev1 -- hostname     # one command, no ssh (mvm instances only)
mvm logs dev1 --lines 200     # journal of the container

mvm volume create data
mvm create dev3 --profile standard --volume data:/workspace
mvm volume attach data dev1              # -> /workspace (stops/mounts/starts if running)
mvm volume attach data dev1 --path /data
mvm volume attach data dev2              # moves it (auto-detach from dev1)
mvm volume detach data
mvm volume ls
mvm volume inspect data
mvm volume rm data --force

mvm dns ls                               # instance name -> address
mvm dns sync                             # rewrite the managed /etc/hosts block
mvm expose add dsh-cast 7861 --bind 127.0.0.1        # host only
mvm expose add dsh-llm 8080 --bind 10.0.0.9 --as 18080
mvm expose ls                            # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861

mvm reconcile                            # drift report (read-only)
mvm reconcile --fix                      # repair DB drift, stale leases, state
                                         # fails with a non-zero exit if a follow-up action fails
mvm reconcile --prune                    # destroy in-pool mvm-named orphans
mvm operations -n 20                     # audit log of every write
```

### 受限范围的智能体令牌

```sh
mvm token whoami                          # what this credential may do
mvm token issue worker --actions inspect,exec,logs --ttl 7d
mvm token issue worker --spawn-profile lightweight --max-children 2 --install
mvm token issue worker --actions '*' --target '*' # wildcard (operator-trusted sandbox)
mvm token ls                              # ids, owner, actions, expiry, revoked
mvm token revoke 12
mvm token install-cli dev1                # force-refresh the mvm CLI inside a guest
```

`--install` 会把新令牌连同 CLI 一起写入运行中的客户机
（仅限本地节点）。完整模型参见[智能体令牌](docs/zh-CN/agent-tokens.md)。

### 操作员

```sh
mvm operator ls                           # who may use the socket right now
mvm operator add alice                    # no group, no re-login
mvm operator rm alice
```

### 命令参考

下面的选项采用长格式；对任何动作使用 `--help` 都会显示相同的列表。

| 命令 | 选项 |
| --- | --- |
| `create NAME` | `--profile`, `--volume NAME:PATH`（可重复）, `--gpu ID`, `--gpu-mode {exclusive,shared}`, `--gpu-mem SIZE`, `--cores`, `--memory MB`, `--ip CIDR`, `--tags`, `--template`, `--onboot`, `--no-start`, `--dry-run` |
| `ls` / `list` / `instances` | — |
| `inspect NAME` | — |
| `start` / `stop` / `restart NAME` | — |
| `destroy NAME` | `--dry-run`, `--force`（清除磁盘和选项） |
| `enter [GUEST]` / `shell` | `--dry-run`（解析客户机，打印 `pct enter` argv） |
| `exec GUEST -- CMD...` | `--timeout SECONDS`, `--stdin` |
| `logs GUEST` | `--lines N` |
| `nodes` / `ip pool` / `profile list` | — |
| `gpu list` | —（显示每个持有者：`LEASED_TO` 是一个列表） |
| `gpu mode INSTANCE {shared,exclusive}` | 切换单个实例的租约模式 |
| `gpu usage` | —（按实例的 VRAM：预留量、实测用量、`over` / `unreserved`） |
| `gpu mem INSTANCE SIZE` | 设置 VRAM 预留（`6G`、`1536M`，`0` 表示取消） |
| `gpu attach INSTANCE [GPU]` | `--gpu-mode {shared,exclusive}`, `--gpu-mem SIZE`（仅限已停止的实例；租约在启动时获取） |
| `gpu detach INSTANCE` | —（仅限已停止的实例；其他直通设备保持不变） |
| `volume create NAME` | — |
| `volume adopt PATH` | `--name` |
| `volume attach NAME [INSTANCE]` | `--path`, `--shared`, `--no-restart` |
| `volume detach NAME [INSTANCE]` | `--no-restart` |
| `volume ls` / `volume inspect NAME` | — |
| `volume rm NAME` | `--force`, `--keep-directory` |
| `reconcile` | `--fix`, `--prune`（隐含 `--fix`） |
| `token whoami` / `ls` / `revoke ID` / `install-cli NAME` | — |
| `token issue NAME` | `--actions`, `--target`, `--ttl`, `--spawn-profile`, `--spawn-gpu`, `--spawn-volume`, `--spawn-template REF`, `--max-children`, `--note`, `--install` |
| `operator ls` / `add USER` / `rm USER` | — |
| `dns ls` / `dns sync [INSTANCE]` | — |
| `expose add INSTANCE PORT` | `--bind ADDR`（必需）, `--as PORT`, `--name LABEL` |
| `expose ls` / `expose rm NAME` | — |
| `template ls` | —（缓存中的 name/path/size_bytes） |
| `template build --builtin NAME` | `--name FILE.tar.zst`（默认 `mvm-NAME.tar.zst`）；在 API 主机上运行，调用方无需 sudo |
| `operations` | `--limit N` |
| `api serve` | `--host`, `--port`（systemd 运行此命令） |
| `panel` | `--host`, `--port`, `--prefix`, `--api-url` |

`create`/`destroy` 上的 `--dry-run` 会打印它将要运行的确切 argv，
包括所选节点、放置得分、被跳过的节点及
原因，以及适用时的 GPU 允许列表。

`mvm exec instance -- CMD` 运行一条命令并返回其文本 stdout/stderr，
无需 ssh，也无需客户机密钥。`--stdin` 读取本进程 stdin 的**字节**，并
把它们传给客户机命令：

```sh
mvm exec instance --stdin -- md5sum < 1MB.bin
```

负载会缓冲在内存中，并作为 exec
请求里的一个 base64 字段发送。不带 `--stdin` 时，exec 的行为与 0.7.1 中完全相同。在 0.8.0 中，exec 的
stdout/stderr 仍是文本响应，因此不保证二进制 stdout；
字节精确的双向传输将随 0.8.1 中的 `mvm cp` 提供。

### GPU 共享

GPU 由实例而不是节点租用，并且租约随运行状态而变。当租约为 `shared` 时，两个实例可以持有同一个 GPU：

```bash
mvm create llm1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm create cast1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm gpu list                  # LEASED_TO: llm1, cast1   MODE: shared, shared
mvm gpu mode cast1 exclusive  # refused while llm1 still shares it
```

- `gpu.mode`（配置）是不带 `--gpu-mode` 的 `create` 的默认值；
  `gpu.allow_shared: false` 会把一切固定为 exclusive。
- **exclusive** 持有者会阻塞所有其他人；在已有 shared
  持有者时请求 exclusive 会被拒绝（不能在运行中的实例脚下把 GPU 的共享取消）。
- `mvm gpu list` 针对*默认*模式报告 `AVAILABLE`：被
  shared 租约持有的 GPU 在 `gpu.mode: exclusive` 时显示 `no`，因为普通的
  `create` 会被拒绝——请传入 `--gpu-mode shared`（或设置默认值）。
- mvm 不会围绕 GPU 内部的争用做调度：同一块 iGPU 上的两个推理
  服务只是共享 VRAM/排队。只在可以接受这一点的场合使用 `shared`
  （搭配小模型的 iGPU，或带 MPS/MIG 的 GPU）。VRAM
  预留（见下文）能保证*大小*的诚实，而不是计算时间。

#### VRAM 预留与使用

共享租约可以预留 VRAM，并且 mvm 会测量每个实例实际
占用的量：

```bash
mvm create llm1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 10G
mvm create img1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 8G
# -> refused: 16G GPU, 10G reserved, 8G would overcommit it (free: 6G)
mvm gpu usage
# fogrex-pve:nvidia-gpu0: ...  used 5.7G / 15.9G  reserved 10G  free to reserve 5.9G
# GPU                     INSTANCE  MODE    RESERVED  USED  STATUS
# fogrex-pve:nvidia-gpu0  llm1      shared  10G       5.7G  ok
mvm gpu mem llm1 6G          # shrink (or grow, if it still fits)
```

- **预留只是记账。** 一个 GPU 的各共享持有者的预留量
  之和不得超过其显存：`create`、`start` 和 `gpu mem` 在会导致超出时
  会被拒绝。GPU 内部没有任何机制强制执行这个数字——进程
  仍然可以分配超出它的量——因此 `mvm gpu list` / `gpu usage` 会标记
  这样做的实例（`over`）。也要告知工作负载它的预算（例如 vLLM
  `--gpu-memory-utilization`、PyTorch `set_per_process_memory_fraction`）。
- exclusive 租约拥有整个 GPU；它的 `--gpu-mem` 只会被记住，
  留待以后切换为 shared 时使用。没有预留的 shared 租约不会
  被计入（`unreserved`）；`gpu.require_reservation: true` 会拒绝它。
- 预留保存在实例上：`stop` 释放租约，`start`
  以相同大小重新获取（如果期间 GPU 已被占满则会被拒绝）。
- **容量**是实测的（`nvidia-smi` 的 memory.total；amdgpu
  的 `mem_info_vram_total`，对于 `memory: unified` 的 APU 还要加上 GTT），除非
  `gpu.vendors.<vendor>.vram` 另行设定。另一个节点上的 GPU 需要在
  配置中设置 `vram`；没有容量时，预留会被记录但不会被检查。
- **用量**按进程统计，并通过 cgroup（`/lxc/<vmid>/`）归属到某个实例：
  `nvidia-smi --query-compute-apps`（CUDA 进程；仅图形的客户端只计入
  整卡总量）或 amdgpu `fdinfo`
  （需要 root，API 即以 root 运行）。主机或不归 mvm 所有的容器所使用的内存
  会单独列出。`gpu.usage: false` 会关闭该探测。
- 设备是在容器启动时挂载的，因此对运行中实例做模式切换
  只是记账上的更改——两个实例本来就已有 `/dev/kfd` 等设备。

### 卷的易用性细节

* `volume attach` 默认使用 `volume_default_mount`
  （`/workspace`）作为挂载路径。
* 挂载一个已挂载在别处的卷时，会先自动将其卸下，
  然后再挂载到新实例（报告为 `moved from`）。
* PVE 无法热移除或热添加容器挂载点，因此对**运行中**实例执行 attach/detach 时，
  会先停止它，应用 `mp[n]` 更改，再重新启动它，
  并报告 `restarted: true`。如果启动失败，配置更改会被回滚，
  容器会再次启动，命令会带着两条错误明确地失败。`--no-restart` 则拒绝执行，
  而不是循环重启运行中的容器。
* 没有按卷的配额：卷就是一个普通的主机目录，因此唯一的
  限制是它所在的文件系统。`volume inspect` 会显示源
  目录、节点、磁盘占用量和剩余空间。

## Web 面板

由 `mvm panel`（或 `mvm-panel` 服务）提供的单页控制面板：

```bash
mvm panel                       # http://127.0.0.1:8790/
mvm panel --port 8790 --prefix /mvm   # mount under a URL prefix behind a proxy
```

- **令牌永远不会到达浏览器。** 面板进程持有 API 持有者
  令牌（`/etc/mvm/token`），并在服务端把 `/api/*` 代理到 `http://127.0.0.1:8787/v1/*`。
  SPA 只与同源的 `/api` 通信。
- 视图：**概览**（带动画的 CPU/内存/rootfs 圆环、存储条、GPU 阵列
  租约、操作动态）、**实例**（卡片，start/stop/restart/destroy，
  shell 提示）、**卷**（机架视图，带 attach/detach/adopt）、**创建**
  （配置卡片 + 试运行计划预览）。
- 无构建步骤，无 CDN，不获取字体：位于
  `/opt/mvm/web/` 下的纯 ES 模块 + CSS。遵循 `prefers-reduced-motion`。
- 每约 2.5 秒轮询一次 API。

**安全**：面板在设计上不做认证，*正因为*它持有
令牌。请让它保持在回环地址上，或仅将其发布在会添加
认证的代理之后（例如要求登录的反向代理）。同源 + 仅 JSON
的防护能阻止浏览器 CSRF，但阻止不了能访问该端口的人。

请求流程、标志和端点列表参见 `docs/panel.md`。

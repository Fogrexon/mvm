# 安装 mvm

简体中文 | [English](INSTALL.md) | [日本語](INSTALL.ja.md)

`mvm` 是 **Proxmox VE** 上一次性 LXC 容器的控制平面。它是纯 Python（标准库 + PyYAML），通过 `pct`、`pvesm` 和 `pvesh` 驱动 Proxmox——它自身从不编辑 `/etc/pve`。

**实例**是由 mvm 拥有并跟踪的 LXC 容器。日常命令使用其名称；`mvm exec`、`mvm enter` 和 `mvm logs` 在 VMID 能解析为 mvm 管理的实例时也接受 VMID。

安装它包含四件事：把代码放到 Proxmox 主机上、为它提供配置、构建**一个**基础 LXC 模板，
以及启动两个小型服务（API + 可选的 Web 面板）。

---

## 1. 要求

| 项目 | 说明 |
| --- | --- |
| Proxmox VE | 8.x 或 9.x，需要节点上的 root 权限 |
| Python | 3.11+（Proxmox 自带合适的解释器） |
| PyYAML | `apt install python3-yaml` |
| 存储 | 一个带有 `rootdir` 内容类型、用于容器 rootfs 的存储（例如 `local-lvm`） |
| 模板 | 一个带有 `vztmpl` 内容类型的存储（例如 `local`） |

节点上 8.x/9.x 版本的差异值得了解：PVE 9 的 `pct stop` **没有 `--force`
标志**，并且原始的 `lxc.*` 键无法通过 `pct set` 传入。`mvm` 已经兼顾了这两点。

---

## 2. 快速开始

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

这会把软件包安装到 `/opt/mvm`，把 CLI 安装到 `/usr/local/bin/mvm`，安装两个
systemd 单元，并在 API 首次启动时生成 `/etc/mvm/token`。在创建实例之前，你还需要一个
**基础模板**（第 4 步）。

它还会把你（运行 `sudo` 的用户）记录到 **`/etc/mvm/operators`** 中。
操作员无需 `sudo` 即可运行 `mvm`：CLI 通过
`/run/mvm/mvm.sock` 与 `mvm-api` 通信，后者按 uid 对他们进行认证——不复制或
共享任何令牌，无需加入任何组，也无需重新登录：

```bash
mvm token whoami      # kind admin, via socket, user <you>
```

要添加更多操作员，在你平常的 shell 中执行（立即生效）：

```bash
mvm operator ls
mvm operator add alice
mvm operator rm alice
```

`sudo ./deploy.sh --grant alice` 在安装/升级期间起到同样作用，而
`--no-grant` 会跳过把你自己加入的步骤。成为操作员等同于持有
管理员令牌——只添加那些你愿意授予其某个客户机 root 权限的人。

---

## 3. 配置

```bash
sudo cp /etc/mvm/config.yaml /etc/mvm/config.yaml.orig   # keep the example around
sudoedit /etc/mvm/config.yaml
```

默认值已经合理；以下是你最可能修改的值：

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

> **DHCP 陷阱。** 大多数家用路由器自带的 DHCP 范围很小（通常是 64 个租约）。
> 手机、笔记本电脑和容器共用这个范围，因此它很快就会被占满，新
> 容器启动后没有地址，而 `dhclient` 会记录 `No DHCPOFFERS`。
> 你可以在路由器上扩大该范围，或者让 mvm 通过
> `network.ip_pool` + `mvm create --ip pool` 分配静态地址。`mvm ip pool` 会显示使用情况。

> **域名服务器陷阱。** 如果主机自身的解析器是桥接客户机
> 无法访问的地址（例如 VPN 提供的解析器 `100.100.100.100`，或绑定在
> `127.0.0.1` 上的 DNS 服务器），新容器内的 `apt` 每个请求都会挂起
> 一分钟。请把 `network.nameserver` 设置为客户机实际可以
> 访问的解析器（通常是你的局域网路由器）。

API 令牌会在服务首次启动时自动生成于 `/etc/mvm/token`（模式 `0600`）。
主机上的操作员不需要它（他们使用套接字）；它用于 Web 面板以及 TCP/远程调用方。配置文件
本身不含任何机密信息，因此是全局可读的（`0644`），任何本地用户都可以
据此找到套接字：授权取决于 `/etc/mvm/operators`，而不是文件
模式。

编辑后重启：

```bash
sudo systemctl restart mvm-api
mvm nodes               # should list your node(s) with capacity
```

---

## 4. 构建基础 LXC 模板（必需）

`mvm create` 从普通的 Proxmox `vztmpl` 压缩包启动容器。构建
一个，并把它放在 `template:` 所指向的位置。

**第 1 步——从现成模板创建容器**（选择你的节点上任意的 Debian/Ubuntu
模板；`pveam available` 会列出它们）：

```bash
pveam update
pveam available --section system | grep -i debian
pveam download local debian-13-standard_13.6-1_amd64.tar.zst

pct create 900 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst \
  --hostname mvm-base --cores 2 --memory 1024 --swap 512 \
  --rootfs local-lvm:8 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --start 1
```

**第 2 步——安装你的工作负载所需的软件，然后清理：**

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

**第 3 步——把它导出为模板压缩包。**

这一步是人们最容易出错的地方。**不要**在主机上挂载容器的卷再对其打包，
因为这些文件会带有主机侧的 ID（`uid+100000`），
而 `pct create` 会以 `Cannot change ownership to uid 100000` 拒绝它们。
应当改为从一个运行中的克隆*内部*导出，这样得到的是容器视角的 ID：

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

验证压缩包带有正确的 ID，并且**保留了 setuid 位**（没有
`-rwsr-xr-x` 的 `sudo` 在新容器内将无法工作）：

```bash
zstd -dc /var/lib/vz/template/cache/mvm-base.tar.zst | tar -tvf - --numeric-owner \
  | grep -E 'usr/bin/(sudo|su)$'
# expect:  -rwsr-xr-x 0/0 ...  ./usr/bin/sudo
```

如果你的模板存储不是 `local`，请调整输出路径，并相应地设置配置中的
`template:`（`<storage>:vztmpl/mvm-base.tar.zst`）。

---

## 5. 第一个实例

```bash
mvm profile list          # lightweight / standard / heavy / gpu / xl
mvm create demo --profile lightweight
mvm list
mvm enter demo            # interactive shell — no ssh, no guest keys
mvm exec demo -- hostname
mvm destroy demo
```

`mvm enter` / `mvm exec` 仅适用于 **mvm 管理的实例**；用
`pct create` 手工创建的容器不在范围之内。可以传入 mvm 名称、PVE 主机名
或 VMID。

---

## 6. 持久卷

卷是普通目录，其生命周期长于挂载它们的容器。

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

挂载到*运行中*的容器时，会先停止它，修改挂载点，再重新启动它
（PVE 无法热移除挂载点）。`--no-restart` 则会拒绝执行。

> `volumes_root` 必须位于一个**已挂载**的文件系统上。如果不是，`mvm` 会拒绝运行，
> 因为否则卷数据会悄无声息地落到根
> 文件系统上。

---

## 7. 网络：实例之间互通，以及唯一的出口

每个容器都会获得一个桥接地址；容器之间通过网桥直接
互通，这涵盖了流水线和内部 API。mvm 不代理
流量，也不触碰防火墙 / NAT 规则——这是有意为之的设计。

若要从另一台机器访问某个服务，请运行一个**网关容器**（Caddy、
nginx、Traefik），由它终结 TLS 并转发到客户机地址，并让
该网关持有面向外部的地址。只有网关可从
外部访问，因此证书和访问控制都集中在一处：

```yaml
# gateway instance's Caddyfile, inside the container
app.example.com {
    reverse_proxy dsh-cast.mvm:8080
}
api.example.com {
    reverse_proxy dsh-llm.mvm:3000
}
```

mvm 会替你处理相关的记账工作：

```bash
mvm dns sync                        # write name -> address into every instance's /etc/hosts
mvm dns ls                          # dsh-cast -> 10.0.0.32
mvm expose add dsh-cast 7861 --bind 127.0.0.1   # stable host address for one instance port
mvm expose ls
```

`mvm dns sync` 会在 create/start 时以及 `reconcile --fix` 中自动运行。

`mvm expose` 会在你传给 `--bind` 的主机地址上打开一个监听器，该参数是
必需的：`127.0.0.1` 使其仅限主机本身（前面再放代理或 SSH 隧道），
外部网络上的主机地址则会把它发布到那里。`0.0.0.0` 会被拒绝。
mvm **不会**添加任何防火墙规则，因此该监听器能触达多远取决于你主机自身的
网络和防火墙配置；向其他机器发布仍然
最好通过网关来完成。

使用 `mvm inspect <name> -o json`（字段
`guest_ip`）或 `mvm exec <name> -- hostname -I` 查找实例的当前地址。当某个实例以
新地址重新创建时，网关配置中的名称会在下一次
`mvm dns sync` 之后重新解析，因此网关配置中无需做任何更改。

## 8. Web 面板（可选但推荐）

```bash
sudo systemctl enable --now mvm-panel
```

→ 在主机上访问 `http://127.0.0.1:8790/`。面板进程持有 API 令牌，
并在服务端代理 `/api/*`，因此令牌永远不会到达浏览器。

通过 SSH 隧道从另一台机器访问它（不增加额外暴露面）：

```bash
ssh -L 8790:127.0.0.1:8790 root@your-pve
# then open http://127.0.0.1:8790/
```

或者把它发布在你自己的带认证的代理之后。如果你的代理会剥离一个路径前缀，`mvm panel --prefix /mvm`
会把 UI 挂载在该路径前缀之下。参见
[docs/panel.md](docs/zh-CN/panel.md)。

> 面板**在设计上不做认证**（它代表你向 API 进行认证）。请让它保持在回环地址上，或置于对用户进行认证的代理之后。

---

## 10. 升级

```bash
cd /root/mvm-src && git pull
sudo ./deploy.sh --restart
```

`deploy.sh` 会重新安装代码、单元和 Web 资源；它**不会**触碰
`/etc/mvm/`（配置 + 令牌）或 `/var/lib/mvm/mvm.db`。它还会刷新每个正在运行的实例内的
mvm CLI（只要其副本比主机上的旧）（实例运行
各自的副本，因此升级必须同步到它们），并报告哪些已更新。

## 11. 卸载

```bash
sudo systemctl disable --now mvm-panel mvm-api
sudo rm -f /etc/systemd/system/mvm-{api,panel}.service
sudo systemctl daemon-reload
sudo rm -rf /opt/mvm /usr/local/bin/mvm /run/mvm
# decide for yourself:
#   /etc/mvm/           config.yaml + token + operators
#   /var/lib/mvm/       database + volumes  (contains your data!)
```

在删除数据库之前，先销毁 `mvm` 拥有的容器（`mvm ls`，然后 `mvm destroy <name>`）。
之后残留的任何内容都会由
`mvm reconcile --prune` 报告（否则它们仍会看起来像 mvm 的客户机）。

---

## 12. 故障排除

| 症状 | 原因 / 修复 |
| --- | --- |
| `unable to create CT … Cannot change ownership to uid 100000` | 模板压缩包带有主机侧的 ID——请按第 4 步中在容器内部导出的方法重新构建 |
| 新容器没有 IP，出现 `No DHCPOFFERS received` / `DHCPNAK` | 模板带有来自其构建源容器的过期 `/var/lib/dhcp/dhclient.*.leases`，因此每个克隆都会索要那个旧地址。构建模板时请清除租约文件（第 4 步） |
| 新容器内出现 `sudo: must be owned by uid 0 and have the setuid bit set` | 压缩包丢失了 setuid 位；用第 4 步中的 `tar -tvf` 命令检查 |
| 新容器无法访问网络 / `apt` 挂起 | `network.nameserver` 指向了客户机无法访问的解析器（VPN DNS、`127.0.0.1`） |
| `no node can host this instance: … insufficient memory` | 放置正确地拒绝了该请求；释放内存，或扩大 `vmid_pool` / 添加节点 |
| 磁盘消失后，`store-bulk` 类存储报告的是根文件系统的大小 | 在该存储于 `/etc/pve/storage.cfg` 中的配置段里添加 `is_mountpoint <path>`；`mvm` 对 `volumes_root` 做了等效的防护 |
| `pct stop: Unknown option: force` | PVE 9 移除了它；`mvm` 已处理 |
| `mvm gpu list` 显示某个 GPU 空闲，但显然有容器在使用它 | 租约丢失了（客户机在 mvm 之外启动，或某次 `start` 失败）：`mvm reconcile --fix` 会在不重启的情况下重新获取它 |
| `mvm reconcile --prune` 列出了你想保留的容器 | 它以 mvm 命名、位于 `vmid_pool` 内且不在数据库中：要么显式地清理它，要么把它重命名为不带 `mvm-` 前缀 |
| 面板显示“offline” | `mvm-api` 已停止，或令牌文件不可读：`systemctl status mvm-api`、`ls -l /etc/mvm/token` |
| `uid 1000(you) is not an mvm operator on this host` | 由某位操作员运行 `mvm operator add you`（或 `sudo mvm operator add you`）；无需重新登录 |
| `permission denied on /run/mvm/mvm.sock` | 设置了 `api.socket_mode: '0660'`，而你不属于任何 `api.socket_groups`：请改用 0666，或添加一个组 |
| `/run/mvm/mvm.sock does not exist` | `mvm-api` 没有运行（或版本早于此发行版）：`sudo systemctl restart mvm-api` |
| `mvm enter` 提示控制台需要操作员套接字 | 你是通过 TCP 与 API 通信的（在客户机内，或 `api.socket: ''`）；请在那里使用 `mvm exec` |

诊断：

```bash
mvm reconcile            # DB vs. live Proxmox drift, ownership, stale leases
mvm reconcile --prune     # destroy in-pool mvm-named guests with no DB row
mvm nodes
mvm operations           # audit log of every write
journalctl -u mvm-api -n 100
journalctl -u mvm-panel -n 100
```

---

## 13. 安全说明

- `mvm` 创建的容器默认是**非特权**的，并且从不获得
  通配的设备允许列表；GPU 是通过显式的逐设备
  `c <major>:<minor>` 允许列表挂载的。
- API 绑定在 `127.0.0.1:8787` 上，并要求持有者令牌。只能通过
  能保持其私有的方式暴露它（SSH 隧道、VPN、带认证的
  代理）。
- `mvm` 拒绝销毁任何不归它所有的内容，并且 `reconcile --fix` 从不
  删除 Proxmox 客户机。
- 切勿提交 `/etc/mvm/token` 或你真实的
  `config.yaml`——`.gitignore` 已经排除了 `*.token`、`*.db` 和
  `config.yaml`。

---

## 14. 将 mvm 用作库（其他机器）

该软件包可以通过 `pip` 安装，并且可以在任何 Python 3.11+ 机器上导入，
不限于 Proxmox 节点：

```bash
pip install /opt/mvm              # console scripts: mvm, mvm-panel
python -c 'import mvm; print(mvm.__version__)'
```

当 `/etc/mvm` 不可用时，配置和 SQLite 注册表会按用户解析
（`$XDG_CONFIG_HOME/mvm/config.yaml`、`$XDG_DATA_HOME/mvm/mvm.db`），因此
`import mvm` 在没有 root 且无需任何设置的笔记本电脑上也能工作。真正会修改基础设施
的操作仍必须在节点上运行。

有关 API，请参见 [`docs/library.md`](docs/zh-CN/library.md)：公共对象
（`Database`、`Provisioner`、`Volumes`、`Pve`）、惰性
子模块布局，以及嵌入式 API/面板入口点。

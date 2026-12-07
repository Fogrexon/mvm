# 将 mvm 用作库

简体中文 | [English](../library.md) | [日本語](../ja/library.md)

`mvm` 是一个普通的可导入 Python 包：无构建步骤，无已编译的
扩展，并且恰好只有一个第三方依赖（`PyYAML`）。CLI、REST
API 和 Web 面板都是建立在你可以自己驱动的同一批对象之上的
薄层。

本页讲的是在**另一台机器上、从另一个 Python 程序**中使用 `mvm`，
而不是运行 Proxmox 控制平面。

---

## 1. 安装

从源码检出安装（这也是 `/opt/mvm` 的布局）：

```bash
pip install /opt/mvm              # or: pip install .
pip install -e /opt/mvm           # editable, for hacking
```

或者构建一个可分发的 wheel，并把它复制到任何地方：

```bash
pip install build && python -m build   # -> dist/mvm-<version>-py3-none-any.whl
pip install dist/mvm-*.whl
```

这样你就得到了该包、`mvm` 控制台脚本、`mvm-panel`，以及位于
`site-packages/mvm/web/` 下的面板资源。

如果你不想安装任何东西，`PYTHONPATH` 也可以——`/usr/local/bin/mvm`
就是这么做的：

```bash
PYTHONPATH=/opt/mvm python3 -c 'import mvm; print(mvm.__version__)'
```

要求：Python 3.11+、`PyYAML>=6`。导入该包**不需要** Proxmox；
只有真正与节点通信的操作才需要 `pct`/`pvesh`。

---

## 2. 配置和状态从何而来

没有任何东西被硬编码到特定的主机、用户或路径。解析顺序：

**配置文件** — `mvm.default_config_path()`

1. `$MVM_CONFIG`
2. `/etc/mvm/config.yaml`（如果存在且可读）
3. `$XDG_CONFIG_HOME/mvm/config.yaml`（默认 `~/.config/mvm/config.yaml`）
4. `/etc/mvm/config.yaml`，作为错误消息中的回退*名称*

文件缺失不算错误：`load_config()` 会在底层合并默认值，
因此 `import mvm; mvm.load_config()` 总会返回一个完整的映射。特定于
Proxmox 的默认值（`storage.rootfs: local-lvm`、`network.bridge: vmbr0`、
`nodes: auto`）只是默认值——请在你的配置中覆盖它们。

**状态存储（SQLite）** — `mvm.default_db_path()`

1. 当该目录存在且可写时，使用 `/var/lib/mvm/mvm.db`
2. 以 root 身份运行时使用 `/var/lib/mvm/mvm.db`（首次使用时创建）
3. 否则使用 `$XDG_DATA_HOME/mvm/mvm.db`（默认 `~/.local/share/mvm/mvm.db`）

因此在没有 `/etc/mvm` 且没有 root 的笔记本电脑上，一切都落在你的主
目录下，开箱即用。

---

## 3. 读取状态（在任何地方都可用）

注册表是普通的 SQLite，是*归属关系*（mvm 可以销毁哪些
客户机）、卷挂载关系、GPU 租约和操作日志的事实来源。
读取它完全不需要访问 Proxmox：

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    print(db.counts())                       # {'instances': 13, 'volumes': 13, ...}
    for inst in db.list_instances():
        print(inst["name"], inst["vmid"], inst["node"])
    for vol in db.list_volumes():
        print(vol["name"], vol["node"])
    for op in db.list_operations(limit=20):
        print(op["ts"], op["action"], op["target"], op["result"])
```

模式会在打开时就地迁移，因此旧数据库会被自动升级
（并且只读使用永远不会因迁移错误而失败）。

---

## 4. 驱动控制平面

CLI 使用的对象都是公开的：

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    pve = mvm.pve.Pve()                      # thin wrapper around pct/pvesh/pvesm
    volumes = mvm.volumes.Volumes(cfg, db, pve)
    prov = mvm.provision.Provisioner(cfg, db, pve)

    print(prov.default_node())               # placement / nodes: auto
    print(prov.nodes_overview())             # per-node capacity
    print(volumes.owner_node())              # node holding volumes_root
```

| 模块 | 用途 |
| --- | --- |
| `mvm.config` | 配置加载、默认值、`*_settings()` 规范化函数 |
| `mvm.db` | SQLite 注册表（`Database`）、迁移、操作日志 |
| `mvm.pve` | `pct` / `pvesh` / `pvesm` 包装器，外加节点和客户机发现 |
| `mvm.provision` | `Provisioner`：创建、启动、停止、销毁、放置 |
| `mvm.volumes` | `Volumes`：绑定挂载到容器中的主机目录 |
| `mvm.gpu` | 硬件清单与租用 |
| `mvm.tokens` | 受限范围的 API 令牌 |
| `mvm.reconcile` | 数据库与 Proxmox 之间的漂移检测 |
| `mvm.dns` | `Hosts`：为实例命名的受管理的 `/etc/hosts` 块 |
| `mvm.expose` | `Exposures`：转发到实例中的主机监听器 |

**子模块是惰性导入的。** `import mvm` 开销很小且没有副作用；
`mvm.volumes`（或任何其他子模块）在首次属性访问时才会被导入，因此你只为
用到的部分付出代价。`mvm.__all__` 中的每个名称都可以直接使用。

---

## 6. 嵌入式 API / 面板

这两个服务器都是可导入的，因此你可以在进程内运行它们（测试、预览
环境、另一个前端入口）：

```python
import mvm

cfg = mvm.load_config()
mvm.api.serve(cfg, host="127.0.0.1", port=8787)      # REST API
mvm.panel.main(["--host", "127.0.0.1", "--port", "8790"])
```

面板资源按以下顺序查找，因此 wheel 安装无需任何
配置即可工作：

1. `<package parent>/web` — 源码检出，`/opt/mvm`
2. `<package>/web` — 已安装的包数据
3. `<sys.prefix>/share/mvm/web`
4. `/usr/local/share/mvm/web`

`$MVM_PANEL_ROOT` 会覆盖一切。

---

## 7. 哪些仍然需要 Proxmox 节点

任何修改基础设施的操作都会调用 `pct`、`pvesh` 或 `pvesm`，因此
需要**在节点上以 root 身份**运行：创建/启动/停止/
销毁客户机、挂载卷（绑定挂载位于 `/etc/pve` 中）、
构建模板、GPU 直通。注册表、配置、令牌
处理、名称校验和 HTTP 客户端与主机无关。

对于运行在笔记本电脑上的工具，一种有用的划分是：在本地读取注册表，
并从节点驱动更改（通过 `mvm exec` 或 REST API）。

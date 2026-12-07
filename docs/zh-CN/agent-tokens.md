# 智能体令牌

简体中文 | [English](../agent-tokens.md) | [日本語](../ja/agent-tokens.md)

mvm 有一个**管理员**令牌（`/etc/mvm/token`）。它可以做任何事，因此绝不能
被复制进容器：在那里运行不受信任代码的智能体可能会
销毁所有实例、租用 GPU 并删除卷。

**智能体令牌**是为单个实例签发的，并且刻意设计得很弱。它与
boat.dev 的沙箱内受限范围密钥是同一个思路：一组动作加上一组
沙箱，默认拒绝，并且 `delete` 仅限于该令牌
自己创建的子实例。

对于单个受操作员信任的沙箱（此处称为 **agent**），动作集合和
目标集合可以放宽为通配符 `*`，它授予所有动作——
包括后续版本新增的动作——并作用于每个实例：

```bash
mvm token issue agent --actions '*' --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-profile heavy --spawn-profile xl --spawn-gpu \
    --spawn-volume apps --spawn-volume models \
    --max-children -1 --install
```

```bash
mvm token issue agent --actions inspect,exec,start,stop,restart,logs \
    --ttl 30d --install                 # self only
mvm token issue agent --target web ...             # may also operate web
mvm token issue agent --target '*' ...             # every instance, now and later
mvm token issue agent --actions '*' ...            # wildcard
mvm token issue agent --spawn-profile lightweight --max-children 2 ... --install
mvm token issue agent --spawn-profile gpu --spawn-gpu \
    --spawn-volume models --max-children 2 ... --install   # GPU + data disk
mvm token issue agent --spawn-profile lightweight \
    --spawn-template local:vztmpl/mvm-desktop-light.tar.zst \
    --max-children 2 ... --install          # also needs the config gate
mvm token issue agent --spawn-profile standard --max-children -1 ... --install
                                    # -1 = unlimited children (stored as 0)
mvm token ls
mvm token revoke 6
```

`--install` 会把凭据写入运行中的实例（本地节点）：

| 路径 | 内容 |
| --- | --- |
| `/etc/mvm/agent-token` | 令牌，模式 0600 |
| `/etc/mvm/agent.env` | `MVM_API_URL`、`MVM_INSTANCE`、`MVM_AGENT_TOKEN_FILE` |
| `/usr/local/bin/mvm-remote` | `mvm-remote METHOD PATH [JSON]` — curl 包装器 |

```bash
# inside the container
mvm-remote GET  /v1/auth/whoami
mvm-remote POST /v1/instances/web/exec '{"command":["hostname"]}'
mvm-remote POST /v1/instances '{"name":"agent-t1","profile":"lightweight"}'
mvm-remote DELETE /v1/instances/agent-t1
```

### 令牌可以做什么、不可以做什么

| 允许 | 拒绝 |
| --- | --- |
| `inspect` 其自身的实例（以及子实例/目标） | 令牌管理：`/v1/tokens`（签发/吊销） |
| 在其自身、其子实例、其 `--target` 中执行 `exec` | 在其既不拥有也不以之为目标的实例中执行 exec |
| 对这些实例执行 `start` / `stop` / `restart` / `logs` | 停止/重启/删除**其自身** |
| `create`（配合 `--spawn-profile` + `--max-children`） | 操作员未允许的配置 |
| `delete` **仅限其自己的子实例**（`delete-own`） | 触碰其他令牌的子实例 |
| `volumes`：创建/收编/挂载/卸下/移除主机卷 | 挂载到其不拥有的卷目标上 |
| `templates`：在服务端构建内置 LXC 模板（`mvm template build`）- 节点 root | 自定义预置脚本；删除缓存的模板（仅限主机管理员） |
| `tokens`：**为其所拥有的实例**签发/吊销令牌，并限定在其自身权限之内 | 为其不拥有的实例签发，或授予超过其所持有的权限 |
| — | 发布端口（`mvm expose` 仅限操作员：它会打开一个主机地址） |
| 只读的 `nodes` / `gpus` / `profiles` / `guests` / `operations` / 只读的 `reconcile` | |
| 当 `api.spawn.allow_gpu` 开启时的 `--spawn-gpu` | 没有授权的 GPU，或配置门控关闭时的 GPU |
| 对 `api.spawn.allowed_volumes` 中的名称使用 `--spawn-volume NAME` | 任何其他卷，以及任何未授予该令牌的卷 |
| 对 `api.spawn.allowed_templates` 中的引用使用 `--spawn-template REF` | 未授予该令牌的模板，或主机配置未允许的模板（配置为空 = 任何人都不得选择） |
| `*`（通配动作）= 以上全部，以及未来的动作 | 仍然不可：自我停止/自我删除、`reconcile --fix` |

即使是 `*` 令牌，仍有两道护栏：它不能停止/重启自己的实例
（里面将不再有任何东西能把它重新启动），也不能删除
自己。这两者是仅有的“无法回头”的情形；操作员的
管理员令牌可以从主机上执行它们。

`templates` 这项授权触及的是节点 root，而不仅仅是 Proxmox
对象：构建模板会写入模板缓存，并以 root 运行的 API 身份执行 `pct create`，
因此位于 unix 套接字上的操作员（uid 认证）在调用方一侧无需 sudo；
智能体令牌则需要 `templates` 动作。只把它授予
已经被节点所信任的实例，绝不要授予运行
不受信任代码的沙箱。通配符 `*` 包含它。

### 新实例自动获得的令牌

无需任何人把密钥交给实例：当容器被创建时（以及在每次
`start` 时，如果客户机还没有令牌文件），`mvm.agent.provision()` 就会运行，
并把凭据和 CLI **写入**客户机内部：

| 步骤 | 发生的事情 |
| --- | --- |
| 令牌 | 仅为该实例签发：没有 `targets`，永不过期 |
| `/etc/mvm/agent-token` | 令牌，模式 0600，归客户机的第一个普通用户（`api.agent_user`）所有 |
| `/etc/mvm/agent.env` | `MVM_API_URL`、`MVM_INSTANCE`、`MVM_AGENT_TOKEN_FILE` |
| `/etc/mvm/config.yaml` | 指向该令牌文件的 API 模式配置 |
| `/usr/local/bin/mvm` + `/usr/local/lib/mvm` | CLI 本身（外加从主机内置的 PyYAML） |

因此在全新的实例内部，`mvm ls`、`mvm exec ...` 和 `mvm token whoami` 开箱即用。
它是幂等的（有效令牌会保留，只刷新 CLI），并且当实例以相同名称重新创建、
而旧令牌文件已不存在时，它会清退过期的行。运行到这一步时容器已经启动，
因此引导失败不会被隐藏，也不会被变成一个虚假的创建失败：它会
在 `operations` 中记录为 `token.provision failed`，以 `agent.error` 返回，
并由 CLI 以警告形式打印。

**自动令牌获得哪些权限**

| 实例的创建者 | 令牌 |
| --- | --- |
| 操作员（管理员令牌） | `api.agent_actions` - 默认为 `inspect, exec, start, stop, restart, logs`；没有 `create`，没有卷，没有目标 |
| 另一个令牌（例如在 agent 内部执行 `mvm create agent-worker-1`） | *创建者*令牌的权限，并像显式委托那样被精确限定：相同的动作、相同的派生配置/GPU/卷、`max_children` 不更高、`ttl` 不更长——并且**没有目标**（子实例对其相邻实例没有发言权） |

`api.child_inherit: false` 会把第二行切换为严格的最小权限：派生的
实例获得 `api.agent_actions`，与操作员创建的实例相同，因此实例派生出的任何东西
都不能自行派生、签发令牌或移动卷，除非你随后用
`mvm token issue` 授予它。无论哪种方式，子实例都不可能超过
创建它的令牌，并且 `api_tokens.parent_token` 会记录签发者。

`create` 本身默认拒绝：令牌只有在签发时带有
`create` / `--spawn-profile` / `*` 时才携带它。自动令牌从不包含 `create`，
除非其创建者拥有它。

### 保持客户机内的 CLI 为最新

实例运行着它自己的一份 mvm，因此主机升级否则会让智能体
留着旧的 CLI（缺少 `mvm dns`、`mvm expose` 等）。控制平面会
让它保持同步：

- `create` 和 `start` 会安装 CLI 并写入 `/usr/local/lib/mvm/VERSION`。
- `reconcile --fix`（手动）会读取每个运行中
  客户机里的该标记，并只在不同时重新安装。
- `./deploy.sh --restart` 在升级结束时做同样的事，并打印
  哪些实例已刷新（`guest CLI refreshed: dsh: 0.5.0 -> 0.7.0`）。
- `mvm token install-cli instance` 可手动强制刷新。

比较操作是每个运行中的客户机一次 `cat`，因此该定时器开销很低。

### 委托：实例可以签发其子实例所需的密钥

带有 `tokens` 动作的智能体令牌可以为其所拥有的实例签发和吊销令牌——
即它自己、其 `--target` 以及它所创建的子实例。
智能体令牌通过 `*` 拥有它，因此实例无需主机上的操作员，
就能引导自己的实例：

```bash
# inside agent
mvm token ls                                   # only tokens it owns
mvm token issue agent-worker-01 --actions inspect,exec,logs --ttl 7d --install
mvm token revoke <id>
```

委托从不提权——子令牌会被限定在签发者自己的授权之内：

| 字段 | 限定 |
| --- | --- |
| `actions` | 必须是签发者动作的子集（`*` 仅来自 `*` 令牌） |
| `targets` | 签发者所拥有的实例；`*` 仅来自带有 `targets '*'` 的令牌 |
| `spawn_profiles` | 签发者的派生配置与 `api.spawn.allowed_profiles` 的子集 |
| `spawn_gpu` | 仅当签发者自己持有 GPU 授权时 |
| `spawn_volumes` | 签发者的派生卷的子集 |
| `spawn_templates` | 签发者的派生模板的子集（解析为卷 ID 之后再比较） |
| `max_children` | 至多为签发者自己的额度（不能通过 `-1` 升级） |
| `ttl` | 以签发者的剩余生命周期为上限，因此子令牌永远不会比其父令牌活得更久 |

签发者记录在 `api_tokens.parent_token` 中（0 = 由管理员
令牌签发）以及操作日志中，因此可以追溯整条密钥链。

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "SELECT id,instance,actions,parent_token,revoked FROM api_tokens WHERE parent_token<>0;"
```

派生限制来自 `api.spawn`（`allowed_profiles`、`max_children_cap`、
`max_cores`、`max_memory_mb`、`name_prefix`）；令牌自己的 `--spawn-profile`
/ `--max-children` 会与这些上限取交集。子实例默认命名为
`<parent>-<suffix>`，并带有 `instances.created_by_token`。

`--max-children -1` 表示*不限制*（在 `api_tokens` 中存为 `0`），并且
`api.spawn.max_children_cap: 0` 会禁用配置侧的上限。两者都为 0 时，
仅剩的上限是 `vmid_pool`、IP 池和主机容量。无需重新签发即可放宽
现有令牌（避免丢失明文）：

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "UPDATE api_tokens SET max_children=0 WHERE id IN (37,38);"
sudo systemctl restart mvm-api     # required after config.yaml changes
```

硬件授权有双重门控：配置是硬上限，令牌在其内进一步收窄。
两者默认都是拒绝，因此仅在配置中启用 `allow_gpu` **并不会**让
现有令牌获得 GPU：

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, gpu]  # `gpu` profile for GPU instances
    allow_gpu: true                                # config gate
    allowed_volumes: [models]                      # volume names a token may attach
    allowed_templates: [mvm-desktop-light.tar.zst] # template refs a token may pick
    max_memory_mb: 24576                           # gpu profile default memory
```

模板以同样的方式受到双重门控：带 `--spawn-template REF` 签发的令牌
只能选择 `api.spawn.allowed_templates` 也列出的模板；双方都会先用
`template_volid()` 解析，因此裸文件名和完整卷 ID 都能匹配。
如果任一列表为空，传入 `--template` 的智能体仍然会收到旧的
`403 a spawn token cannot choose a template`。设置服务端的列表，
然后重新签发（或更新）令牌，即可让智能体选择 DESKTOP/BROWSER 镜像。

### 示例：操作员级别的智能体沙箱

当某个沙箱（此处为 `agent`）像操作员一样受信任时，它的令牌可以携带
`actions=*`、`targets=*`、所有配置、所选的卷、`--spawn-gpu`，以及
不限数量的子实例：

```bash
mvm token issue agent --actions '*' --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-gpu --spawn-volume models --max-children -1 --install
mvm token ls | awk '$2=="agent" && $NF=="no"'   # find the live row
mvm token whoami                                 # from inside agent
```

配置侧（`/etc/mvm/config.yaml`）：

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, heavy, gpu, xl]
    max_children_cap: 0     # 0 = the token's own --max-children is the only limit
    max_cores: 0            # 0 = no cap
    max_memory_mb: 0        # 0 = no cap
    allow_gpu: true
    allowed_volumes: [models, data]
    name_prefix: true
```

`name_prefix: true` 会让子实例保持命名为 `agent-*`；这是一条整洁性规则，而不是
安全规则。

> 带有 `targets='*'` / `volumes` 的令牌可以移动主机卷：对一个已经挂载在别处的卷执行 `mvm volume attach`
> 会**先把它从那里卸下**。
> 其他客户机在使用的卷，请使用 `--shared` 挂载（或者根本不要挂载）。

已注册的卷必须位于 `volumes_root` 或某个
`volumes_extra_roots` 之下。位于 `volumes_root` 之外的目录（例如
`/mnt/data` 这样的数据盘）绝不会被 mvm 执行 chown，也绝不会被
`mvm volume remove` 删除；它们只会失去注册。

```bash
mvm volume adopt /mnt/data/models --name models  # needs volumes_extra_roots: [/mnt/data]
mvm create demo-gpu --profile gpu --volume models:/models   # operator path
```

### 为什么 API 在网桥上监听

容器无法访问 `127.0.0.1`，因此 `api.agent_host` 会在网桥地址上
增加第二个监听器，使用相同的令牌检查：

```yaml
api:
  host: 127.0.0.1          # the host itself (and any proxy you run)
  agent_host: 192.0.2.9    # containers reach this one
```

两个监听器共用同一个处理器；管理员令牌仍然只存在于
主机上，而你在其前面运行的代理继续指向回环
监听器。

> `mvm-api.service` 必须以 `UMask=0022` 运行，而不是 `0077`。Proxmox 以映射后的 uid 解压
> 非特权 rootfs，因此使用 `0077` 时，`/var/lib/lxc/<vmid>`
> 目录会被创建为不可读，`pct create` 会以
> `tar: ... Cannot open: Permission denied` 失败。

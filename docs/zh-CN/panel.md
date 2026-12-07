# mvm 面板

简体中文 | [English](../panel.md) | [日本語](../ja/panel.md)

这是为 `mvm` 打造的单页、深色“任务控制”风格 Web UI，由一个仅使用标准库的小型
Python 进程提供服务，该进程还代理 REST API，**并在服务端注入
持有者令牌**。浏览器永远不会收到该令牌。

```
browser ──HTTP──▶ mvm/panel.py (127.0.0.1:8790, root)
                     ├── static  → web/   (index.html, css/, js/, favicon.svg)
                     ├── /healthz → "ok"
                     └── /api/*  → http://127.0.0.1:8787/v1/*  + Authorization: Bearer ***
```

## 文件

| 路径 | 用途 |
| --- | --- |
| `mvm/panel.py` | 静态文件服务器 + 注入令牌的 API 代理（仅标准库） |
| `web/index.html` | SPA 外壳、导航、内联图标精灵图 |
| `web/css/base.css` | 令牌、背景层、顶栏、页脚、布局 |
| `web/css/components.css` | 玻璃面板、按钮、标签、圆环、提示、模态框、字段 |
| `web/css/views.css` | 概览 / 实例 / 卷 / 创建的布局 + 断点 |
| `web/js/app.js` | 哈希路由、轮询循环、外围界面（状态、同步） |
| `web/js/api.js` | 同源 fetch 客户端（`<base>/api/...`） |
| `web/js/store.js` | 共享状态 + 刷新钩子 |
| `web/js/ui.js` | DOM 辅助函数、提示、模态框、焦点陷阱、剪贴板 |
| `web/js/format.js` | 字节/百分比/时间格式化、圆环 + 数字补间动画 |
| `web/js/bg.js` | canvas 星空背景（隐藏 / 减少动效时暂停） |
| `web/js/views/*.js` | 概览、实例、卷、创建 |
| `packaging/mvm-panel.service` | systemd 单元（root、回环、已加固） |
| `tests/panel_smoke.sh` | 针对运行中面板的端到端冒烟测试 |

无构建步骤，无 npm，无 CDN，无 Web 字体。浏览器加载的一切都来自
`web/`。

## 安全模型

API 令牌位于 `/etc/mvm/token`（模式 `0600`，root）。`mvm-api.service`
要求每个请求都带有它；面板以 root 身份运行，因此可以读取该文件，并
把它附加到每个被代理的调用上：

* **永远不会发送给浏览器。** 没有任何路由、请求头、错误消息或日志行
  包含该令牌。`/api/*` 的响应是 API 自己的 JSON，原样不变。
* **每次请求读取，按 stat 签名缓存。** 轮换 `/etc/mvm/token`
  （API 也会在每次请求时重新读取它）后，会在下一次被代理的调用时生效，
  无需重启面板。
* **仅限同源。** 带有 `Origin` 请求头、且其主机
  与请求的 `Host` 不匹配的 `/api/*` 请求会被以 `403` 拒绝。这可以阻止任意
  网站通过“简单”的跨源 POST 来驱动面板。
* **写入必须是 JSON。** 对 `/api/*` 的 `POST`/`PUT`/`PATCH` 要求
  `Content-Type: application/json`（否则返回 `415`）。这会迫使跨源写入
  发起 CORS 预检，而面板从不应答预检。
* **默认回环。** 绑定 `127.0.0.1:8790`；systemd 单元另外使用
  `ProtectSystem=strict`、`ProtectHome=yes`、`NoNewPrivileges=yes`。
* **令牌从不写入日志。** 启动时只记录路径；请求日志包含
  方法、路径、状态和耗时。

这**不会**给你提供的是：面板没有用户账户或会话。
任何能够向监听地址打开 TCP 连接的东西都可以驱动 mvm。
请让它保持在回环地址上，并在其前面放置带认证的反向代理（例如
该反向代理），以便需要远程访问时使用——UI 对路径前缀友好（见
下文），并把代理自身的认证放在它前面。

路径遍历通过把每个请求解析到 `web/` 之下并拒绝
其之外的任何内容来阻止；目录列表被禁用；缺失的资源会返回
JSON 404。

## HTTP 接口面

| 路由 | 行为 |
| --- | --- |
| `GET /` | `web/index.html`（`no-cache`、CSP、`nosniff`） |
| `GET /<asset>` | 来自 `web/` 的静态文件，`ETag` + `Cache-Control: public, max-age=300` |
| `GET /healthz` | `ok`（纯文本，`no-store`）— 存活探针 |
| `* /api/<path>` | 代理到 `<upstream>/v1/<path>` 并添加持有者令牌；响应为 `no-store` |

上游的状态码和 JSON 错误体会原样透传；无法访问的
API 会变成 `502 {"error": "mvm API is unreachable"}`。请求体
上限为 1 MiB。`POST`/`DELETE` 有 300 秒的时间预算（容器生命周期），
读取为 60 秒。

### UI 使用的 API 端点

`GET /v1/health`、`/v1/nodes`、`/v1/gpus`、`/v1/instances`、
`/v1/volumes`、`/v1/volumes/{name}`、`/v1/operations?limit=N`、`/v1/profiles`；
`POST /v1/instances`（带 `dry_run`）、`POST
/v1/instances/{name}/start|stop|restart`、`DELETE /v1/instances/{name}`、
`POST /v1/volumes`、`POST /v1/volumes/adopt`、`POST
/v1/volumes/{name}/attach|detach`。

## 运行

### systemd（常规方式）

```sh
sudo install -m 0644 packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
sudo systemctl daemon-reload
sudo systemctl enable --now mvm-panel
systemctl status mvm-panel --no-pager
```

该单元期望软件包位于 `/opt/mvm`，并启动：

```
/usr/bin/python3 -u /opt/mvm/mvm/panel.py --host 127.0.0.1 --port 8790
```

### 手动运行

```sh
sudo python3 mvm/panel.py --port 8790
# or, from the deployed tree:
sudo python3 /opt/mvm/mvm/panel.py
```

### 配置

| 标志 | 环境变量 | 默认值 |
| --- | --- | --- |
| `--host` | `MVM_PANEL_HOST` | `127.0.0.1` |
| `--port` | `MVM_PANEL_PORT` | `8790` |
| `--root` | `MVM_PANEL_ROOT` | 软件包旁边的 `web/` |
| `--token-file` | `MVM_PANEL_TOKEN_FILE` | `/etc/mvm/token` |
| `--upstream` | `MVM_API_URL` | `http://127.0.0.1:8787` |
| `--prefix` | `MVM_PANEL_PREFIX` | 无 |
| `--no-access-log` | — | 访问日志开启 |

`--prefix /panel` 会让服务器在路由之前剥离 `/panel`（并把
`/panel` 重定向到 `/panel/`），因此整个 UI 可以位于某个路径前缀之下。
前端以相对路径解析资源，并从
`document.baseURI` 推导出其 API 根路径，因此无需重新构建。无论前缀如何，`/healthz` 都保持在
根路径。

## UI

* **概览** — 集群规模指标（实例运行中/总数、集群客户机、GPU
  租约、卷挂载关系）、每个节点一张卡片，带有动画的 CPU / 内存 / rootfs
  圆环和存储条，一个 GPU 阵列列表（空闲与已租用 + 模式），以及实时的
  操作动态。
* **实例** — 每个 mvm 拥有的容器一张卡片：带实时脉动的状态胶囊、
  配置、节点/vmid、核数/内存/磁盘、卷挂载、GPU；每张卡片有 start /
  stop / restart / destroy（destroy 需要输入名称）以及一个“shell”操作，
  它会显示 `mvm enter <name>` 并带有复制按钮。可按状态和自由
  文本过滤。
* **卷** — 机架视图：每个刀片显示主机路径、节点、
  `shared` 徽标，以及其挂载关系（可能有多个）。可以挂载（实例
  + 挂载路径，默认 `/workspace`，可选共享）、卸下、收编现有
  目录、创建卷，并展开刀片查看延迟获取的磁盘用量 /
  文件系统数据。
* **创建** — 带实时资源预览的配置选择器、可选的 GPU 租约、
  带各挂载路径的可选卷挂载、高级覆盖项（模板、
  核数、内存、IP、标签、onboot），外加一个**试运行**，它会在执行任何操作之前显示 API 确切的
  放置/vmid/`pct create` 计划。

轮询：每个活动视图一个间隔（约 2.5 秒）。端点声明一个 `every`
倍数，因此由 Proxmox 支持的调用（nodes、gpus）每隔 2–4 个周期运行一次。
重叠的周期会被跳过，标签页隐藏时间隔会停止，
DOM 采用带键的对账，因此焦点/滚动/动画在刷新后依然保留。数字和
圆环有补间动画；`prefers-reduced-motion` 会禁用动画和星空背景。

存在“无实例”“无卷”“无 GPU”的空状态；失败会弹出
非阻塞的提示（有节流），并把页眉状态标签变为*降级* /
*离线*。页面可响应式适配到约 360 px，所有仅有图标的控件都带有
`aria-label`，对话框会捕获焦点并在按 Escape 时关闭，并且任何地方都没有
内联事件处理器。

## 部署说明（deploy.sh）

`deploy.sh` 是发布脚本，目前会安装 `mvm/*.py`、CLI 和
`mvm-api.service`。要让面板从 `/opt/mvm` 运行，它还需要：

```sh
install -d -m 0755 /opt/mvm/web
cp -a "$HERE"/web/. /opt/mvm/web/
install -d -m 0755 /opt/mvm/docs
install -m 0644 "$HERE"/docs/panel.md /opt/mvm/docs/panel.md
install -m 0644 "$HERE"/packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
# and, with --restart or a separate step:
systemctl daemon-reload && systemctl enable --now mvm-panel
```

`mvm/*.py` 已通过现有的 glob 涵盖了 `panel.py`。

## 局限

* 自身没有认证（见上文）。请把该端口视为等同于 root。
* 不是 API 的代理方：它只转发 UI 所请求的内容。没有
  SSE/流式传输；更新是通过轮询获得的。
* 销毁使用不带 `?force` 的 `DELETE /v1/instances/{name}`，因此其目录中
  存有数据的容器可能会拒绝清除——这是有意为之。
* 卷的挂载/卸下可能会重启容器（由 API 决定）；如果容器正处于某个操作中，
  UI 会显示 API 的错误。
* “共享”卷仅在 mvm 配置把卷后端声明为
  共享时才可用；否则 API 会拒绝第二次挂载，UI 会呈现
  该消息。
* 创建表单中的模板/核数/内存字段是透传的覆盖项；
  API 仍然要求提供配置。

## 故障排除

```sh
curl -s http://127.0.0.1:8790/healthz                  # ok
curl -s http://127.0.0.1:8790/api/health | head -c 200 # API health through the proxy
journalctl -u mvm-panel -n 50 --no-pager               # panel log (never contains the token)
systemctl status mvm-api mvm-panel --no-pager
```

* `503 API token is not available/readable` — 面板无法读取
  `/etc/mvm/token`；它必须以 root 身份运行（或通过
  `--token-file` 指定一个可读的令牌文件）。
* `502 mvm API is unreachable` — 检查 `mvm-api.service` 和 `--upstream`。
* 返回 200 HTML 响应的空白页面 — 检查浏览器控制台；资源
  从 `index.html` 旁边的 `/css` 和 `/js` 提供。

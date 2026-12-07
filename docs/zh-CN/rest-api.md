# REST API

简体中文 | [English](../rest-api.md) | [日本語](../ja/rest-api.md)

`mvm-api.service` 以 root 身份在 `127.0.0.1:8787` 以及
操作员套接字 `/run/mvm/mvm.sock` 上运行 `mvm api serve`。通过 TCP 时，每个端点都要求
`Authorization: Bearer <token>`；通过套接字时，调用方的 uid 就是
凭据（参见[访问模型](access.md)）。
响应为 JSON；错误使用非 200 状态码以及 `{"error": "..."}`。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/v1/health` | 服务、节点、PVE 可达性、数据库计数 |
| GET | `/v1/nodes` | 每个节点的容量、客户机、GPU、存储（同一 Proxmox 存储带有 `aliases`）、放置标志 |
| GET | `/v1/gpus` | GPU 清单（按节点）+ 租约、VRAM 容量 / 预留 / 实时用量（`?usage=0` 跳过探测） |
| GET | `/v1/profiles` | 资源配置 |
| POST | `/v1/exec` | 在任意客户机中执行 exec（`{"guest":"301","command":["hostname"]}`） |
| POST | `/v1/logs` | 客户机日志（`{"guest":"301","lines":200}`） |
| POST | `/v1/console` | 交互式控制台 - **仅限 unix 套接字**（终端 fd 通过 `SCM_RIGHTS` 传递） |
| POST | `/v1/instances/{name}/agent` | （重新）安装客户机内的 CLI |
| POST | `/v1/instances/{name}/gpu-mode` | 切换 GPU 租约模式（`{"mode":"shared"}`） |
| POST | `/v1/instances/{name}/gpu-mem` | 设置 VRAM 预留（`{"mem":"6G"}`，`0` 表示取消） |
| POST | `/v1/instances/{name}/gpu` | 为已停止的实例挂载 GPU（`{"gpu":"nvidia-gpu0","mode":"shared","mem":"6G"}`，均为可选） |
| DELETE | `/v1/instances/{name}/gpu` | 从已停止的实例卸下 GPU |
| POST | `/v1/tokens` | 签发令牌（`"install": true` 会把它写入运行中的客户机） |
| GET | `/v1/operators` | 谁可以使用操作员套接字 |
| POST | `/v1/operators` | 添加操作员（`{"user": "alice"}`） |
| DELETE | `/v1/operators/{user}` | 移除操作员 |
| POST | `/v1/instances` | 创建（支持 `dry_run`；响应包含节点） |
| GET | `/v1/instances` | 列出所拥有的实例（包含节点） |
| GET | `/v1/instances/{name}` | 检查（数据库 + 实时配置 + 节点） |
| DELETE | `/v1/instances/{name}` | 销毁（`?dry_run=true`、`?force=true`） |
| POST | `/v1/instances/{name}/start` | 启动 |
| POST | `/v1/instances/{name}/stop` | 停止 |
| POST | `/v1/instances/{name}/restart` | 重启 |
| POST | `/v1/instances/{name}/exec` | 在受管实例中执行 exec |
| POST | `/v1/volumes` | 创建卷 |
| GET | `/v1/volumes` | 列出卷 |
| GET | `/v1/volumes/{name}` | 检查卷（来源、用量、挂载关系） |
| DELETE | `/v1/volumes/{name}` | 移除（`?force=true`、`?keep_directory=true`） |
| POST | `/v1/volumes/{name}/attach` | 挂载（`instance`，可选 `mount_path`、`no_restart`） |
| POST | `/v1/volumes/{name}/detach` | 卸下（`instance` 可选，`no_restart`） |
| GET | `/v1/templates` | 缓存中已构建的模板（name/path/size_bytes） |
| POST | `/v1/templates/build` | 烘焙内置模板（`{"name":...,"source":{"kind":"builtin","template":"desktop-light"}}`；操作员或 `templates` 动作） |
| GET | `/v1/names` | 实例名称 -> 地址（`/etc/hosts` 块） |
| POST | `/v1/names/sync` | 重写该块（`{"name": "..."}` 表示针对某个客户机） |
| GET | `/v1/exposures` | 已发布的端口 |
| POST | `/v1/exposures` | 发布（`{"name","instance","guest_port","bind","listen_port"?}`；仅限操作员） |
| DELETE | `/v1/exposures/{name}` | 停止发布 |
| POST | `/v1/reconcile` | 漂移报告（`{"fix": true}` 表示修复）；当后续动作失败时，响应会增加 `ok` 和 `errors` |
| GET | `/v1/operations?limit=N` | 操作日志 |

两个 exec 路由（`/v1/exec` 和 `/v1/instances/{name}/exec`）都接受一个
附加字段：`stdin_b64`，即客户机命令 stdin 的 base64 编码字节。
省略它时，请求、响应和行为与 0.7.1 完全相同；
无效的 base64 会返回 `400`。这些字节在调用前缓冲在内存中，
并原样交给 `pct exec`。

`api.max_stdin_bytes`（默认 `8388608`）限制**解码后的 stdin 负载**，
**仅针对这两个 exec 路由**；HTTP 请求体的允许大小由它在
内部推导得出（`ceil(limit * 4/3)` 加上一个很小的 JSON 余量），因此所配置的
数字始终表示负载字节数。通用的 `api.max_body_bytes`（默认
`1048576`）对其他所有路由保持不变。在 0.8.0 中，exec 的 stdout/stderr 仍是文本
响应：使用
`--stdin` 时，二进制 stdout 会用替换字符解码，且不
保证正确。字节精确的双向传输将随 0.8.1 中的 `mvm cp` 提供；在此之前，
要把文件放进客户机，仍然使用 `contrib/push2pod`。

示例（以 `mvm` 组成员的身份，无需令牌）：

```sh
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/auth/whoami
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/instances
```

通过 TCP 使用管理员令牌：

```sh
TOKEN=$(sudo cat /etc/mvm/token)
H="Authorization: Bearer $TOKEN"

curl -s -H "$H" http://127.0.0.1:8787/v1/health | python3 -m json.tool
curl -s -H "$H" http://127.0.0.1:8787/v1/nodes

curl -s -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"guest":"301","command":["hostname"]}' \
  http://127.0.0.1:8787/v1/exec

curl -s -X POST -H "$H" -H 'Content-Type: application/json' \
  -d '{"name":"dev1","profile":"standard"}' \
  http://127.0.0.1:8787/v1/instances
```

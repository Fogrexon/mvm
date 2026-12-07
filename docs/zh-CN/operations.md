# 运维

简体中文 | [English](../operations.md) | [日本語](../ja/operations.md)

```sh
sudo systemctl status mvm-api
sudo systemctl restart mvm-api
sudo journalctl -u mvm-api -f
```

## 运维说明

* API 默认绑定到 `127.0.0.1`；只能通过受保护的
  代理来暴露它。
* `pct`、`pvesm`、`pvesh`、`journalctl` 使用 `/usr/{s,}bin` 下的绝对路径调用；
  当调用方不是 root 时，命令会加上
  `sudo -n` 前缀（从不提示输入）。
* `mvm create` 拒绝重复的名称、重复的运行中主机名和重复的
  VMID，并会跳过 Proxmox 已使用的 VMID，即使它们不在数据库中。
* 如果 create 成功但 start 失败，实例已经记录在
  数据库中（状态 `stopped`），因此可以对其进行检查、启动或销毁。
* GPU 租约 id 带有节点限定（`node:gpu-id`），因此两个
  节点上的同一型号 GPU 永远不会冲突。

---

# Operations

English | [日本語](ja/operations.md) | [简体中文](zh-CN/operations.md)

```sh
sudo systemctl status mvm-api
sudo systemctl restart mvm-api
sudo journalctl -u mvm-api -f
```

## Operational notes

* The API binds to `127.0.0.1` by default; expose it only through a protected
  proxy.
* `pct`, `pvesm`, `pvesh`, `journalctl` are called with absolute paths under
  `/usr/{s,}bin`; when the caller is not root, commands are prefixed with
  `sudo -n` (never prompts).
* `mvm create` refuses duplicate names, duplicate live hostnames and duplicate
  VMIDs, and skips VMIDs used by Proxmox even outside the DB.
* If create succeeds but start fails, the instance is already recorded in the
  database (state `stopped`) so it can be inspected, started or destroyed.
* GPU lease ids are node-qualified (`node:gpu-id`) so the same GPU model on two
  nodes never collides.

---

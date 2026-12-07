# 運用

日本語 | [English](../operations.md) | [简体中文](../zh-CN/operations.md)

```sh
sudo systemctl status mvm-api
sudo systemctl restart mvm-api
sudo journalctl -u mvm-api -f
```

## 運用上の注意

* API はデフォルトで `127.0.0.1` にバインドされます。公開する場合は、保護されたプロキシ経由でのみ公開してください。
* `pct`、`pvesm`、`pvesh`、`journalctl` は `/usr/{s,}bin` 配下の絶対パスで呼び出されます。呼び出し元が root でない場合、コマンドの先頭に `sudo -n` が付きます（プロンプトは表示されません）。
* `mvm create` は、重複した名前、稼働中の重複したホスト名、重複した VMID を拒否し、DB の外であっても Proxmox が使用している VMID はスキップします。
* create が成功しても start が失敗した場合、インスタンスはすでにデータベースに記録されている（状態は `stopped`）ため、確認・起動・破棄ができます。
* GPU リース ID はノード修飾形式（`node:gpu-id`）になっているため、2 つのノードに同じ GPU モデルがあっても衝突しません。

---

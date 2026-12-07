# Reconciliation semantics

English | [日本語](ja/reconciliation.md) | [简体中文](zh-CN/reconciliation.md)

`mvm reconcile` compares the database with the whole cluster:

* **DB-only** — owned but absent from every node. `--fix` marks `state=LOST`.
* **Proxmox-only mvm-named orphans** — guests that both carry the `mvm-`
  hostname prefix **and** sit inside `vmid_pool` but are not owned by mvm.
  Reported only; never touched.
* **Ignored** — every other guest (e.g. the hand-managed infra containers
  301-308 and the `mvm-base` template container at vmid 900, which is outside the
  pool). Listed for visibility, never touched, and does not count as drift.
* **State drift** — cached `state` differs from live status; `--fix` refreshes.
* **Node drift** — the guest moved to another node; `--fix` updates the recorded
  node.
* **Stale GPU leases** — instance vanished, moved to another node than the
  leased GPU, or is stopped while still holding a lease (the lease follows the
  running state); `--fix` releases them.
* **Stale volume attachments** — instance vanished; rows are dropped only when
  the instance is gone from the database entirely.
* **Missing volume directories** — DB volume whose directory is gone (checked
  where the path is stat-able, i.e. the local/shared filesystem).

Proxmox guests are never deleted by reconcile.

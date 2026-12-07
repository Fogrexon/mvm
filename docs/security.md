# Security invariants

English | [日本語](ja/security.md) | [简体中文](zh-CN/security.md)

1. **Unprivileged containers by default.** Every profile sets
   `unprivileged: true`; `pct create` always receives `--unprivileged 1`.
2. **Never a wildcard device allow.** GPU attachment produces one
   `lxc.cgroup2.devices.allow: c <major>:<minor> rwm` line per device node and
   one bind mount per device node; `gpu.assert_allowlist_safe()` rejects anything
   that is not an exact device pair, so `a` or `*:*` can never be emitted.
3. **Destroy is ownership-checked.** `destroy` requires a row in `instances` and
   re-checks that the live container at that VMID/node still has the `mvm-`
   hostname prefix (protects against VMID reuse). `reconcile --fix` never
   destroys anything.
4. **Volume locality is enforced.** A directory volume can only be attached to a
   container on the node that owns the directory. Cross-node attach fails with a
   clear error unless `volumes_shared: true` declares a shared filesystem at the
   same path on every node. mvm never copies or moves volume data.
5. **No shell.** All Proxmox invocations receive argv lists.
6. **No sshd requirement for access.** `enter`/`exec` use `pct enter`/`pct exec`
   through the privileged local socket; no guest ssh, keys or password needed.
7. **No shared secret for local operators.** On the host the CLI talks to
   `mvm-api` over `/run/mvm/mvm.sock`; the kernel tells the daemon the caller's
   uid (`SO_PEERCRED`), and the daemon checks that uid against
   `/etc/mvm/operators` (or `api.socket_groups`) on every request. The admin
   token never has to leave `root 0600`. See [Access model](access.md).
8. **GPU leases** are `exclusive` by default (one holder at a time, per node
   id) and follow the **running** state: `stop` releases this instance's lease
   so a parked instance cannot block every other GPU instance, and `start` re-acquires it
   (refusing with a clear error when an exclusive holder got there first).
   `shared` mode lets several instances hold the same GPU: the hardware is then
   contended by them, which is the operator's decision (`gpu.mode: shared` as
   the default, or `create --gpu-mode shared` / `gpu mode NAME shared` per
   instance). An exclusive lease always wins: it blocks new holders, and asking
   for `exclusive` while shared holders exist is refused. `create --no-start`
   does not park a GPU either.

9. **mvm opens no port by accident.** `mvm expose` needs an explicit
   `--bind` address (never `0.0.0.0`), and mvm never edits firewall or NAT
   rules. Whether that address is reachable from outside the host is the host
   network's own configuration. Publishing to another machine is a gateway
   instance's job; instances reach each other by name
   ([Networking](networking.md)).

### PVE 9 device passthrough note

On PVE 9, `pct create`/`pct set` validate options against the PVE API schema and
reject raw `lxc.mount.entry` / `lxc.cgroup2.*` options, and `/etc/pve` is outside
this component's write scope. mvm therefore applies GPU devices with PVE 9's
native `--devN path=/dev/...,mode=...` passthrough, which internally writes
exactly the per-device allowlist and binds the device node into the container at
startup. `gpu.plan_attach()` still produces the canonical `lxc.mount.entry` /
allowlist lines and every dry run prints them, so the intended configuration is
auditable. Volume attachment uses `mp[n]` with a host directory, which PVE renders
as an `lxc.mount.entry` bind mount at start; volume directories are chowned to
`volume_uid:volume_gid` (default `100000:100000`) for unprivileged containers.

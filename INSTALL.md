# Installing mvm

`mvm` is a control plane for disposable LXC containers on **Proxmox VE**. It is
plain Python (standard library + PyYAML) and drives Proxmox through `pct`,
`pvesm` and `pvesh` — it never edits `/etc/pve` itself.

Installing it means four things: put the code on the Proxmox host, give it a
config, build **one** base LXC template, and start two small services (API +
optional web panel).

---

## 1. Requirements

| Item | Notes |
| --- | --- |
| Proxmox VE | 8.x or 9.x, root access on the node |
| Python | 3.11+ (Proxmox ships a suitable interpreter) |
| PyYAML | `apt install python3-yaml` |
| Storage | a storage with `rootdir` content for container rootfs (e.g. `local-lvm`) |
| Templates | a storage with `vztmpl` content (e.g. `local`) |

Node 8.x/9.x difference worth knowing: PVE 9's `pct stop` has **no `--force`
flag**, and raw `lxc.*` keys cannot be passed through `pct set`. `mvm` already
accounts for both.

---

## 2. Quick start

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

That installs the package to `/opt/mvm`, the CLI to `/usr/local/bin/mvm`, both
systemd units, and generates `/etc/mvm/token` on first API start. You still need
a **base template** (step 4) before you can create instances.

---

## 3. Configure

```bash
sudo cp /etc/mvm/config.yaml /etc/mvm/config.yaml.orig   # keep the example around
sudoedit /etc/mvm/config.yaml
```

The defaults are sensible; these are the values you are most likely to change:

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
  default_ip: dhcp
  nameserver: ''            # leave empty to let Proxmox fill it in
```

> **Nameserver gotcha.** If your host's own resolver is a VPN/tailnet address
> (Tailscale MagicDNS `100.100.100.100`, WireGuard DNS, …) that a bridged guest
> cannot reach, `apt` inside new containers will hang for a minute per request.
> Set `network.nameserver` to a resolver the guests can actually reach (usually
> your LAN router).

The API token is generated automatically at `/etc/mvm/token` (mode `0600`) the
first time the service starts.

Restart after editing:

```bash
sudo systemctl restart mvm-api
sudo mvm nodes          # should list your node(s) with capacity
```

---

## 4. Build the base LXC template (required)

`mvm create` starts containers from an ordinary Proxmox `vztmpl` tarball. Build
one and put it where `template:` points.

**Step 1 — create a container from a stock template** (pick any Debian/Ubuntu
template your node has; `pveam available` lists them):

```bash
pveam update
pveam available --section system | grep -i debian
pveam download local debian-13-standard_13.6-1_amd64.tar.zst

pct create 900 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst \
  --hostname mvm-base --cores 2 --memory 1024 --swap 512 \
  --rootfs local-lvm:8 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --start 1
```

**Step 2 — install what your workloads need, then clean up:**

```bash
pct exec 900 -- bash -c 'apt-get update && apt-get install -y --no-install-recommends \
  sudo openssh-server curl ca-certificates git jq htop tmux rsync unzip \
  python3 python3-venv python3-pip'

# optional: a login user for containers that people will enter
pct exec 900 -- useradd -m -s /bin/bash -G sudo admin
pct exec 900 -- bash -c 'echo "admin ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-admin'
# optional: inject an SSH key (only needed if you want ssh; mvm enter/exec do not)

pct exec 900 -- bash -c 'apt-get clean; rm -rf /var/lib/apt/lists/*; \
  truncate -s0 /etc/machine-id; rm -f /root/.bash_history'
```

**Step 3 — export it as a template tarball.**

This step is the one people get wrong. Do **not** mount the container's volume on
the host and tar it, because the files would carry host-side IDs (`uid+100000`)
and `pct create` rejects them with `Cannot change ownership to uid 100000`.
Export from *inside* a running clone instead, which yields container-view IDs:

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

Verify the archive carries the right IDs and **keeps setuid bits** (a `sudo`
without `-rwsr-xr-x` will not work inside new containers):

```bash
zstd -dc /var/lib/vz/template/cache/mvm-base.tar.zst | tar -tvf - --numeric-owner \
  | grep -E 'usr/bin/(sudo|su)$'
# expect:  -rwsr-xr-x 0/0 ...  ./usr/bin/sudo
```

If your template storage is not `local`, adjust the output path and set
`template:` in the config to match (`<storage>:vztmpl/mvm-base.tar.zst`).

---

## 5. First instance

```bash
sudo mvm profile list          # lightweight / standard / heavy / gpu / xl
sudo mvm create demo --profile lightweight
sudo mvm list
sudo mvm enter demo            # interactive shell — no ssh, no guest keys
sudo mvm exec demo -- hostname
sudo mvm destroy demo
```

`mvm enter` / `mvm exec` work on **any** container on the node, including ones
you made by hand with `pct create` — pass either the mvm name, the PVE hostname,
or the VMID.

---

## 6. Persistent volumes

Volumes are plain directories that outlive the containers attached to them.

```bash
sudo mvm volume create data
sudo mvm volume attach data demo               # mounts at /workspace by default
sudo mvm volume attach data demo --path /srv   # or somewhere else
sudo mvm volume detach data
sudo mvm volume attach data other-instance     # MOVES it (auto-detach first)
sudo mvm volume attach data third --shared     # or share it with several at once
sudo mvm volume adopt /srv/existing-dir        # register an existing directory
sudo mvm volume ls
sudo mvm volume inspect data                   # path, node, disk usage, free space
```

Attaching to a *running* container stops it, edits the mountpoint and starts it
again (PVE cannot hot-remove a mountpoint). `--no-restart` refuses instead.

> `volumes_root` must live on a **mounted** filesystem. `mvm` refuses to operate
> if it is not, because otherwise volume data would silently land on the root
> filesystem.

---

## 7. Web panel (optional but recommended)

```bash
sudo systemctl enable --now mvm-panel
```

→ `http://127.0.0.1:8790/` on the host. The panel process holds the API token
and proxies `/api/*` server-side, so the token never reaches the browser.

Reach it from another machine with an SSH tunnel (no extra exposure):

```bash
ssh -L 8790:127.0.0.1:8790 root@your-pve
# then open http://127.0.0.1:8790/
```

Or publish it behind your own authenticating proxy. `mvm panel --prefix /mvm`
mounts the UI under a path prefix if your proxy strips one. See
[docs/panel.md](docs/panel.md).

> The panel is **unauthenticated by design** (it authenticates *to* the API on
> your behalf). Keep it on loopback or behind a proxy that authenticates users.

---

## 8. Managing other mvm instances (optional)

One `mvm` can drive other `mvm` installations over HTTP:

```yaml
# /etc/mvm/config.yaml
providers:
  - name: other
    url: https://other-host.example:8787
    token_file: /etc/mvm/providers/other.token   # mode 0600
    verify_tls: true
    timeout: 10
```

```bash
sudo install -d -m 0755 /etc/mvm/providers
# copy that host's /etc/mvm/token to /etc/mvm/providers/other.token (chmod 600)
sudo systemctl restart mvm-api
sudo mvm providers --probe
sudo mvm list --all
sudo mvm create work-01 --provider other --profile standard
sudo mvm exec work-01 --provider other -- hostname
```

The remote host only needs its own normal install plus a reachable API (bind it
to a private address, or put it behind Tailscale / an SSH tunnel). See
[docs/providers.md](docs/providers.md).

---

## 9. Upgrading

```bash
cd /root/mvm-src && git pull
sudo ./deploy.sh --restart
```

`deploy.sh` reinstalls code, units and web assets; it does **not** touch
`/etc/mvm/` (config + token) or `/var/lib/mvm/mvm.db`.

## 10. Uninstalling

```bash
sudo systemctl disable --now mvm-panel mvm-api
sudo rm -f /etc/systemd/system/mvm-{api,panel}.service
sudo systemctl daemon-reload
sudo rm -rf /opt/mvm /usr/local/bin/mvm
# decide for yourself:
#   /etc/mvm/           config + token
#   /var/lib/mvm/       database + volumes  (contains your data!)
```

Destroy any containers `mvm` created (`mvm list`, then `mvm destroy <name>`)
before deleting the database, otherwise they become unowned Proxmox guests.

---

## 11. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `unable to create CT … Cannot change ownership to uid 100000` | the template tarball carries host-side IDs — rebuild it with the inside-the-container export in step 4 |
| `sudo: must be owned by uid 0 and have the setuid bit set` inside a new container | the tarball lost setuid bits; check with the `tar -tvf` command in step 4 |
| New containers cannot reach the network / `apt` hangs | `network.nameserver` points at a resolver guests cannot reach (VPN/tailnet DNS) |
| `no node can host this instance: … insufficient memory` | placement correctly refused; free memory, or widen `vmid_pool` / add a node |
| `store-bulk`-style storage reports the root filesystem's size after a disk disappears | add `is_mountpoint <path>` to that storage's `/etc/pve/storage.cfg` stanza; `mvm` does the equivalent guard for `volumes_root` |
| `pct stop: Unknown option: force` | PVE 9 removed it; already handled by `mvm` |
| Panel shows "offline" | `mvm-api` is down or the token file is unreadable: `systemctl status mvm-api`, `ls -l /etc/mvm/token` |
| Provider probe fails with `token file … is mode 06xx` | provider tokens must be `0600` |

Diagnostics:

```bash
sudo mvm reconcile            # DB vs. live Proxmox drift, ownership, stale leases
sudo mvm nodes
sudo mvm guests
sudo mvm operations           # audit log of every write
journalctl -u mvm-api -n 100
journalctl -u mvm-panel -n 100
```

---

## 12. Security notes

- Containers created by `mvm` are **unprivileged** by default and never get a
  wildcard device allowlist; GPUs are attached with an explicit per-device
  `c <major>:<minor>` allowlist.
- The API binds `127.0.0.1:8787` and requires a bearer token. Expose it only
  through something that keeps it private (tailnet, SSH tunnel, authenticating
  proxy).
- `mvm` refuses to destroy anything it does not own, and `reconcile --fix` never
  deletes Proxmox guests.
- Never commit `/etc/mvm/token`, `/etc/mvm/providers/*.token` or your real
  `config.yaml` — `.gitignore` already excludes `*.token`, `*.db` and
  `config.yaml`.

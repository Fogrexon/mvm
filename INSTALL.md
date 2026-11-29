# Installing mvm

`mvm` is a control plane for disposable LXC containers on **Proxmox VE**. It is

An **instance** is an LXC container owned and tracked by mvm. Use its name for
day-to-day commands; `mvm exec`, `mvm enter` and `mvm logs` also accept a VMID
when it resolves to an mvm-managed instance.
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

It also records you (the user who ran `sudo`) in **`/etc/mvm/operators`**.
Operators run `mvm` without `sudo`: the CLI talks to `mvm-api` over
`/run/mvm/mvm.sock`, which authenticates them by uid - no token is copied or
shared, no group to join, no re-login:

```bash
mvm token whoami      # kind admin, via socket, user <you>
```

More operators, from your normal shell (effective immediately):

```bash
mvm operator ls
mvm operator add alice
mvm operator rm alice
```

`sudo ./deploy.sh --grant alice` does the same during an install/upgrade, and
`--no-grant` skips adding yourself. Being an operator is equivalent to holding
the admin token - only add people you would give root on a guest to.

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
  default_ip: dhcp          # dhcp | manual | pool | CIDR
  nameserver: ''            # leave empty to let Proxmox fill it in
  cidr: 24
  ip_pool:                  # used by `--ip pool` / default_ip: pool
    start: 192.0.2.200      # keep OUTSIDE the router's DHCP range
    end: 192.0.2.249
    exclude: []
```

> **DHCP gotcha.** Most home routers ship a small DHCP range (often 64 leases).
> Phones, laptops and containers share it, so it fills up quickly and new
> containers come up with no address while `dhclient` logs `No DHCPOFFERS`.
> Either widen the range on the router, or let mvm assign static addresses with
> `network.ip_pool` + `mvm create --ip pool`. `mvm ip pool` shows usage.

> **Nameserver gotcha.** If the host's own resolver is an address a bridged
> guest cannot reach (a VPN-provided resolver such as `100.100.100.100`, or a
> DNS server bound to `127.0.0.1`), `apt` inside new containers hangs for a
> minute per request. Set `network.nameserver` to a resolver the guests can
> actually reach (usually your LAN router).

The API token is generated automatically at `/etc/mvm/token` (mode `0600`) the
first time the service starts. Operators on the host do not need it (they use
the socket); it is for the web panel and for TCP/remote callers. The config file
itself holds no secrets, so it is world-readable (`0644`) and any local user can
find the socket from it: authorisation is `/etc/mvm/operators`, not the file
mode.

Restart after editing:

```bash
sudo systemctl restart mvm-api
mvm nodes               # should list your node(s) with capacity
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
  truncate -s0 /etc/machine-id; rm -f /root/.bash_history; \
  rm -f /var/lib/dhcp/*.leases /var/lib/dhcpcd/* /run/dhclient*.pid; \
  rm -rf /var/lib/systemd/network/*; rm -f /etc/resolv.conf'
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
mvm profile list          # lightweight / standard / heavy / gpu / xl
mvm create demo --profile lightweight
mvm list
mvm enter demo            # interactive shell — no ssh, no guest keys
mvm exec demo -- hostname
mvm destroy demo
```

`mvm enter` / `mvm exec` work on **any** container on the node, including ones
you made by hand with `pct create` — pass either the mvm name, the PVE hostname,
or the VMID.

---

## 6. Persistent volumes

Volumes are plain directories that outlive the containers attached to them.

```bash
mvm volume create data
mvm volume attach data demo               # mounts at /workspace by default
mvm volume attach data demo --path /srv   # or somewhere else
mvm volume detach data
mvm volume attach data other-instance     # MOVES it (auto-detach first)
mvm volume attach data third --shared     # or share it with several at once
mvm volume adopt /srv/existing-dir        # register an existing directory
mvm volume ls
mvm volume inspect data                   # path, node, disk usage, free space
```

Attaching to a *running* container stops it, edits the mountpoint and starts it
again (PVE cannot hot-remove a mountpoint). `--no-restart` refuses instead.

> `volumes_root` must live on a **mounted** filesystem. `mvm` refuses to operate
> if it is not, because otherwise volume data would silently land on the root
> filesystem.

---

## 7. Networking: instance to instance, and one way out

Every container gets a bridged address; containers reach each other directly
over the bridge, which covers pipelines and internal APIs. mvm does not publish
ports or proxy traffic - by design.

To expose something to another machine, run a **gateway container** (Caddy,
nginx, Traefik) that terminates TLS and forwards to guest addresses, and let
that gateway own the outward-facing address. Only the gateway is reachable from
outside, so certificates and access control live in one place:

```yaml
# gateway instance's Caddyfile, inside the container
app.example.com {
    reverse_proxy 192.0.2.31:8080
}
api.example.com {
    reverse_proxy 192.0.2.32:3000
}
```

Inside the cluster, mvm can do the bookkeeping for you:

```bash
mvm dns sync                        # write name -> address into every instance's /etc/hosts
mvm dns ls                          # dsh-cast -> 10.0.0.32
mvm expose add dsh-cast 7861        # stable bridge address for one instance port
mvm expose ls
```

`mvm dns sync` runs automatically on create/start and from `reconcile --fix`.
`mvm expose` binds the bridge interface only (instance-to-instance); pubishing to another
machine is the gateway's job.

Find the current address of a instance with `mvm inspect <name> -o json` (field
`guest_ip`), or `mvm exec <name> -- hostname -I`. When a instance is recreated with a
new address, update the gateway config and reload it - nothing on the host has
to change.

## 8. Web panel (optional but recommended)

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

## 9. Managing other mvm instances (optional)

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
# copy that host's /etc/mvm/token to /etc/mvm/providers/other.token (root, chmod 600)
# provider tokens stay root-only: operators reach the provider through mvm-api
sudo systemctl restart mvm-api
mvm providers --probe
mvm list --all
mvm create work-01 --provider other --profile standard
mvm exec work-01 --provider other -- hostname
```

The remote host only needs its own normal install plus a reachable API (bind it
to a private address, or reach it through an SSH tunnel or a VPN). See
[docs/providers.md](docs/providers.md).

---

## 10. Upgrading

```bash
cd /root/mvm-src && git pull
sudo ./deploy.sh --restart
```

`deploy.sh` reinstalls code, units and web assets; it does **not** touch
`/etc/mvm/` (config + token) or `/var/lib/mvm/mvm.db`. It also refreshes the
mvm CLI inside every running instance whose copy is older than the host's (instances run
their own copy, so an upgrade has to reach them), and reports which ones moved.

## 11. Uninstalling

```bash
sudo systemctl disable --now mvm-panel mvm-api
sudo rm -f /etc/systemd/system/mvm-{api,panel}.service
sudo systemctl daemon-reload
sudo rm -rf /opt/mvm /usr/local/bin/mvm /run/mvm
# decide for yourself:
#   /etc/mvm/           config.yaml + token + operators
#   /var/lib/mvm/       database + volumes  (contains your data!)
```

Destroy the containers `mvm` owns (`mvm ls`, then `mvm destroy <name>`) before
deleting the database. Anything left over after that is reported by
`mvm reconcile --prune` (and would otherwise keep looking like an mvm guest).

---

## 12. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `unable to create CT … Cannot change ownership to uid 100000` | the template tarball carries host-side IDs — rebuild it with the inside-the-container export in step 4 |
| New containers get no IP, `No DHCPOFFERS received` / `DHCPNAK` | the template carried a stale `/var/lib/dhcp/dhclient.*.leases` from the container it was built from, so every clone demands that old address. Clear the lease files when building the template (step 4) |
| `sudo: must be owned by uid 0 and have the setuid bit set` inside a new container | the tarball lost setuid bits; check with the `tar -tvf` command in step 4 |
| New containers cannot reach the network / `apt` hangs | `network.nameserver` points at a resolver guests cannot reach (VPN DNS, `127.0.0.1`) |
| `no node can host this instance: … insufficient memory` | placement correctly refused; free memory, or widen `vmid_pool` / add a node |
| `store-bulk`-style storage reports the root filesystem's size after a disk disappears | add `is_mountpoint <path>` to that storage's `/etc/pve/storage.cfg` stanza; `mvm` does the equivalent guard for `volumes_root` |
| `pct stop: Unknown option: force` | PVE 9 removed it; already handled by `mvm` |
| `mvm gpu list` says a GPU is free, but a container is clearly using it | the lease was lost (guest started outside mvm, or a failed `start`): `mvm reconcile --fix` re-acquires it without a restart |
| `mvm reconcile --prune` lists a container you want to keep | it is mvm-named, inside `vmid_pool` and absent from the database: either prune it explicitly, or rename it out of the `mvm-` prefix |
| Panel shows "offline" | `mvm-api` is down or the token file is unreadable: `systemctl status mvm-api`, `ls -l /etc/mvm/token` |
| Provider probe fails with `token file … is mode 06xx` | provider tokens must be `0600` |
| `uid 1000(you) is not an mvm operator on this host` | an operator runs `mvm operator add you` (or `sudo mvm operator add you`); no re-login needed |
| `permission denied on /run/mvm/mvm.sock` | `api.socket_mode: '0660'` is set and you are in none of `api.socket_groups`: use 0666, or add a group |
| `/run/mvm/mvm.sock does not exist` | `mvm-api` is not running (or older than this release): `sudo systemctl restart mvm-api` |
| `mvm enter` says the console needs the operator socket | you are talking to the API over TCP (inside a guest, or `api.socket: ''`); use `mvm exec` there |

Diagnostics:

```bash
mvm reconcile            # DB vs. live Proxmox drift, ownership, stale leases
mvm reconcile --prune     # destroy in-pool mvm-named guests with no DB row
mvm nodes
mvm operations           # audit log of every write
journalctl -u mvm-api -n 100
journalctl -u mvm-panel -n 100
```

---

## 13. Security notes

- Containers created by `mvm` are **unprivileged** by default and never get a
  wildcard device allowlist; GPUs are attached with an explicit per-device
  `c <major>:<minor>` allowlist.
- The API binds `127.0.0.1:8787` and requires a bearer token. Expose it only
  through something that keeps it private (SSH tunnel, VPN, authenticating
  proxy).
- `mvm` refuses to destroy anything it does not own, and `reconcile --fix` never
  deletes Proxmox guests.
- Never commit `/etc/mvm/token`, `/etc/mvm/providers/*.token` or your real
  `config.yaml` — `.gitignore` already excludes `*.token`, `*.db` and
  `config.yaml`.

---

## 14. Using mvm as a library (other machines)

The package is `pip`-installable and importable on any Python 3.11+ machine,
not just a Proxmox node:

```bash
pip install /opt/mvm              # console scripts: mvm, mvm-panel
python -c 'import mvm; print(mvm.__version__)'
```

Configuration and the SQLite registry resolve per-user when `/etc/mvm` is not
available (`$XDG_CONFIG_HOME/mvm/config.yaml`, `$XDG_DATA_HOME/mvm/mvm.db`), so
`import mvm` works on a laptop with no root and no setup. Operations that
actually mutate infrastructure still have to run on a node — use
`mvm.providers` from elsewhere.

See [`docs/library.md`](docs/library.md) for the API: the public objects
(`Database`, `Provisioner`, `Volumes`, `Pve`, `ProviderRegistry`), the lazy
submodule layout, and the embedded API/panel entry points.

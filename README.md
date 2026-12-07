# mvm — managed virtual environment control plane

English | [日本語](README.ja.md) | [简体中文](README.zh-CN.md)

`mvm` (v4.0.0) manages unprivileged LXC containers across a Proxmox VE cluster.

An **instance** is an LXC container owned and tracked by mvm. Commands name the
instance directly; `mvm exec`, `mvm enter` and `mvm logs` also accept a VMID when
it resolves to an mvm-managed instance. Containers mvm does not own are out of
scope.
It owns the full lifecycle (`create / start / stop / restart / destroy`), node
placement, resource profiles, persistent volumes, GPU leases, reconciliation with
live Proxmox state, a SQLite state database and a small REST API.
It also gives you a keyless way into the containers it manages with
`mvm enter` / `mvm exec` (no sshd, no guest keys).
On a node, operators use the CLI over a unix socket: **no `sudo`, no group and no
shared secret** ([Access model](docs/access.md)). instances find each other by name
(`mvm dns`, a managed `/etc/hosts` block). An operator can publish an instance
port on a host address of their choosing (`mvm expose --bind`) — mvm opens no
firewall or NAT rule itself, so how far that reaches is the host network's
decision, and a gateway instance is the way out of the host
([Networking](docs/networking.md)). It also ships a **graphical web
panel** (`mvm panel`, boat.dev-style mission control).

**Contents:** [Install](#install) · [Architecture](#architecture) ·
[Configuration](#configuration) · [Usage](#usage) · [Web panel](#web-panel)

**Reference** (in `docs/`): [Security invariants](docs/security.md) ·
[Access model](docs/access.md) · [REST API](docs/rest-api.md) ·
[Agent tokens](docs/agent-tokens.md) ·
[Address allocation](docs/address-allocation.md) ·
[Networking and exposure](docs/networking.md) ·
[Reconciliation](docs/reconciliation.md) ·
[Operations](docs/operations.md) ·
[Design principles](docs/design-principles.md) ·
[Library](docs/library.md) · [Panel](docs/panel.md)

This README covers what you need to install mvm and use it day to day. The
reference documents above go deeper into one area each — read the one you need,
not all of them.

The implementation is Python 3 standard library only; PyYAML is the single
third-party dependency. It talks to Proxmox exclusively through `pct`, `pvesm`
and `pvesh` — it never edits `/etc/pve`, storage configuration or container
config files.

```
/opt/mvm/
├── README.md                 this file
├── pyproject.toml            packaging (pip install)
├── deploy.sh                 installer / upgrader for a Proxmox node
├── config.example.yaml       reference config (copied to /etc/mvm/config.yaml)
├── config.yaml               symlink -> config.example.yaml (reference only)
├── packaging/                systemd units (installed to /etc/systemd/system/)
├── tests/                    smoke scripts (bash, run against a live node)
├── bin/mvm                   CLI wrapper (installed to /usr/local/bin/mvm)
├── web -> mvm/web            panel assets, kept inside the package so a
│                             `pip install` from GitHub serves them too
└── mvm/                      the Python package
    ├── __main__.py           python3 -m mvm
    ├── config.py             YAML config, node pool, token handling
    ├── db.py                 SQLite schema, node migration
    ├── pve.py                node-aware pct / pvesm / pvesh adapter
    ├── profiles.py           resource profiles
    ├── gpu.py                per-node GPU inventory + safe attach plans
    ├── volumes.py            persistent volumes, move/restart semantics
    ├── provision.py          placement, lifecycle, guest resolution
    ├── dns.py                instance names: the managed /etc/hosts block
    ├── expose.py             port publishing (host address -> instance)
    ├── reconcile.py          cluster-wide DB ↔ Proxmox drift report and --fix
    ├── api.py                REST API (TCP + operator unix socket)
    ├── panel.py              web panel server (static + token-injecting proxy)
    └── cli.py                argparse CLI (api or direct backend)
```

Installed paths:

| Path | Purpose |
| --- | --- |
| `/opt/mvm` | package (root-owned) |
| `/usr/local/bin/mvm` | thin wrapper: `PYTHONPATH=/opt/mvm python3 -m mvm` |
| `/etc/mvm/config.yaml` | configuration (`0644`; holds no secrets) |
| `/etc/mvm/operators` | who may use the socket without sudo (`0644`) |
| `/etc/mvm/token` | admin bearer token, `root 0600`, generated on first use |
| `/run/mvm/mvm.sock` | operator socket (created by `mvm-api`) |
| `/etc/systemd/system/mvm-api.service` | API service (root, `Type=simple`, restart on failure) |
| `/var/lib/mvm/mvm.db` | SQLite state (mode `0600`) |
| `/var/lib/mvm/volumes/` | default volumes root |
| `/opt/mvm/mvm/web/` | web panel assets (no build step, served locally, shipped as package data; `/opt/mvm/web` links to it) |
| `/etc/systemd/system/mvm-panel.service` | panel service (root, `127.0.0.1:8790`) |

## Install

Full step-by-step guide: **[INSTALL.md](INSTALL.md)** (requirements, config,
building the base LXC template, first instance, volumes, panel,
upgrading, uninstall, troubleshooting).

### On a Proxmox node (control plane)

```bash
git clone https://github.com/Fogrexon/mvm.git /root/mvm-src
cd /root/mvm-src
sudo ./deploy.sh --restart
```

That installs code to `/opt/mvm`, the CLI to `/usr/local/bin/mvm`, both systemd
units, and creates `/etc/mvm/config.yaml` from `config.example.yaml` on first
run. `./deploy.sh --dry-run` shows what would change; re-running it is the
upgrade path (`git pull && sudo ./deploy.sh --restart`).

`deploy.sh` also records the user who ran it through `sudo` as an **operator**,
so they use `mvm` **without sudo** from the next command on - no group to join, no
re-login (see [Access model](docs/access.md)).

Then build one base template (see [INSTALL.md §4](INSTALL.md#4-build-the-base-lxc-template-required))
and `mvm create demo --profile lightweight`.

Services installed by `deploy.sh`:

| Unit | What | Listens on |
| --- | --- | --- |
| `mvm-api.service` | REST API: operator socket (uid auth) + TCP (bearer token) | `/run/mvm/mvm.sock`, `127.0.0.1:8787` |
| `mvm-panel.service` | web panel (token-injecting proxy) | `127.0.0.1:8790` |

### Anywhere else (library / CLI against a remote node)

Straight from GitHub — no clone, no `/etc/mvm`, no root:

```bash
pip install "git+https://github.com/Fogrexon/mvm.git"
```

```python
import mvm

cfg = mvm.load_config()                 # ~/.config/mvm/config.yaml when /etc/mvm is absent
with mvm.Database.open(cfg["db_path"]) as db:   # ~/.local/share/mvm/mvm.db
    print(db.counts())
```

Pin a revision if you want reproducibility:

```bash
pip install "git+https://github.com/Fogrexon/mvm.git@v4.0.0"
```

Anything that actually mutates the cluster still has to run on a node (it shells
out to `pct`/`pvesh`). See **[docs/library.md](docs/library.md)**.

## Architecture

Two layers of truth:

* **Proxmox is the source of truth for what exists.** Guests are read from the
  cluster API (`pvesh get /cluster/resources --type vm`), node capacity from
  `pvesh get /nodes`, storage from `pvesh get /nodes/{node}/storage`.
* **The mvm database is the source of truth for ownership and leases.** Each
  `instances` row records the node it was placed on; `destroy` refuses anything
  not recorded in `instances`; GPU leases and volume attachments live only in
  SQLite.

`Provisioner` builds a complete *plan* before touching anything: node placement,
VMID allocation, the exact create argv, GPU device options and volume mount
points. `--dry-run` prints that plan and exits without DB writes or Proxmox
calls. Every mutating operation appends a row to `operations` (action, target,
node, result, detail including the executed argv).

### Multi-node model

* The placement pool is every node from `pvesh get /nodes` (`nodes: auto`) or the
  explicit `nodes:` list. `node: X` names a single node.
* **Placement** filters out offline nodes, nodes without the rootfs/template
  storage, nodes that cannot fit the requested cores/memory/disk (with
  configurable reserves), and (for GPU requests) nodes without a matching GPU.
  Remaining candidates are scored by proportional free capacity
  (`0.5*free_cpu + 0.3*free_mem + 0.2*free_disk` by default) and the best wins.
  With exactly one online node this trivially selects it.
* **All lifecycle operations are routed to the instance's own node** from the
  `node` column: start/stop/restart/exec/destroy/config, volume `mp` changes.
* **Dispatch**: on the local node (`hostname`) mvm uses `pct`; on remote nodes it
  uses the cluster API (`pvesh create /nodes/{node}/lxc/{vmid}/status/start`,
  `pvesh delete /nodes/{node}/lxc/{vmid}`, ...). Remote calls are real node-scoped
  API calls, not local shortcuts.
* **Interactive access limitation**: `pct exec`/`pct enter`/`journalctl` have no
  remote API equivalent, so `mvm enter`, `mvm shell`, `mvm exec` and `mvm logs`
  work for guests on the **local node** and refuse with an explicit error for
  guests on a remote node (run mvm on that node, or add a node-local agent).
  Plain lifecycle operations on remote nodes still work through the API.
* **Storage locality**: the LXC template must exist on the target node's
  `storage.templates` storage (per-node `local` storage is not shared); placement
  checks this per node.
* **GPU**: on the local node device nodes are inspected directly (majors/minors
  from `stat`). On remote nodes GPU presence is detected via
  `pvesh get /nodes/{node}/hardware/pci` (vendor 10de/1002, display classes) and
  attachment uses configured device-path candidates; PVE resolves major/minor
  and the exact cgroup allowlist on the owning node at container start. The plan
  says so (`resolved_on_node: true`) and dry runs warn about it.

### How a second node joins

On the new host install Proxmox, set a unique hostname, then join the existing
cluster (e.g. `pvecm add <existing-node-ip>` on the new node, or
`pvecm create`/`pvecm add` depending on direction), copy `mvm-base.tar.zst` into
that node's `local` template storage, and make sure `local-lvm` (or whatever
`storage.rootfs` names) exists there. No mvm config change is needed with
`nodes: auto`: on the next `pvesh get /nodes` poll the node appears in the pool,
placement starts scoring it, and new instances may be created there. Existing
instances are untouched (they stay on their recorded node). If a node is
reachable but should never host mvm guests, set `nodes: [pve1]` instead of
`auto`. `mvm nodes` shows each node's capacity, guest count, GPU availability and
whether placement will use it.

### Database schema

```sql
instances(name PK, vmid UNIQUE, profile, template, gpu_id, gpu_mode,
          gpu_mem_mb, created_at, state, tags, node)
volumes(name PK, path, created_at, node)
volume_attachments(volume, instance, mount_path, PRIMARY KEY(volume, instance))
gpu_leases(gpu_id, instance, mode, acquired_at, mem_mb,
           PRIMARY KEY(gpu_id, instance))
operations(id PK, ts, action, target, result, detail)
```

Older databases are migrated in place: `node` columns are added and existing
rows are backfilled with the configured/only node on first use, and the columns
of removed features are dropped. GPU lease ids are `<node>:<gpu-id>` (e.g.
`pve1:nvidia-gpu0`); pre-multi-node leases are prefixed automatically.

## Configuration

`/etc/mvm/config.yaml` — every key is optional; defaults live in
`mvm/config.py`. The installed reference config documents each key. The most
important ones:

| Key | Default | Meaning |
| --- | --- | --- |
| `nodes` | `auto` | placement pool: `auto`, a node name, or a list |
| `node` | — | single-node alias: `node: X` means `nodes: [X]`, no discovery |
| `mode` | `api` | CLI backend: `api` (fallback to direct) or `direct` |
| `db_path` | `/var/lib/mvm/mvm.db` | SQLite state |
| `token_file` | `/etc/mvm/token` | API bearer token, `0600` |
| `api.host` / `api.port` | `127.0.0.1` / `8787` | API bind address |
| `api.socket` | `/run/mvm/mvm.sock` | operator socket (`''` disables it) |
| `api.socket_operators_file` | `/etc/mvm/operators` | who may use it ([Access model](docs/access.md)) |
| `api.socket_groups` | `[]` | optional: also accept these groups |
| `api.socket_mode` | `0666` | `0666` = authorise per request, `0660` = group gate |
| `storage.rootfs` | `local-lvm` | storage for instance rootfs |
| `storage.templates` | `local` | storage holding the LXC template |
| `template_cache_dir` | `/var/lib/vz/template/cache` | host directory for built template archives |
| `template` | `local:vztmpl/mvm-base.tar.zst` | default LXC template |
| `vmid_pool.start` / `.end` | `350` / `399` | VMID allocation range owned by mvm |
| `instance_prefix` | `mvm-` | hostname prefix marking managed guests |
| `volumes_root` | `/var/lib/mvm/volumes` | persistent volume root |
| `volume_node` | local node | node that owns `volumes_root` |
| `volumes_shared` | `false` | allow cross-node attach on a shared filesystem |
| `volume_default_mount` | `/workspace` | default mount path for `volume attach` |
| `placement.reserve_mem_mb` / `_disk_gb` | `512` / `2` | headroom kept free |
| `placement.weights` | 0.5/0.3/0.2 | CPU/memory/disk scoring weights |
| `network.bridge` | `vmbr0` | container bridge |
| `network.default_ip` | `dhcp` | `--ip` fallback: `dhcp`, `manual`, or CIDR |
| `gpu.mode` | `exclusive` | default lease mode: `exclusive` or `shared` |
| `api.expose.range` | `17000-17999` | port range for `mvm expose` |
| `gpu.allow_shared` | `true` | allow `--gpu-mode shared` even when `gpu.mode` is exclusive |
| `gpu.require_reservation` | `false` | refuse a shared lease without `--gpu-mem` |
| `gpu.usage` / `gpu.usage_timeout` | `true` / `5` | measure VRAM per instance (`nvidia-smi`, amdgpu fdinfo) |
| `gpu.vendors.*.vram` | measured | VRAM capacity reservations may add up to (e.g. `16G`) |
| `gpu.vendors.amd.memory` | `unified` | `unified` (APU: VRAM + GTT) or `vram` (discrete card) |
| `gpu.device_mode` | `0666` | device node mode inside the container |
| `gpu.vendors.*.candidates` / `globs` | — | local inventory sources (stat'ed) |

Profiles (`profiles:`): `lightweight` 2c/2G, `standard` 4c/8G, `heavy` 8c/24G,
`gpu` 8c/24G + 1 GPU, `xl` 16c/48G. Each defines `cores`, `memory_mb`,
`swap_mb`, `disk_gb`, `gpu`, `unprivileged`, `features`, `description`, and
optionally `gpu_mem` (default VRAM reservation, e.g. `6G`).

### Token

On API startup (and on `mvm api serve`) `/etc/mvm/token` is generated with
`secrets.token_hex(32)` if missing and forced to mode `0600`. Rotate by deleting
the file and restarting `mvm-api`. Local operators do not need it (they use the
socket); it is for the web panel, scripts over TCP and remote callers.

## Usage

`mvm` is a thin wrapper (`/usr/local/bin/mvm`) around the API. On a node it talks
to `mvm-api` over the operator socket, so root and the users listed in
`/etc/mvm/operators` run every command - `enter`, `logs` and
`token issue --install` included - without `sudo` (see
[Access model](docs/access.md)). Inside a guest the same binary uses the scoped
agent token.

Every command documents itself: `mvm <command> [<action>] --help`.

Global options:

| Option | Meaning |
| --- | --- |
| `-o, --output {table,json}` | output format (default `table`) |
| `--config PATH` | config file (default `/etc/mvm/config.yaml`, else `~/.config/mvm/config.yaml`) |
| `--mode {api,direct}` | transport override for one call (`direct` = in-process, root only) |
| `--version`, `--help` | version / help |

### Everyday use

```sh
mvm ls                        # owned instances (aliases: list, instances)
mvm nodes                     # per-node capacity, guests, GPUs, placement flag
mvm gpu list                  # GPU inventory and leases (LEASED_TO / AVAILABLE)
mvm profile list              # lightweight / standard / heavy / gpu / xl
mvm ip pool                   # static address pool usage

mvm create dev1 --profile standard
mvm create gpu1 --profile gpu --gpu nvidia-gpu0
mvm create gpu2 --profile gpu --gpu amd-igpu0 --gpu-mode shared   # share one GPU
mvm gpu mode gpu1 shared     # switch an existing instance, no restart
mvm create llm1 --profile gpu --gpu-mode shared --gpu-mem 6G   # reserve VRAM
mvm gpu usage                 # VRAM per instance: reserved vs used now
mvm gpu mem llm1 8G           # change the reservation
mvm stop dev1 && mvm gpu attach dev1 nvidia-gpu0 --gpu-mem 6G   # only while stopped
mvm gpu detach dev1           # likewise refused while dev1 is running
mvm create dev2 --profile lightweight --dry-run   # placement + argv, no changes
mvm inspect dev1
mvm start dev1
mvm stop dev1
mvm restart dev1
mvm destroy dev1 --dry-run
mvm destroy dev1

mvm enter dev1                # interactive console: pct enter on this terminal
mvm enter dev1 --dry-run      # resolve the guest and print the pct argv
mvm exec dev1 -- hostname     # one command, no ssh (mvm instances only)
mvm logs dev1 --lines 200     # journal of the container

mvm volume create data
mvm create dev3 --profile standard --volume data:/workspace
mvm volume attach data dev1              # -> /workspace (stops/mounts/starts if running)
mvm volume attach data dev1 --path /data
mvm volume attach data dev2              # moves it (auto-detach from dev1)
mvm volume detach data
mvm volume ls
mvm volume inspect data
mvm volume rm data --force

mvm dns ls                               # instance name -> address
mvm dns sync                             # rewrite the managed /etc/hosts block
mvm expose add dsh-cast 7861 --bind 127.0.0.1        # host only
mvm expose add dsh-llm 8080 --bind 10.0.0.9 --as 18080
mvm expose ls                            # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861

mvm reconcile                            # drift report (read-only)
mvm reconcile --fix                      # repair DB drift, stale leases, state
                                         # fails with a non-zero exit if a follow-up action fails
mvm reconcile --prune                    # destroy in-pool mvm-named orphans
mvm operations -n 20                     # audit log of every write
```

### Scoped agent tokens

```sh
mvm token whoami                          # what this credential may do
mvm token issue worker --actions inspect,exec,logs --ttl 7d
mvm token issue worker --spawn-profile lightweight --max-children 2 --install
mvm token issue worker --actions '*' --target '*' # wildcard (operator-trusted sandbox)
mvm token ls                              # ids, owner, actions, expiry, revoked
mvm token revoke 12
mvm token install-cli dev1                # force-refresh the mvm CLI inside a guest
```

`--install` writes the new token plus the CLI into the running guest
(local node only). See [Agent tokens](docs/agent-tokens.md)
for the full model.

### Operators

```sh
mvm operator ls                           # who may use the socket right now
mvm operator add alice                    # no group, no re-login
mvm operator rm alice
```

### Command reference

Options below are the long form; `--help` on any action shows the same list.

| Command | Options |
| --- | --- |
| `create NAME` | `--profile`, `--volume NAME:PATH` (repeatable), `--gpu ID`, `--gpu-mode {exclusive,shared}`, `--gpu-mem SIZE`, `--cores`, `--memory MB`, `--ip CIDR`, `--tags`, `--template`, `--onboot`, `--no-start`, `--dry-run` |
| `ls` / `list` / `instances` | — |
| `inspect NAME` | — |
| `start` / `stop` / `restart NAME` | — |
| `destroy NAME` | `--dry-run`, `--force` (purge disks and options) |
| `enter [GUEST]` / `shell` | `--dry-run` (resolve the guest, print the `pct enter` argv) |
| `exec GUEST -- CMD...` | `--timeout SECONDS`, `--stdin` |
| `logs GUEST` | `--lines N` |
| `nodes` / `ip pool` / `profile list` | — |
| `gpu list` | — (shows every holder: `LEASED_TO` is a list) |
| `gpu mode INSTANCE {shared,exclusive}` | switch one instance's lease mode |
| `gpu usage` | — (VRAM per instance: reservation, measured use, `over` / `unreserved`) |
| `gpu mem INSTANCE SIZE` | set the VRAM reservation (`6G`, `1536M`, `0` drops it) |
| `gpu attach INSTANCE [GPU]` | `--gpu-mode {shared,exclusive}`, `--gpu-mem SIZE` (stopped instance only; the lease is taken at start) |
| `gpu detach INSTANCE` | — (stopped instance only; other passthrough devices stay) |
| `volume create NAME` | — |
| `volume adopt PATH` | `--name` |
| `volume attach NAME [INSTANCE]` | `--path`, `--shared`, `--no-restart` |
| `volume detach NAME [INSTANCE]` | `--no-restart` |
| `volume ls` / `volume inspect NAME` | — |
| `volume rm NAME` | `--force`, `--keep-directory` |
| `reconcile` | `--fix`, `--prune` (implies `--fix`) |
| `token whoami` / `ls` / `revoke ID` / `install-cli NAME` | — |
| `token issue NAME` | `--actions`, `--target`, `--ttl`, `--spawn-profile`, `--spawn-gpu`, `--spawn-volume`, `--spawn-template REF`, `--max-children`, `--note`, `--install` |
| `operator ls` / `add USER` / `rm USER` | — |
| `dns ls` / `dns sync [INSTANCE]` | — |
| `expose add INSTANCE PORT` | `--bind ADDR` (required), `--as PORT`, `--name LABEL` |
| `expose ls` / `expose rm NAME` | — |
| `template ls` | — (name/path/size_bytes in the cache) |
| `template build --builtin NAME` | `--name FILE.tar.zst` (default `mvm-NAME.tar.zst`); runs on the API host, no sudo for the caller |
| `operations` | `--limit N` |
| `api serve` | `--host`, `--port` (systemd runs this) |
| `panel` | `--host`, `--port`, `--prefix`, `--api-url` |

`--dry-run` on `create`/`destroy` prints the exact argv it
would run, including the selected node, placement score, skipped nodes with
reasons and the GPU allowlist when applicable.

`mvm exec instance -- CMD` runs one command and returns its text stdout/stderr, with
no ssh and no guest key. `--stdin` reads this process's stdin **bytes** and
passes them to the guest command:

```sh
mvm exec instance --stdin -- md5sum < 1MB.bin
```

The payload is buffered in memory and sent as one base64 field in the exec
request. Without `--stdin`, exec behaves exactly as in 0.7.1. Exec
stdout/stderr stay text responses in 0.8.0, so binary stdout is not guaranteed;
byte-exact two-way transfer arrives with `mvm cp` in 0.8.1.

### GPU sharing

A GPU is leased by an instance, not by a node, and the lease follows the
running state. Two instances can hold the same GPU when the lease is `shared`:

```bash
mvm create llm1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm create cast1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm gpu list                  # LEASED_TO: llm1, cast1   MODE: shared, shared
mvm gpu mode cast1 exclusive  # refused while llm1 still shares it
```

- `gpu.mode` (config) is the default for `create` without `--gpu-mode`;
  `gpu.allow_shared: false` pins everything to exclusive.
- An **exclusive** holder blocks everyone; asking for exclusive while shared
  holders exist is refused (a GPU cannot be un-shared from under a running instance).
- `mvm gpu list` reports `AVAILABLE` for the *default* mode: a GPU held by
  shared leases shows `no` while `gpu.mode: exclusive`, because a plain
  `create` would be refused - pass `--gpu-mode shared` (or set the default).
- mvm does not schedule around the contention inside the GPU: two inference
  servers on one iGPU simply share VRAM/queueing. Use `shared` only where that
  is acceptable (an iGPU with a small model, or a GPU with MPS/MIG). VRAM
  reservations (below) keep the *sizes* honest, not the compute time.

#### VRAM reservations and usage

A shared lease can reserve VRAM, and mvm measures what each instance really
holds:

```bash
mvm create llm1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 10G
mvm create img1 --profile gpu --gpu nvidia-gpu0 --gpu-mode shared --gpu-mem 8G
# -> refused: 16G GPU, 10G reserved, 8G would overcommit it (free: 6G)
mvm gpu usage
# fogrex-pve:nvidia-gpu0: ...  used 5.7G / 15.9G  reserved 10G  free to reserve 5.9G
# GPU                     INSTANCE  MODE    RESERVED  USED  STATUS
# fogrex-pve:nvidia-gpu0  llm1      shared  10G       5.7G  ok
mvm gpu mem llm1 6G          # shrink (or grow, if it still fits)
```

- **Reservations are bookkeeping.** The reservations of a GPU's shared holders
  may not add up to more than its memory: `create`, `start` and `gpu mem` are
  refused when they would. Nothing inside the GPU enforces the number - a
  process can still allocate past it - so `mvm gpu list` / `gpu usage` flag an
  instance that does (`over`). Tell the workload its budget too (e.g. vLLM
  `--gpu-memory-utilization`, PyTorch `set_per_process_memory_fraction`).
- An exclusive lease owns the whole GPU; its `--gpu-mem` is only remembered
  for a later switch to shared. A shared lease without a reservation is not
  counted (`unreserved`); `gpu.require_reservation: true` refuses it.
- The reservation lives on the instance: `stop` releases the lease, `start`
  re-takes it with the same size (refused if the GPU filled up meanwhile).
- **Capacity** is measured (`nvidia-smi` memory.total; amdgpu
  `mem_info_vram_total`, plus GTT for `memory: unified` APUs) unless
  `gpu.vendors.<vendor>.vram` sets it. A GPU on another node needs `vram` in
  the config; without a capacity a reservation is recorded but not checked.
- **Usage** is per process, attributed to an instance through its cgroup
  (`/lxc/<vmid>/`): `nvidia-smi --query-compute-apps` (CUDA processes; a
  graphics-only client counts in the board total only) or amdgpu `fdinfo`
  (needs root, as the API runs). Memory used by the host or by containers mvm
  does not own is listed separately. `gpu.usage: false` turns the probe off.
- The devices are attached at container start, so a mode switch on a running
  instance is a bookkeeping change - both instances already have `/dev/kfd` etc.

### Volume ergonomics details

* `volume attach` defaults the mount path to `volume_default_mount`
  (`/workspace`).
* Attaching a volume that is attached elsewhere automatically detaches it first,
  then attaches it to the new instance (reported as `moved from`).
* PVE cannot hot-remove or hot-add a container mount point, so attach/detach on a
  **running** instance stops it, applies the `mp[n]` change and starts it again,
  reporting `restarted: true`. If the start fails, the config change is rolled
  back, the container is started again, and the command fails loudly with both
  errors. `--no-restart` refuses instead of cycling a running container.
* There is no per-volume quota: a volume is a plain host directory, so the only
  limit is the filesystem it sits on. `volume inspect` shows the source
  directory, node, on-disk usage and free space.

## Web panel

A single-page control panel served by `mvm panel` (or the `mvm-panel` service):

```bash
mvm panel                       # http://127.0.0.1:8790/
mvm panel --port 8790 --prefix /mvm   # mount under a URL prefix behind a proxy
```

- **Token never reaches the browser.** The panel process holds the API bearer
  token (`/etc/mvm/token`) and proxies `/api/*` → `http://127.0.0.1:8787/v1/*`
  server-side. The SPA only ever talks to same-origin `/api`.
- Views: **Overview** (animated CPU/RAM/rootfs rings, storage bars, GPU-fabric
  leases, operations feed), **Instances** (cards, start/stop/restart/destroy,
  shell hint), **Volumes** (rack view with attach/detach/adopt), **Create**
  (profile cards + dry-run plan preview).
- No build step, no CDN, no fonts fetched: plain ES modules + CSS under
  `/opt/mvm/web/`. Respects `prefers-reduced-motion`.
- Polls the API every ~2.5 s.

**Security**: the panel is unauthenticated by design *because* it holds the
token. Keep it on loopback, or publish it only behind a proxy that adds
authentication (e.g. a reverse proxy that requires a login). Same-origin +
JSON-only
guards stop browser CSRF, not someone who can reach the port.

See `docs/panel.md` for the request flow, flags and endpoint list.

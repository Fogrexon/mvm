# mvm — managed virtual environment control plane

`mvm` (v0.8.0) manages unprivileged LXC containers across a Proxmox VE cluster,
and **Cua Spaces**: a Space is one LXC, created and driven by the Cua Spaces
runtime through a JSON provider (see [Cua Spaces](#cua-spaces)).
It owns the full lifecycle (`create / start / stop / restart / destroy`), node
placement, resource profiles, persistent volumes, GPU leases, reconciliation with
live Proxmox state, a SQLite state database and a small REST API.
It also gives you a keyless way into **any** container on the node — mvm-managed
or hand-managed infra — with `mvm enter` / `mvm exec` (no sshd, no guest keys).
On a node, operators use the CLI over a unix socket: **no `sudo`, no group and no
shared secret** ([Access model](#access-model)). Pods find each other by name
(`mvm dns`, a managed `/etc/hosts` block) and a pod port can be published on the
bridge for the other pods (`mvm expose`) — both **cluster-internal only**: mvm
publishes nothing to the outside world, a gateway pod does that
([Networking](#networking-and-exposure)). Two extras round it out: a
**graphical web panel** (`mvm panel`, boat.dev-style mission control) and
**federation** — one `mvm` can drive other `mvm` instances over HTTP to manage
their containers ("pods") from a single place.

**Contents:** [Install](#install) · [Architecture](#architecture) ·
[Security invariants](#security-invariants) · [Configuration](#configuration) ·
[Access model](#access-model) · [REST API](#rest-api) · [Usage](#usage) ·
[Agent tokens](#agent-tokens-letting-a-container-drive-other-containers) ·
[Cua Spaces](#cua-spaces) · [Address allocation](#address-allocation-dhcp-vs-static-pool) ·
[Networking](#networking-and-exposure) ·
[Reconciliation](#reconciliation-semantics) · [Service management](#service-management) ·
[Web panel](#web-panel) · [Federation](#federation-manage-other-mvm-instances)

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
├── dev/                      the mvm development container (host + guest
│                             helpers); never installed to /opt/mvm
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
    ├── images.py             OCI image -> LXC template containers (Cua Spaces)
    ├── spaces.py             Cua Spaces: one Space == one Proxmox LXC
    ├── dns.py                pod names: the managed /etc/hosts block
    ├── expose.py             internal port publishing (bridge -> pod)
    ├── reconcile.py          cluster-wide DB ↔ Proxmox drift report and --fix
    ├── api.py                REST API (TCP + operator unix socket)
    ├── providers.py          federation: remote mvm instances over HTTP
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
building the base LXC template, first instance, volumes, panel, federation,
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
re-login (see [Access model](#access-model)).

Then build one base template (see [INSTALL.md §4](INSTALL.md#4-build-the-base-lxc-template-required))
and `mvm create demo --profile lightweight`.

Services installed by `deploy.sh`:

| Unit | What | Listens on |
| --- | --- | --- |
| `mvm-api.service` | REST API: operator socket (uid auth) + TCP (bearer token) | `/run/mvm/mvm.sock`, `127.0.0.1:8787` |
| `mvm-panel.service` | web panel (token-injecting proxy) | `127.0.0.1:8790` |
| `mvm-reconcile.timer` | `mvm reconcile --fix` every 5 min | — |
| `mvm-space-autogrow.timer` | Space disk autogrow every 15 min | — |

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
pip install "git+https://github.com/Fogrexon/mvm.git@v0.8.0"
```

Anything that actually mutates the cluster still has to run on a node (it shells
out to `pct`/`pvesh`); use `mvm.providers` to drive a remote node over HTTP.
See **[docs/library.md](docs/library.md)**.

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
          created_at, state, tags, node)
volumes(name PK, path, created_at, node)
volume_attachments(volume, instance, mount_path, PRIMARY KEY(volume, instance))
gpu_leases(gpu_id PK, instance, mode, acquired_at)
operations(id PK, ts, action, target, result, detail)
```

Older databases are migrated in place: `node` columns are added and existing
rows are backfilled with the configured/only node on first use, and the columns
of removed features are dropped. GPU lease ids are `<node>:<gpu-id>` (e.g.
`pve1:nvidia-gpu0`); pre-multi-node leases are prefixed automatically.

## Security invariants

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
   token never has to leave `root 0600`. See [Access model](#access-model).
8. **GPU leases** are `exclusive` by default (one holder at a time, per node
   id) and follow the **running** state: `stop` releases this instance's lease
   so a parked pod cannot block every other GPU pod, and `start` re-acquires it
   (refusing with a clear error when an exclusive holder got there first).
   `shared` mode lets several pods hold the same GPU: the hardware is then
   contended by them, which is the operator's decision (`gpu.mode: shared` as
   the default, or `create --gpu-mode shared` / `gpu mode NAME shared` per
   instance). An exclusive lease always wins: it blocks new holders, and asking
   for `exclusive` while shared holders exist is refused. `create --no-start`
   does not park a GPU either.

9. **Nothing is exposed outside the cluster.** `mvm expose` binds the bridge
   address (`api.agent_host`) only, never `0.0.0.0`, and mvm never edits
   firewall or NAT rules. Publishing to another machine is a gateway pod's job;
   pods reach each other over the bridge
   ([Networking](#networking-and-exposure)).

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
| `api.socket_operators_file` | `/etc/mvm/operators` | who may use it ([Access model](#access-model)) |
| `api.socket_groups` | `[]` | optional: also accept these groups |
| `api.socket_mode` | `0666` | `0666` = authorise per request, `0660` = group gate |
| `storage.rootfs` | `local-lvm` | storage for instance rootfs |
| `storage.templates` | `local` | storage holding the LXC template |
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
| `gpu.device_mode` | `0666` | device node mode inside the container |
| `gpu.vendors.*.candidates` / `globs` | — | local inventory sources (stat'ed) |

Profiles (`profiles:`): `lightweight` 2c/2G, `standard` 4c/8G, `heavy` 8c/24G,
`gpu` 8c/24G + 1 GPU, `xl` 16c/48G. Each defines `cores`, `memory_mb`,
`swap_mb`, `disk_gb`, `gpu`, `unprivileged`, `features`, `description`.

### Token

On API startup (and on `mvm api serve`) `/etc/mvm/token` is generated with
`secrets.token_hex(32)` if missing and forced to mode `0600`. Rotate by deleting
the file and restarting `mvm-api`. Local operators do not need it (they use the
socket); it is for the web panel, scripts over TCP and remote callers.

## Access model

Who may do what, and how they prove it:

| Caller | Transport | Credential | Rights |
| --- | --- | --- | --- |
| root, or a user in `/etc/mvm/operators` (or `api.socket_groups`) on the host | `/run/mvm/mvm.sock` | none - the kernel reports the uid (`SO_PEERCRED`) | operator (everything) |
| a script / the web panel / a remote mvm | TCP `api.host:api.port` | admin token (`/etc/mvm/token`, root 0600) | operator |
| an agent inside a guest | TCP `api.agent_host:api.port` | scoped agent token | what the token allows ([Agent tokens](#agent-tokens-letting-a-container-drive-other-containers)) |

There is nothing to join and nothing to log out of. `deploy.sh` records the
user who ran it; after that:

```bash
mvm token whoami            # kind=admin via=socket uid=... user=alice
mvm ls && mvm enter dev1    # no sudo, no group, no re-login

mvm operator ls             # who is allowed right now
mvm operator add bob        # ... or: sudo mvm operator add bob
mvm operator rm bob         # effective immediately
```

Why this instead of a `docker`-style group:

* **No group means no re-login.** A group is only read at login, so a fresh
  grant seems broken until the user logs out and back in, and every new machine
  needs `groupadd` + `usermod`. Here the daemon reads one small text file per
  request, so `mvm operator add` works in the current shell, on every machine,
  without touching `/etc/group`.
* **Auditable and copyable.** `/etc/mvm/operators` is one name per line next to
  the config; it goes into your provisioning (Ansible, cloud-init, a dotfiles
  script) as a file, not as a side effect of running `usermod`.
* **Groups still work** if you want them: `api.socket_groups: [mvm]` accepts
  members of those groups too (checked against the account database, so
  `gpasswd -d` is immediate). `socket_mode: '0660'` makes the socket file itself
  the gate instead.

Design notes:

* **Being listed is equivalent to the admin token.** An operator can exec as
  root inside any guest, attach host directories under the volume roots and
  pass GPUs through. Only add people you would give root on a guest.
* **The socket is connectable but not usable by everyone.** `api.socket_mode:
  '0666'` lets any local user *connect* - authorisation happens per request and
  a rejected peer gets 403 and is closed. That is the same exposure as the
  loopback TCP port, which every local user can already reach (and is refused
  without a token). Set `0660` if you prefer the filesystem to gate it too.
* **Nothing needs `direct` mode any more.** Every command goes through the API:
  `logs` is `POST /v1/logs`, `token issue --install` / `token install-cli` are
  done by the daemon, remote providers whose token files are root-only are
  reached through `POST /v1/providers/NAME/forward`, and the interactive
  console (`mvm enter`/`shell`) hands the caller's terminal to the daemon with
  `SCM_RIGHTS`, which runs `pct enter` on a pty it relays (resizes are relayed,
  exit codes come back). `--mode direct` remains as a break-glass path **for
  root only** when the API is down; a non-root user gets the precise reason
  instead (API not running, or not listed as an operator).
* **Audit.** Every mutating request is logged in the `mvm-api` journal with its
  caller (`by uid=1000(alice) via socket`, `by token #12 (worker)`), and console
  sessions are recorded in the operations log.
* **Agents never get the socket.** A guest has no path to `/run/mvm`, its
  installed CLI config pins `socket: ''`, and agent tokens cannot reach the
  console, provider-forward or operator routes at all.


## REST API

`mvm-api.service` runs `mvm api serve` as root on `127.0.0.1:8787` and on the
operator socket `/run/mvm/mvm.sock`. Over TCP every endpoint requires
`Authorization: Bearer <token>`; over the socket the caller's uid is the
credential (see [Access model](#access-model)).
Responses are JSON; errors use a non-200 status and `{"error": "..."}`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/health` | service, nodes, PVE reachability, DB counts |
| GET | `/v1/nodes` | per-node capacity, guests, GPUs, storages, placement flag |
| GET | `/v1/gpus` | GPU inventory (per node) + leases |
| GET | `/v1/profiles` | resource profiles |
| GET | `/v1/guests` | all cluster guests with mvm ownership flag |
| POST | `/v1/exec` | exec in any guest (`{"guest":"301","command":["hostname"]}`) |
| POST | `/v1/logs` | guest journal (`{"guest":"301","lines":200}`) |
| POST | `/v1/console` | interactive console - **unix socket only** (terminal fds via `SCM_RIGHTS`) |
| POST | `/v1/instances/{name}/agent` | (re)install the in-guest CLI |
| POST | `/v1/tokens` | issue a token (`"install": true` writes it into the running guest) |
| POST | `/v1/providers/{name}/forward` | relay one request to a remote provider (operator only) |
| GET | `/v1/operators` | who may use the operator socket |
| POST | `/v1/operators` | add an operator (`{"user": "alice"}`) |
| DELETE | `/v1/operators/{user}` | remove an operator |
| POST | `/v1/instances` | create (`dry_run` supported; response includes node) |
| GET | `/v1/instances` | list owned instances (includes node) |
| GET | `/v1/instances/{name}` | inspect (DB + live config + node) |
| DELETE | `/v1/instances/{name}` | destroy (`?dry_run=true`, `?force=true`) |
| POST | `/v1/instances/{name}/start` | start |
| POST | `/v1/instances/{name}/stop` | stop |
| POST | `/v1/instances/{name}/restart` | restart |
| POST | `/v1/instances/{name}/exec` | exec in a managed instance |
| POST | `/v1/volumes` | create volume |
| GET | `/v1/volumes` | list volumes |
| GET | `/v1/volumes/{name}` | inspect volume (source, usage, attachments) |
| DELETE | `/v1/volumes/{name}` | remove (`?force=true`, `?keep_directory=true`) |
| POST | `/v1/volumes/{name}/attach` | attach (`instance`, optional `mount_path`, `no_restart`) |
| POST | `/v1/volumes/{name}/detach` | detach (`instance` optional, `no_restart`) |
| GET | `/v1/update` | current version, latest release, whether it is newer |
| POST | `/v1/update` | install (operator only; `{"version","rollback","no_restart"}`) |
| GET | `/v1/sessions` | open sessions |
| POST | `/v1/sessions` | start one (`{"instance","command"?,"rows","cols"}`) |
| DELETE | `/v1/sessions/{id}` | kill it |
| POST | `/v1/sessions/{id}/attach` | hijack the connection into the terminal stream (operator socket only) |
| GET | `/v1/names` | pod name -> address (the `/etc/hosts` block) |
| POST | `/v1/names/sync` | rewrite the block (`{"name": "..."}` for one guest) |
| GET | `/v1/exposures` | published internal ports |
| POST | `/v1/exposures` | publish (`{"name","instance","guest_port","listen_port"?}`) |
| DELETE | `/v1/exposures/{name}` | stop publishing |
| POST | `/v1/reconcile` | drift report (`{"fix": true}` for fixes) |
| GET | `/v1/operations?limit=N` | operations log |
| GET | `/v1/spaces` | Cua Spaces (one Space = one LXC) |
| POST | `/v1/spaces` | create a Space (image resolve + clone + boot + ready) |
| GET | `/v1/spaces/{name}` | Space state and endpoints |
| DELETE | `/v1/spaces/{name}` | destroy a Space (`?force=true`) |
| POST | `/v1/spaces/{name}/start` \| `/stop` | power |
| POST | `/v1/spaces/{name}/exec` | `{"argv":[...],"env":{}}` -> exit/stdout/stderr (base64) |
| GET | `/v1/spaces/{name}/endpoints` | `{"host":"...","ports":{"3211":3211}}` |
| GET | `/v1/spaces/images` | image cache (template containers) |
| POST | `/v1/spaces/images` | build an OCI image into a template (`{"reference":"..."}`) |

Both exec routes (`/v1/exec` and `/v1/instances/{name}/exec`) accept one
additive field: `stdin_b64`, the base64-encoded bytes for the guest command's
stdin. Omit it and the request, response and behaviour are identical to 0.7.1;
invalid base64 returns `400`. The bytes are buffered in memory before the call
and handed to `pct exec` unchanged.

`api.max_stdin_bytes` (default `8388608`) caps the **decoded stdin payload**
on **these two exec routes only**; the HTTP body allowance is derived from it
internally (`ceil(limit * 4/3)` plus a small JSON margin), so the configured
number always means payload bytes. The general `api.max_body_bytes` (default
`1048576`) is unchanged for every other route. Exec stdout/stderr remain text
responses in 0.8.0: with
`--stdin`, binary stdout is decoded with replacement characters and is not
guaranteed. Byte-exact two-way transfer arrives with `mvm cp` in 0.8.1; until
then `contrib/push2pod` remains the way to put a file into a guest.

Examples (as a member of the `mvm` group, no token):

```sh
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/auth/whoami
curl -s --unix-socket /run/mvm/mvm.sock http://mvm/v1/instances
```

With the admin token over TCP:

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

## Usage

`mvm` is a thin wrapper (`/usr/local/bin/mvm`) around the API. On a node it talks
to `mvm-api` over the operator socket, so root and the users listed in
`/etc/mvm/operators` run every command - `enter`, `logs` and
`token issue --install` included - without `sudo` (see
[Access model](#access-model)). Inside a guest the same binary uses the scoped
agent token, and `--provider NAME` reaches another mvm installation.

Every command documents itself: `mvm <command> [<action>] --help`.

Global options:

| Option | Meaning |
| --- | --- |
| `-o, --output {table,json}` | output format (default `table`) |
| `--config PATH` | config file (default `/etc/mvm/config.yaml`, else `~/.config/mvm/config.yaml`) |
| `--mode {api,direct}` | transport override for one call (`direct` = in-process, root only) |
| `--provider NAME` | act on a federated provider instead of this node ([Federation](#federation-manage-other-mvm-instances)) |
| `--version`, `--help` | version / help |

### Everyday use

```sh
mvm ls                        # owned instances (aliases: list, pods)
mvm ls --all                  # + every federated provider (PROVIDER column)
mvm nodes                     # per-node capacity, guests, GPUs, placement flag
mvm guests                    # every cluster guest, with mvm ownership flag
mvm gpu list                  # GPU inventory and leases (LEASED_TO / AVAILABLE)
mvm profile list              # lightweight / standard / heavy / gpu / xl
mvm ip pool                   # static address pool usage

mvm create dev1 --profile standard
mvm create gpu1 --profile gpu --gpu nvidia-gpu0
mvm create gpu2 --profile gpu --gpu amd-igpu0 --gpu-mode shared   # share one GPU
mvm gpu mode gpu1 shared     # switch an existing instance, no restart
mvm create dev2 --profile lightweight --dry-run   # placement + argv, no changes
mvm inspect dev1
mvm start dev1
mvm stop dev1
mvm restart dev1
mvm destroy dev1 --dry-run
mvm destroy dev1

mvm enter dev1                # persistent shell: Ctrl-P Ctrl-Q detaches
mvm enter dev1                # ... run it again to re-attach to that shell
mvm session ls                # open sessions (instance, command, age, size)
mvm session attach 3f2a1b    # join one from any terminal
mvm session kill 3f2a1b      # end it
mvm exec dev1 -- hostname     # one command, no ssh
mvm exec -t dev1 -- top       # a command with a terminal (session-backed)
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

mvm dns ls                               # pod name -> address
mvm dns sync                             # rewrite the managed /etc/hosts block
mvm expose add dsh-cast 7861             # publish on the bridge (pod-to-pod only)
mvm expose add dsh-llm 8080 --as 18080
mvm expose ls                            # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861

mvm update --check                       # is there a newer release?
mvm update                               # install it and restart mvm-api
mvm update --rollback                    # put the previous package back

mvm reconcile                            # drift report (read-only)
mvm reconcile --fix                      # repair DB drift, stale leases, state
mvm prune                                # dry-run: mvm-named guests with no DB row
mvm prune --force                        # destroy them (add --include-running)
mvm operations -n 20                     # audit log of every write
```

### Cua Spaces

```sh
mvm space ls                              # NAME VMID NODE STATUS CPUS MEM ENDPOINT IMAGE
mvm space create dev-a --cpus 4 --memory 8192 --env CUA_ENV_TOKEN=...
mvm space create dev-b --dry-run          # clone/set/mount/start plan, no changes
mvm space inspect dev-a
mvm space exec dev-a -- hostname
mvm space stop dev-a
mvm space start dev-a
mvm space rm dev-a
mvm space volume-attach demo data --path /data
mvm space volume-attach demo models --read-only
mvm space volume-detach demo data
mvm space resize demo --grow 8            # grow 16G -> 24G (online, ~1s)
mvm space resize demo --disk 32           # target size (grow only)
mvm space autogrow --dry-run              # grow spaces below 15% free
mvm space publish relay-test              # publish to the Cua relay
mvm space unpublish relay-test
mvm space images                          # OCI digest -> template container
mvm space image-build ghcr.io/trycua/linux:24.04
```

### Scoped agent tokens

```sh
mvm token whoami                          # what this credential may do
mvm token issue worker --actions inspect,exec,logs --ttl 7d
mvm token issue worker --spawn-profile lightweight --max-children 2 --install
mvm token issue worker --all --target '*' # wildcard (operator-trusted sandbox)
mvm token ls                              # ids, owner, actions, expiry, revoked
mvm token revoke 12
mvm token install-cli dev1                # force-refresh the mvm CLI inside a guest
```

`--install` writes the new token plus the CLI into the running guest
(local node only). See [Agent tokens](#agent-tokens-letting-a-container-drive-other-containers)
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
| `create NAME` | `--profile`, `--volume NAME:PATH` (repeatable), `--gpu ID`, `--gpu-mode {exclusive,shared}`, `--cores`, `--memory MB`, `--ip CIDR`, `--tags`, `--template`, `--onboot`, `--no-start`, `--dry-run` |
| `ls` / `list` / `pods` | `--all` (federated) |
| `inspect NAME` | — |
| `start` / `stop` / `restart NAME` | — |
| `destroy NAME` | `--dry-run`, `--force` (purge disks and options) |
| `enter [GUEST]` / `shell` | `--dry-run` (attaches to the instance's live session) |
| `exec GUEST -- CMD...` | `--timeout SECONDS`, `--stdin`, `-t`/`--tty` (`--stdin` and `--tty` are exclusive) |
| `session new INSTANCE [-- CMD...]` | `--attach` |
| `session ls` / `attach ID` / `kill ID` | `attach --dry-run` |
| `logs GUEST` | `--lines N` |
| `nodes` / `guests` / `ip pool` / `profile list` | — |
| `gpu list` | — (shows every holder: `LEASED_TO` is a list) |
| `gpu mode INSTANCE {shared,exclusive}` | switch one instance's lease mode |
| `providers` | `--probe` |
| `volume create NAME` | — |
| `volume adopt PATH` | `--name` |
| `volume attach NAME [INSTANCE]` | `--path`, `--shared`, `--no-restart` |
| `volume detach NAME [INSTANCE]` | `--no-restart` |
| `volume ls` / `volume inspect NAME` | — |
| `volume rm NAME` | `--force`, `--keep-directory` |
| `space create NAME` | `--image`, `--cpus`, `--memory MB`, `--disk GB`, `--env K=V` (repeatable), `--volume NAME:PATH`, `--ready-timeout`, `--dry-run` |
| `space exec NAME -- CMD...` | `--env K=V`, `--timeout` |
| `space resize NAME` | `--grow GB`, `--disk GB`, `--dry-run` |
| `space autogrow` | `--dry-run` |
| `space volume-attach NAME VOLUME` | `--path`, `--read-only`, `--no-restart` |
| `space volume-detach NAME VOLUME` | `--no-restart` |
| `space ls` / `inspect` / `start` / `stop` / `rm` / `publish` / `unpublish` / `images` / `image-build` | — |
| `reconcile` | `--fix`, `--include-remote` |
| `prune` | `--force`, `--purge`, `--include-running` |
| `token whoami` / `ls` / `revoke ID` / `install-cli NAME` | — |
| `token issue NAME` | `--actions`, `--all`, `--target`, `--ttl`, `--spawn-profile`, `--spawn-gpu`, `--spawn-volume`, `--max-children`, `--note`, `--install` |
| `operator ls` / `add USER` / `rm USER` | — |
| `dns ls` / `dns sync [INSTANCE]` | — |
| `expose add INSTANCE PORT` | `--as PORT`, `--name LABEL` |
| `expose ls` / `expose rm NAME` | — |
| `update` | `--check`/`--dry-run`, `--version X.Y.Z`, `--rollback`, `--no-restart` |
| `operations` | `--limit N` |
| `api serve` | `--host`, `--port` (systemd runs this) |
| `panel` | `--host`, `--port`, `--prefix`, `--api-url` |

`--dry-run` on `create`/`destroy`/`prune`/`space create` prints the exact argv it
would run, including the selected node, placement score, skipped nodes with
reasons and the GPU allowlist when applicable.

`mvm exec POD -- CMD` runs one command and returns its text stdout/stderr, with
no ssh and no guest key. `--stdin` reads this process's stdin **bytes** and
passes them to the guest command:

```sh
mvm exec POD --stdin -- md5sum < 1MB.bin
```

The payload is buffered in memory and sent as one base64 field in the exec
request. `--stdin` and `-t`/`--tty` are mutually exclusive: with a terminal the
tty is the command's input instead. Without `--stdin`, exec behaves exactly as
in 0.7.1. Exec stdout/stderr stay text responses in 0.8.0, so binary stdout is
not guaranteed; byte-exact two-way transfer arrives with `mvm cp` in 0.8.1.

### GPU sharing

A GPU is leased by an instance, not by a node, and the lease follows the
running state. Two pods can hold the same GPU when the lease is `shared`:

```bash
mvm create llm1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm create cast1 --profile gpu --gpu amd-igpu0 --gpu-mode shared
mvm gpu list                  # LEASED_TO: llm1, cast1   MODE: shared, shared
mvm gpu mode cast1 exclusive  # refused while llm1 still shares it
```

- `gpu.mode` (config) is the default for `create` without `--gpu-mode`;
  `gpu.allow_shared: false` pins everything to exclusive.
- An **exclusive** holder blocks everyone; asking for exclusive while shared
  holders exist is refused (a GPU cannot be un-shared from under a running pod).
- `mvm gpu list` reports `AVAILABLE` for the *default* mode: a GPU held by
  shared leases shows `no` while `gpu.mode: exclusive`, because a plain
  `create` would be refused - pass `--gpu-mode shared` (or set the default).
- mvm does not schedule around the contention inside the GPU: two inference
  servers on one iGPU simply share VRAM/queueing. Use `shared` only where that
  is acceptable (an iGPU with a small model, or a GPU with MPS/MIG).
- The devices are attached at container start, so a mode switch on a running
  instance is a bookkeeping change - both pods already have `/dev/kfd` etc.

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

## Agent tokens (letting a container drive other containers)

mvm has one **admin** token (`/etc/mvm/token`). It can do anything, so it must
never be copied into a container: an agent running untrusted code there could
destroy every instance, lease GPUs and delete volumes.

An **agent token** is issued for one instance and is deliberately weak. It is
the same idea as boat.dev's scoped in-sandbox key: an action set plus a
sandbox set, default deny, and `delete` limited to the children the token
created itself.

For a single operator-trusted sandbox (here called **agent**) the action and
target sets can be widened to the wildcard `*`, which grants every action -
including ones added by a later release - on every instance:

```bash
mvm token issue agent --all --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-profile heavy --spawn-profile xl --spawn-gpu \
    --spawn-volume apps --spawn-volume models \
    --max-children -1 --install
```

```bash
mvm token issue agent --actions inspect,exec,start,stop,restart,logs \
    --ttl 30d --install                 # self only
mvm token issue agent --target web ...             # may also operate web
mvm token issue agent --target '*' ...             # every instance, now and later
mvm token issue agent --actions '*' ...            # same as --all
mvm token issue agent --spawn-profile lightweight --max-children 2 ... --install
mvm token issue agent --spawn-profile gpu --spawn-gpu \
    --spawn-volume models --max-children 2 ... --install   # GPU + data disk
mvm token issue agent --spawn-profile standard --max-children -1 ... --install
                                    # -1 = unlimited children (stored as 0)
mvm token ls
mvm token revoke 6
```

`--install` writes the credential into the running instance (local node):

| Path | Content |
| --- | --- |
| `/etc/mvm/agent-token` | the token, mode 0600 |
| `/etc/mvm/agent.env` | `MVM_API_URL`, `MVM_INSTANCE`, `MVM_AGENT_TOKEN_FILE` |
| `/usr/local/bin/mvm-remote` | `mvm-remote METHOD PATH [JSON]` — curl wrapper |

```bash
# inside the container
mvm-remote GET  /v1/auth/whoami
mvm-remote POST /v1/instances/web/exec '{"command":["hostname"]}'
mvm-remote POST /v1/instances '{"name":"agent-t1","profile":"lightweight"}'
mvm-remote DELETE /v1/instances/agent-t1
```

### What a token may and may not do

| Allowed | Refused |
| --- | --- |
| `inspect` its own instance (and children/targets) | token administration: `/v1/tokens` (issue/revoke) |
| `exec` in itself, its children, its `--target`s | exec in an instance it neither owns nor targets |
| `start` / `stop` / `restart` / `logs` on those | stopping/restarting/deleting **itself** |
| `create` (with `--spawn-profile` + `--max-children`) | profiles the operator did not allow |
| `delete` **only its own children** (`delete-own`) | touching another token's children |
| `volumes`: create/adopt/attach/detach/remove host volumes | attaching to a volume's target it does not own |
| `spaces`: create/start/stop/exec/resize/publish Cua Spaces | `reconcile --fix` (operator only) |
| `tokens`: mint/revoke tokens **for instances it owns**, clamped to its own rights | minting for an instance it does not own, or granting more than it holds |
| `expose`: publish a port for **its own** instance (pod-to-pod) | publishing another pod's port |
| read-only `nodes` / `gpus` / `cpu` / `profiles` / `guests` / `operations` / read-only `reconcile` | |
| `--spawn-gpu` when `api.spawn.allow_gpu` is on | a GPU without the grant, or with the config gate off |
| `--spawn-volume NAME` for names in `api.spawn.allowed_volumes` | any other volume, and any volume not granted to the token |
| `*` (wildcard action) = all of the above, and future actions | still not: self-stop/self-delete, `reconcile --fix` |

Two rails stay even for a `*` token: it cannot stop/restart its own instance
(there would be nothing left inside to start it again) and it cannot delete
itself. Both are the only "you cannot come back from this" cases; the operator
admin token does them from the host.

### The token a new pod gets automatically

Nobody has to hand a pod a key: when a container is created (and on every
`start`, if the guest has no token file yet) `mvm.agent.provision()` runs and
writes the credential plus the CLI **into** the guest:

| Step | What happens |
| --- | --- |
| token | issued for that instance only: no `targets`, never expires |
| `/etc/mvm/agent-token` | the token, mode 0600, owned by the guest's first regular user (`api.agent_user`) |
| `/etc/mvm/agent.env` | `MVM_API_URL`, `MVM_INSTANCE`, `MVM_AGENT_TOKEN_FILE` |
| `/etc/mvm/config.yaml` | API-mode config pointing at that token file |
| `/usr/local/bin/mvm` + `/usr/local/lib/mvm` | the CLI itself (plus PyYAML vendored from the host) |

So inside a fresh pod `mvm ls`, `mvm exec ...` and `mvm token whoami` just work.
It is idempotent (a live token is kept and only the CLI is refreshed), best
*effort* (a failure is logged as `token.provision failed` in `operations` and
does not fail the create), and it retires stale rows when a pod is recreated
under the same name without the old token file.

**Which rights the automatic token gets**

| Pod created by | Token |
| --- | --- |
| the operator (admin token) | `api.agent_actions` - by default `inspect, exec, start, stop, restart, logs`; no `create`, no volumes, no targets |
| another token (e.g. `mvm create agent-worker-1` from inside agent) | the *creating* token's rights, clamped exactly like an explicit delegation: same actions, same spawn profiles/GPU/volumes, `max_children` no higher, `ttl` no longer - and **no targets** (a child has no say over its neighbours) |

`api.child_inherit: false` switches that second row to strict least privilege: a
spawned pod gets `api.agent_actions` like an operator-created one, so nothing a
pod spawns can itself spawn, mint tokens or move volumes unless you grant it
with `mvm token issue` afterwards. Either way the child can never exceed the
token that created it, and `api_tokens.parent_token` records the issuer.

`create` itself is default-deny: a token only carries it when it was issued with
`create` / `--spawn-profile` / `*`. An automatic token never includes `create`
unless its creator had it.

### Keeping the in-guest CLI current

A pod runs its own copy of mvm, so a host upgrade would otherwise leave agents
with an old CLI (`mvm dns`, `mvm expose`, ... missing). The control plane keeps
it in step:

- `create` and `start` install the CLI and write `/usr/local/lib/mvm/VERSION`.
- `reconcile --fix` (the 5-minute timer) reads that marker in every running
  guest and reinstalls only where it differs.
- `./deploy.sh --restart` does the same at the end of an upgrade and prints
  which pods were refreshed (`guest CLI refreshed: dsh: 0.5.0 -> 0.7.0`).
- `mvm token install-cli POD` forces a refresh by hand.

The comparison is one `cat` per running guest, so the timer stays cheap.

### Delegation: a pod can issue the key its child needs

An agent token that carries the `tokens` action may mint and revoke tokens for
the instances it owns - itself, its `--target`s and the children it created.
The agent token has it through `*`, so a pod can bootstrap its own pods without
the operator on the host:

```bash
# inside agent
mvm token ls                                   # only tokens it owns
mvm token issue agent-worker-01 --actions inspect,exec,logs --ttl 7d --install
mvm token revoke <id>
```

Delegation never escalates - the child is clamped to the issuer's own grants:

| Field | Clamp |
| --- | --- |
| `actions` | must be a subset of the issuer's actions (`*` only from a `*` token) |
| `targets` | instances the issuer owns; `*` only from a token with `targets '*'` |
| `spawn_profiles` | subset of the issuer's spawn profiles and of `api.spawn.allowed_profiles` |
| `spawn_gpu` | only if the issuer itself holds a GPU grant |
| `spawn_volumes` | subset of the issuer's spawn volumes |
| `max_children` | at most the issuer's own allowance (no `-1` upgrade) |
| `ttl` | capped at the issuer's remaining lifetime, so a child never outlives its parent |

The issuer is recorded in `api_tokens.parent_token` (0 = minted by the admin
token) and in the operations log, so a chain of keys can be traced back.

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "SELECT id,instance,actions,parent_token,revoked FROM api_tokens WHERE parent_token<>0;"
```

Spawn limits come from `api.spawn` (`allowed_profiles`, `max_children_cap`,
`max_cores`, `max_memory_mb`, `name_prefix`); the token's own `--spawn-profile`
/ `--max-children` are intersected with those caps. Children are named
`<parent>-<suffix>` by default and carry `instances.created_by_token`.

`--max-children -1` means *no limit* (stored as `0` in `api_tokens`), and
`api.spawn.max_children_cap: 0` disables the config-side cap. With both at 0 the
only ceilings left are `vmid_pool`, the IP pool, and host capacity. Widen an
existing token without re-issuing it (and losing the plaintext):

```bash
sudo sqlite3 /var/lib/mvm/mvm.db \
  "UPDATE api_tokens SET max_children=0 WHERE id IN (37,38);"
sudo systemctl restart mvm-api     # required after config.yaml changes
```

Hardware grants are doubly gated: config is the hard cap, the token narrows it.
Both default to deny, so enabling `allow_gpu` in config alone does **not** let an
existing token take the GPU:

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, gpu]  # `gpu` profile for GPU pods
    allow_gpu: true                                # config gate
    allowed_volumes: [models]                      # volume names a token may attach
    max_memory_mb: 24576                           # gpu profile default memory
```

### Example: an operator-grade agent sandbox

When one sandbox (here `agent`) is trusted like an operator, its token can carry
`actions=*`, `targets=*`, every profile, chosen volumes, `--spawn-gpu`, and
unlimited children:

```bash
mvm token issue agent --all --target '*' \
    --spawn-profile lightweight --spawn-profile standard --spawn-profile gpu \
    --spawn-gpu --spawn-volume models --max-children -1 --install
mvm token ls | awk '$2=="agent" && $NF=="no"'   # find the live row
mvm token whoami                                 # from inside agent
```

Config side (`/etc/mvm/config.yaml`):

```yaml
api:
  spawn:
    allowed_profiles: [lightweight, standard, heavy, gpu, xl]
    max_children_cap: 0     # 0 = the token's own --max-children is the only limit
    max_cores: 0            # 0 = no cap
    max_memory_mb: 0        # 0 = no cap
    allow_gpu: true
    allowed_volumes: [models, data]
    name_prefix: true
```

`name_prefix: true` keeps children named `agent-*`; it is a tidiness rule, not a
security one.

> A `targets='*'` / `volumes` token can move a host volume: `mvm volume attach`
> on a volume that is already mounted elsewhere **detaches it there first**.
> Attach volumes that other guests use with `--shared` (or not at all).

Registered volumes must live under `volumes_root` or one of
`volumes_extra_roots`. Directories outside `volumes_root` (for example a data
disk such as `/mnt/data`) are never chowned by mvm and are never deleted by
`mvm volume remove`; they only lose their registration.

```bash
mvm volume adopt /mnt/data/models --name models  # needs volumes_extra_roots: [/mnt/data]
mvm create demo-gpu --profile gpu --volume models:/models   # operator path
```

### Why the API listens on the bridge

Containers cannot reach `127.0.0.1`, so `api.agent_host` adds a second
listener on the bridge address with the same token checks:

```yaml
api:
  host: 127.0.0.1          # the host itself (and any proxy you run)
  agent_host: 192.0.2.9    # containers reach this one
```

Both listeners share the same handler; the admin token still only lives on the
host, and a proxy you run in front of it keeps pointing at the loopback
listener.

> `mvm-api.service` must run with `UMask=0022`, not `0077`. Proxmox extracts an
> unprivileged rootfs as the mapped uid, so with `0077` the `/var/lib/lxc/<vmid>`
> directory is created unreadable and `pct create` fails with
> `tar: ... Cannot open: Permission denied`.

## Cua Spaces

A **Space** is an isolated Linux machine that agents drive and people can
watch. Cua Spaces normally runs them as Docker containers on a host; here each
Space is an **unprivileged Proxmox LXC**, and Proxmox is operated by mvm.

```
cua CLI / SDK / app ──JSON protocol──> cua-runtime-proxmox ──HTTP──> mvm-api ──pct──> PVE
                                        (external runtime provider)        └─ LXC = Space
```

The integration point on the Cua side is its **external runtime provider**
protocol: an executable named `cua-runtime-<name>` in
`$CUA_HOME/runtime-providers/` (or on `PATH`) answers `info / doctor / start /
stop / resume / delete / status / endpoints / list / exec` as JSON on
stdin/stdout. mvm ships the Proxmox half; the provider (`cua-runtime-proxmox`,
installed separately) maps those verbs onto `/v1/spaces`.

### Image pipeline (OCI -> LXC template container)

`spaces` boots the canonical cua desktop image (Ubuntu 24.04 + XFCE +
`cua-spacesd`). Proxmox cannot pull an OCI image, so mvm converts it **once per
digest** with the static `crane` binary — no container engine, no daemon:

1. `crane digest` pins the image, `crane config` gives os/arch/entrypoint/env
2. `crane export` streams the flattened rootfs into a temporary directory
3. the image already ships the systemd units a VM boot needs
   (`/usr/lib/systemd/system/cua-*.service`); mvm enables them by creating the
   `multi-user.target.wants` symlinks, masks `supervisor.service` (the container
   variant's supervisor would start the desktop twice), empties
   `/etc/machine-id`, writes `/etc/cua/desktop.env` **without `HOME`**, and adds
   an `ExecStartPre` drop-in so `cua-spacesd` waits for the X display before it
   starts (spacesd detects the desktop only at startup)
4. the rootfs is packed to `local:vztmpl/cua-<os>-<arch>-<digest12>.tar.zst`
5. a **template container** (vmid 940-949) is created from it and recorded in
   `space_images`

### Space lifecycle

`mvm space create` copies the template container (`pct clone --full 1`: Proxmox
cannot linked-clone a container, and the 3.4 GiB copy takes under ten seconds
on the thin pool), applies cores/memory, writes the `cua-spacesd` token to
`/etc/cua/env-token` (0600, guest uid 1000) **while the guest is still stopped**,
starts it, waits for the guest IP and a TCP connect to `3211`, then records the
row in `spaces` with its endpoint.

Disks are thin-provisioned and start at `spaces.default_disk_gb` (16 GiB, of
which the image uses about 3.3 GiB), so an idle Space costs only its real data.
Growing is **online and takes about a second** (`mvm space resize NAME --grow 8`,
`--disk 32`); shrinking is not possible (ext4 on LVM-thin). `mvm space autogrow`
grows any running Space whose free space fell below
`spaces.autogrow.min_free_percent` (15%) by `spaces.autogrow.step_gb` (8) up to
`spaces.max_disk_gb` (64); the `mvm-space-autogrow.timer` runs it every 15
minutes and `mvm space start` checks once more when a Space boots.

`status` is read live from Proxmox, `stop`/`start` map to `pct stop`/`start`,
`delete` stops and destroys the container. `exec` runs through `pct exec`
(stdout/stderr are base64 in the REST API). v1 is local-node only: cloning,
`pct mount` and `pct exec` have no remote API equivalent.

### Per-Space persistent storage

A Space is disposable; its data does not have to be. Every Space gets a host
directory mounted at `/workspace` by default (`spaces.volume_per_space: true`,
under `<volumes_root>/spaces/<name>`, chowned to the unprivileged mapping):

```bash
mvm space create dev-a --volume data:/workspace   # explicit volume
mvm space create dev-b                             # -> spaces/dev-b:/workspace
mvm space volume-attach dev-b models --path /models --read-only
mvm space volume-detach dev-b models
mvm space inspect dev-b        # shows the mounted volumes
```

The directory is a plain host directory (same mechanism as `mvm volume`), so it
is **not** part of the container rootfs: `mvm space rm` deletes the container but
keeps the volume (`spaces.volume_keep_on_delete: true`), and a new Space can
mount the same directory again. Attaching to a running Space costs one
stop/start (~9 s); adding a mount at create time costs nothing.

### Publishing a Space to the Cua relay (open it from other devices)

A Space lives on this network. To open it from another computer, phone or the
Cua Spaces app, publish it to the Cua relay:

```bash
mvm space publish relay-test
# published space relay-test -> relay:space-<id>
#   URL: https://space-<id>.m.cua.sh   (open it from another device signed in
#         to the same Cua account)
#   direct address: <guest-ip>:3211
mvm space unpublish relay-test    # takes it off the relay, keeps it running
```

Requirements: the `cua` CLI of the user who owns `~/.cua` is signed in
(`cua auth login --remote` on a headless host, device code approved in a
browser), that user has `cua host setup --share spaces` so the computer is on
the relay, and `spaces.cua_user` / `spaces.cua_bin` are set in the mvm config.
mvm calls `cua spaces add <guest-ip>:3211 --token …` and
`cua spaces relay-register` as that user (`runuser`), then records the relay id
and URL in the `spaces` row.

`mvm space start` publishes a previously published Space again automatically
(the relay drops the tunnel when a Space stops, so a restarted Space gets a new
relay id and therefore a **new URL**; `mvm space ls` and `mvm space inspect`
always show the current one). The relay URL is gated by the Cua account: a
browser without a session gets `401 sign in: this computer accepts cua.ai
account tokens`.

### Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `spaces.enabled` | `true` | turn the Space API on |
| `spaces.default_image` | `ghcr.io/trycua/linux:24.04` | image used when a Space names none |
| `spaces.images` | one entry | images offered to Cua (`reference`, `title`, `default`) |
| `spaces.template_storage` | `local` | storage holding the rootfs tarball |
| `spaces.template_rootfs_storage` | `local-lvm` | storage for template containers |
| `spaces.template_vmid_start` / `_end` | `940` / `949` | template container vmid range |
| `spaces.template_disk_gb` | `16` | template/Space rootfs size (thin) |
| `spaces.default_cpus` / `_memory_mb` / `_disk_gb` | 4 / 8192 / 16 | per-Space defaults |
| `spaces.max_disk_gb` | `64` | hard ceiling for growth |
| `spaces.autogrow.min_free_percent` / `.step_gb` | 15 / 8 | grow when free space drops below this |
| `spaces.max_cpus` / `_max_memory_mb` | 16 / 49152 | limits refused before any pct call |
| `spaces.desktop_user` / `_uid` | `cua` / `1000` | guest user that runs the desktop |
| `spaces.spacesd_port` | `3211` | published guest port (cua-spacesd) |
| `spaces.ready_timeout_secs` | `600` | boot + spacesd readiness budget |
| `spaces.cache_dir` | `/var/lib/mvm/images` | conversion workspace |
| `spaces.crane` | `/usr/local/bin/crane` | static OCI client |
| `spaces.hostname_prefix` | `cua-` | guest hostname prefix |
| `spaces.volume_per_space` | `true` | give every Space a volume at `volume_mount` |
| `spaces.volume_mount` | `/workspace` | guest mount path for that volume |
| `spaces.volume_keep_on_delete` | `true` | keep the directory when a Space is deleted |
| `spaces.cua_user` | (empty) | user whose `~/.cua` is signed in (enables publish) |
| `spaces.cua_bin` | `cua` | `cua` CLI used for publishing |

Spaces share the instance `vmid_pool` (350-399) through the same atomic
reservation table, and the `spaces` table records ownership exactly like
`instances` does: `mvm` only destroys what it created.

### Safety notes

* unprivileged containers with `nesting=1,keyctl=1`
* the spacesd token lives only in `/etc/cua/env-token` inside the guest (never
  on a command line, never logged)
* `restrict_network` is not implemented yet: a Space is on the normal bridge and
  can reach the LAN. Enforcing “internet only” through the PVE firewall is the
  next step
* the template container and the tarball are kept, so a rebuild is cheap and an
  image can be re-cloned without a new export

## Address allocation (DHCP vs. static pool)

By default `mvm create` lets the container take a **DHCP** lease. That is fine
for a handful of guests but has two failure modes at scale:

- the router's DHCP range runs out (a `/24` router default of 64 leases is easy
  to exhaust with phones, laptops and containers), and
- many containers booting at once contend for leases and come up slowly or not
  at all.

Both are solved without touching the containers: either widen the router's
DHCP range, or let mvm hand out **static** addresses from its own pool.

```yaml
network:
  default_ip: dhcp          # dhcp | manual | pool | CIDR
  cidr: 24
  ip_pool:
    start: 192.0.2.200   # keep OUTSIDE the router's DHCP range
    end: 192.0.2.249
    exclude: []
```

```bash
mvm create web-01 --ip pool       # static from the pool
mvm create web-02                 # DHCP (default)
mvm create web-03 --ip 192.0.2.60/24
mvm ip pool                       # usage: total / used / free + allocations
```

`default_ip: pool` makes the pool the default for every new instance. The
allocator skips addresses that are already recorded, configured on any guest, or
answering on the LAN, and it persists the address on the instance so
`mvm inspect` shows it and `mvm ip pool` can report usage.

> **Template gotcha.** A base LXC template built from a running container can
> carry that container's `/var/lib/dhcp/dhclient.*.leases`. Every clone then
> asks for that same old address, gets `DHCPNAK`, and ends up with no IP. Clear
> the lease files when building the template (see INSTALL.md step 4); this is
> covered in the troubleshooting table too.

## Networking and exposure

Every instance gets a bridged interface on `network.bridge` (`vmbr0`) and an
address (DHCP, `--ip`, or the static pool). Pods talk to each other over that
bridge; mvm adds two conveniences on top of it, both **inside** the cluster:

### Names (`/etc/hosts`)

`mvm dns sync` writes one managed block into every running managed guest:

```
# >>> mvm names (managed by mvm, edits are overwritten) >>>
10.0.0.31	dsh-llm dsh-llm.mvm
10.0.0.32	dsh-cast dsh-cast.mvm
# <<< mvm names <<<
```

- `mvm dns ls` prints the name -> address map (static `--ip` first, otherwise
  what the guest reports via `hostname -I`).
- `mvm dns sync [INSTANCE]` rewrites the block; `create` and `start` refresh it
  automatically, and `reconcile --fix` (the 5-minute timer) keeps it current.
- The block is delimited, so everything else in `/etc/hosts` survives. A guest
  never names itself, and stopped guests are skipped.
- Both `<name>` and `<name>.mvm` resolve, so `curl http://dsh-cast:7861` works
  from any other pod.

No DNS server, resolver change or daemon is involved.

### Persistent sessions (`mvm enter`, `mvm session`)

A shell that survives the terminal, the network and an API restart - the same
model `docker exec -it` / `docker attach` use, adapted to `pct`:

```
client ──framed stream over the operator socket──► mvm-api ──relay──► holder
                                                                       │ pty
                                                                       ▼
                                                          pct enter/exec in the guest
```

- `mvm enter POD` opens a session (or **re-attaches** to the one already
  running for that pod). `Ctrl-P Ctrl-Q` detaches; the shell keeps running.
- `mvm session new POD [-- CMD]`, `mvm session ls`, `mvm session attach ID`,
  `mvm session kill ID`.
- `mvm exec -t POD -- CMD` runs one command with a terminal.
- The holder is a separate process in its own systemd unit, so restarting or
  upgrading `mvm-api` does not kill your shell; closing the lid, losing the
  network or killing the CLI only detaches.
- A 256 KiB scrollback is replayed on attach, several clients can share one
  session, and window size changes are forwarded to the pty.
- Sessions end with the pod (`stop`/`destroy`), when the command exits (the exit
  code comes back to the client), or with `mvm session kill`.

### Internal ports (`mvm expose`)

A pod that serves something gets a stable address on the host's bridge
interface; the listener re-resolves the guest address for every connection, so a
recreated pod keeps its published port:

```bash
mvm expose add dsh-cast 7861              # -> 10.0.0.9:17861 (auto from the range)
mvm expose add dsh-llm  8080 --as 18080   # pick the port yourself
mvm expose ls                             # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861
```

- The listener binds `api.agent_host` (the bridge IP) only - never `0.0.0.0` -
  so it is reachable from pods, not from outside. For traffic leaving the
  cluster use a gateway pod.
- Ports are allocated from `api.expose.range` (default `17000-17999`).
- Exposures are stored in the database and restored when `mvm-api` starts;
  `mvm destroy` removes an instance's exposures.
- An agent token needs the `expose` action and may only publish its own
  instances.

Typical layout:

```
pod-a ──► dsh-cast:7861          (names, direct)
pod-b ──► 10.0.0.9:17861         (mvm expose, stable across pod recreation)
outside ──► gateway pod (Caddy) ──► pod addresses   (the only public thing)
```

## Reconciliation semantics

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

## Updating

The repository is the source of truth. A tag builds a release (wheel +
`SHA256SUMS`) in CI, and `mvm update` installs exactly that artifact:

```bash
mvm update --check      # current / latest / whether it is newer
mvm update              # download, verify, swap, restart mvm-api
mvm update --rollback   # put the previous package back
```

What it does:

1. asks GitHub for the latest release of `update.repo` (`Fogrexon/mvm`),
2. downloads the wheel and `SHA256SUMS`, and **refuses** on a checksum
   mismatch or a wheel whose internal version differs from the tag,
3. unpacks it next to the package and swaps `/opt/mvm/mvm` atomically (the
   previous tree stays at `/opt/mvm/mvm.prev`),
4. schedules `systemctl restart mvm-api` from a transient unit, so the API is
   not restarted by the request it is answering; the CLI waits until
   `/v1/health` reports the new version,
5. the in-guest CLIs catch up with the next `reconcile --fix` (or right away via
   `./deploy.sh --restart`).

Only the package directory is replaced - `deploy.sh`, `docs/` and `/etc/mvm/`
are untouched, and the database migrates itself on start.

Credentials: the repository is private, so a token is needed. `mvm update`
uses `$MVM_GITHUB_TOKEN`, then `/etc/mvm/github.token` (root, 0600), then
`gh auth token`. Publishing a release is `git tag vX.Y.Z && git push --tags`;
the `release` workflow builds and attaches the wheel.

## Service management

```sh
sudo systemctl status mvm-api
sudo systemctl restart mvm-api
sudo journalctl -u mvm-api -f
```

## Development container

For working on mvm itself there is an optional container in `dev/`: an
unprivileged pod with the checkout in a persistent volume that can install
that checkout on the node with `mvm-dev-deploy` (which runs `deploy.sh
--restart` through a small root agent, `mvm-dev-deployd`).

```bash
sudo dev/host/setup.sh          # create or repair the mvm-dev container
sudo mvm enter mvm-dev          # shell inside
cd /workspace/src
mvm-dev-check                   # CI gates that do not need Proxmox
mvm-dev-deploy                  # install this checkout + restart services
```

See [dev/README.md](dev/README.md) for the layout, the token scope and the
security trade-off (why the guest is unprivileged and what the agent can do).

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
- Polls the API every ~2.5 s; a provider chip row shows the local and any
  federated providers.

**Security**: the panel is unauthenticated by design *because* it holds the
token. Keep it on loopback, or publish it only behind a proxy that adds
authentication (e.g. a reverse proxy that requires a login). Same-origin +
JSON-only
guards stop browser CSRF, not someone who can reach the port.

See `docs/panel.md` for the request flow, flags and endpoint list.

## Federation: manage other mvm instances

One `mvm` can talk to other `mvm` installations over HTTP and manage their
containers from the same CLI/API:

```yaml
providers:
  - name: local                      # implicit
  - name: vps1
    url: https://vps1.example.ts.net:8787
    token_file: /etc/mvm/providers/vps1.token   # 0600, this provider's own token
    verify_tls: true
    timeout: 10
```

```bash
mvm providers --probe                 # name, kind, url, reachable, version, guests
mvm list --all                        # instances from every provider (PROVIDER column)
mvm list --provider vps1
mvm create work-01 --profile standard --provider vps1
mvm exec work-01 --provider vps1 -- hostname
mvm reconcile --include-remote        # remote providers are ignored unless asked
```

Design rules:

- Tokens are **per provider** (`0600`), never reused, never logged or returned.
- An unreachable provider is reported `reachable: false` with a short error and
  is bounded by its `timeout` — it can never hang the CLI or the API.
- The local node is never asked to act on a remote provider's behalf, and
  aggregate mutations do not exist: `--provider` must name exactly one provider.
- Volumes, Cua Spaces, GPU leases and profiles are **not** federated; only
  instance lifecycle/inspection and `exec`.
- Interactive `mvm enter --provider` is not possible (no TTY over HTTP) — use
  `mvm exec --provider`, or ssh/`pct enter` on that host.

`GET /v1/providers` exposes the same information as JSON for the web panel.

See `docs/providers.md` for remote-host setup, TLS, and limitations.

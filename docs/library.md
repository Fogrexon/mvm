# mvm as a library

`mvm` is a normal importable Python package: no build step, no compiled
extensions, and exactly one third-party dependency (`PyYAML`). The CLI, the REST
API and the web panel are thin layers over the same objects you can drive
yourself.

This page is about using `mvm` **from another Python program, on another
machine**, not about running the Proxmox control plane.

---

## 1. Install

From a source checkout (this is also the layout of `/opt/mvm`):

```bash
pip install /opt/mvm              # or: pip install .
pip install -e /opt/mvm           # editable, for hacking
```

Or build a distributable wheel and copy it anywhere:

```bash
pip install build && python -m build   # -> dist/mvm-0.5.0-py3-none-any.whl
pip install dist/mvm-0.5.0-py3-none-any.whl
```

That gives you the package, the `mvm` console script, `mvm-panel`, and the panel
assets under `site-packages/mvm/web/`.

If you would rather not install anything, `PYTHONPATH` works too — this is what
`/usr/local/bin/mvm` does:

```bash
PYTHONPATH=/opt/mvm python3 -c 'import mvm; print(mvm.__version__)'
```

Requirements: Python 3.11+, `PyYAML>=6`. Proxmox is **not** required to import
the package; only operations that actually talk to a node need `pct`/`pvesh`.

---

## 2. Where configuration and state come from

Nothing is hardcoded to a specific host, user or path. Resolution order:

**Config file** — `mvm.default_config_path()`

1. `$MVM_CONFIG`
2. `/etc/mvm/config.yaml` (if present and readable)
3. `$XDG_CONFIG_HOME/mvm/config.yaml` (default `~/.config/mvm/config.yaml`)
4. `/etc/mvm/config.yaml` as a fallback *name* for error messages

A missing file is not an error: `load_config()` merges the defaults underneath,
so `import mvm; mvm.load_config()` always returns a complete mapping. Defaults
that are Proxmox-specific (`storage.rootfs: local-lvm`, `network.bridge: vmbr0`,
`nodes: auto`) are simply defaults — override them in your config.

**State store (SQLite)** — `mvm.default_db_path()`

1. `/var/lib/mvm/mvm.db` when that directory exists and is writable
2. `/var/lib/mvm/mvm.db` when running as root (created on first use)
3. otherwise `$XDG_DATA_HOME/mvm/mvm.db` (default `~/.local/share/mvm/mvm.db`)

So on a laptop with no `/etc/mvm` and no root, everything lands under your home
directory and works out of the box.

---

## 3. Reading state (works anywhere)

The registry is plain SQLite and is the source of truth for *ownership* (which
guests mvm may destroy), volume attachments, GPU leases and the operations log.
Reading it needs no Proxmox access at all:

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    print(db.counts())                       # {'instances': 13, 'volumes': 13, ...}
    for inst in db.list_instances():
        print(inst["name"], inst["vmid"], inst["node"])
    for vol in db.list_volumes():
        print(vol["name"], vol["node"])
    for op in db.list_operations(limit=20):
        print(op["ts"], op["action"], op["target"], op["result"])
```

Schema is migrated in place on open, so an older database is upgraded
automatically (and read-only use never fails on migration errors).

---

## 4. Driving the control plane

The objects the CLI uses are public:

```python
import mvm

cfg = mvm.load_config()
with mvm.Database.open(cfg["db_path"]) as db:
    pve = mvm.pve.Pve()                      # thin wrapper around pct/pvesh/pvesm
    volumes = mvm.volumes.Volumes(cfg, db, pve)
    prov = mvm.provision.Provisioner(cfg, db, pve)

    print(prov.default_node())               # placement / nodes: auto
    print(prov.nodes_overview())             # per-node capacity
    print(volumes.owner_node())              # node holding volumes_root
```

| Module | Purpose |
| --- | --- |
| `mvm.config` | config loading, defaults, `*_settings()` normalisers |
| `mvm.db` | SQLite registry (`Database`), migrations, operations log |
| `mvm.pve` | `pct` / `pvesh` / `pvesm` wrappers plus node and guest discovery |
| `mvm.provision` | `Provisioner`: create, start, stop, destroy, placement |
| `mvm.volumes` | `Volumes`: host directories bind-mounted into containers |
| `mvm.spaces` | disposable CUDA workspaces with persistent per-space storage |
| `mvm.gpu` / `mvm.cpu` | hardware inventory and leasing |
| `mvm.tokens` | scoped API tokens |
| `mvm.providers` | federation: drive other mvm instances over HTTP |
| `mvm.reconcile` | drift detection between the DB and Proxmox |
| `mvm.dns` | `Hosts`: the managed `/etc/hosts` block that names the pods |
| `mvm.expose` | `Exposures`: bridge listeners that forward into a pod |

**Submodules are imported lazily.** `import mvm` is cheap and side-effect free;
`mvm.volumes` (or any other) is imported on first attribute access, so you pay
only for what you use. Every name in `mvm.__all__` is available directly.

---

## 5. Federation: use one host's library to drive another

`mvm.providers` speaks the same REST API the CLI uses, so a laptop can drive a
Proxmox node without `pct` on the laptop:

```yaml
# ~/.config/mvm/config.yaml
providers:
  - name: pve1
    url: https://pve1.example.ts.net:8787
    token_file: ~/.config/mvm/providers/pve1.token   # mode 0600
    verify_tls: true
    timeout: 10
```

```python
import mvm

cfg = mvm.load_config()
registry = mvm.providers.ProviderRegistry.from_config(cfg)
print(registry.names())                      # ['local', 'pve1']

for provider in registry.remotes():
    client = mvm.providers.RemoteClient(provider)   # HTTP client for one host
    print(provider.name, client.health())
    for row in client.list_instances():
        print(provider.name, row["name"], row.get("node"))
```

The local provider is implicit and always present; it uses the direct backend.

---

## 6. Embedded API / panel

Both servers are importable, so you can run them in-process (tests, a preview
environment, a different front door):

```python
import mvm

cfg = mvm.load_config()
mvm.api.serve(cfg, host="127.0.0.1", port=8787)      # REST API
mvm.panel.main(["--host", "127.0.0.1", "--port", "8790"])
```

Panel assets are looked up in this order, so a wheel install works without any
configuration:

1. `<package parent>/web` — source checkout, `/opt/mvm`
2. `<package>/web` — installed package data
3. `<sys.prefix>/share/mvm/web`
4. `/usr/local/share/mvm/web`

`$MVM_PANEL_ROOT` overrides everything.

---

## 7. What still needs a Proxmox node

Anything that mutates infrastructure shells out to `pct`, `pvesh` or `pvesm` and
therefore needs to run **on a node, as root**: creating/starting/stopping/
destroying guests, attaching volumes (the bind mount lives in `/etc/pve`),
building templates, GPU passthrough. The registry, configuration, token
handling, name validation and the HTTP client are host-independent.

A useful split for a tool that lives on a laptop: read the registry locally,
call `mvm.providers` for anything that changes the cluster.

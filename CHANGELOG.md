# Changelog

All notable changes to mvm are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [4.0.0] - 2026-12-05

### Changed

- BREAKING: `mvm expose` no longer binds `api.agent_host`. The address is now
  given per exposure and is **required**: `mvm expose add INSTANCE PORT --bind
  ADDR` (`POST /v1/exposures` takes `bind`; SDK `exposes.create(..., bind=)` /
  `create(name, instance, port, bind)`). `127.0.0.1` keeps the listener on the
  host; a host address on an outside network publishes it there. There is no
  default, and `0.0.0.0`, any IPv6 address and anything that is not an address
  are refused, so a port is never opened on every interface by omission.
- BREAKING: publishing a port is operator-only. The `expose` token action is
  gone (`RETIRED_ACTIONS`), `POST` / `DELETE /v1/exposures` are no longer
  classified for agent tokens, and the `expose` block in `authorize()` is
  removed. Choosing which host address to open is a decision about the host's
  network reachability, not about an instance. `GET /v1/exposures` stays
  readable with any token.
- The documentation no longer claims that exposures are cluster-internal.
  `network.bridge` is usually a bridge on an outside network, so an exposure
  was reachable from every machine on it. mvm still adds no firewall or NAT
  rule: how far a listener reaches is the host network's configuration.

### Removed

- Three hidden fallbacks that turned a failure into a plausible-looking
  success:
  - A state migration that could not run was swallowed, so every later read
    used a node nobody had chosen. `Provisioner` now propagates it.
  - A node whose GPU inventory could not be read was reported as having no
    GPUs, which is the claim GPU placement acts on. `gpu.inventory_for_node`
    and `pve.node_pci` now raise; `gpu.inventory_all(cfg, pve,
    unreachable=...)` reports the nodes it could not read instead of dropping
    them, and `place()` excludes such a node with the reason "GPU inventory
    unreachable" rather than "no matching GPU". `mvm nodes` shows
    `gpu_inventory: unreachable` for it.
  - `sync_names()` reshaped a failed names sync into `{"entries": {},
    "updated": []}`. It now propagates; a guest whose block could not be
    written is still reported per guest in `skipped` by `dns.Hosts.sync`.

### Fixed

- `mvm nodes` no longer hides a GPU discovery error behind an empty GPU list.

### Migration

- Existing exposures keep their stored `listen_address` and are restored on
  `mvm-api` start. Re-create them (`mvm expose rm NAME` then `mvm expose add
  ... --bind ADDR`) to change the address; re-registering is also the way to
  move an exposure onto a loopback listener.
- A stored agent token that still carries the `expose` action is now refused
  loudly (`action_forbidden`), like the retired `update` action. Revoke it
  (`mvm token revoke ID`) and issue a new token without `expose`.
- Scripts calling `mvm expose add INSTANCE PORT` without `--bind`, or the SDK's
  `exposes.create()` without `bind`, now fail instead of listening on
  `api.agent_host`. Add the address you meant.

## [3.1.0] - 2026-12-03

### Added

- Attach and detach GPUs on an existing instance: `mvm gpu attach INSTANCE
  [GPU] [--gpu-mode] [--gpu-mem]` / `mvm gpu detach INSTANCE`, and
  `POST` / `DELETE /v1/instances/{name}/gpu`. Both are refused unless Proxmox
  reports the container as stopped. Attach adds the GPU's device nodes as
  `devN` entries after any already there; the lease is taken at the next
  start as usual. Detach removes only GPU device nodes (other passthrough
  devices stay) and clears the GPU, mode and VRAM reservation. Agent tokens
  need `create` and may only do this on their own children; attaching also
  needs `api.spawn.allow_gpu` and a token issued with `--spawn-gpu`. SDK:
  `instances.gpu_attach()` / `gpu_detach()` (Python and Node).

- desktop-light control API (`desktop-ctl.py`) covers what a screen-driving
  agent needs: `scroll`, `drag`, `triple` and modifier-held (`modifiers`)
  pointer actions; `GET /cursor`; screenshot crop (`x,y,w,h`), `scale` and
  JPEG via `GET /screenshot`; `GET/POST /clipboard` (xclip, now installed);
  window ids and geometry in `GET /windows` (`items`, `active`) and
  `POST /window` (activate, close, kill, minimize, move, resize);
  `POST /launch` to start GUI programs detached with a log; key `repeat`,
  `keys` sequences, `hold` and `down`/`up`; and `features` in `/health` so a
  client can detect an older baked template. Rebake the template to get them.
- VRAM reservations for shared GPU leases. `mvm create --gpu-mem 6G`, the
  profile key `gpu_mem`, `mvm gpu mem INSTANCE SIZE` and
  `POST /v1/instances/{name}/gpu-mem` record how much VRAM an instance needs.
  The reservations of a GPU's shared holders may not exceed its memory:
  `create`, `start` and `gpu mem` are refused when they would overcommit it
  (checked atomically with the lease write). `gpu.require_reservation: true`
  refuses shared leases without one. Reservations are bookkeeping; nothing
  inside the GPU enforces them.
- Live VRAM usage per instance. `nvidia-smi` (per-process compute memory) and
  amdgpu sysfs/`fdinfo` are probed and each process is attributed to its
  container through its cgroup. `GET /v1/gpus` now carries `capacity_mb`,
  `reserved_mb`, `reservable_mb`, `usage` and, per lease, `mem_mb`, `used_mb`
  and `status` (`ok` / `over` / `unreserved` / `exclusive`); `?usage=0` skips
  the probe. `mvm gpu list` gains `VRAM_USED` / `RESERVED` columns, the new
  `mvm gpu usage` lists reserved vs used per instance, and the panel's GPU
  cards show a VRAM bar and every holder's use.
- Config: `gpu.usage`, `gpu.usage_timeout`, `gpu.vendors.<vendor>.vram`
  (capacity override) and `gpu.vendors.amd.memory` (`unified` APU memory =
  VRAM + GTT, or `vram`).
- SDKs: `instances.gpu_mem()`, `gpu_mem` on `instances.create()` and
  `gpus.list(usage=False)`.

### Fixed

- A pod whose token mvm re-mints (a recreated guest under the same name, or a
  fresh token after its old ones were revoked) no longer stays admin of the
  child pods its earlier token spawned. The earlier tokens are marked
  `detached` and left out of the pod's token family; the children keep
  `created_by_token` for audit and fall to the operator. Destroying an
  instance detaches its tokens too. An operator rotation with
  `mvm token issue --install` still keeps the pod's children.

- desktop-light: `/exec` held the X lock for the whole command (up to 300 s),
  freezing screenshots and input; it no longer takes the lock. `/type` passed
  the text as an argument, so text starting with `-` was parsed as an xdotool
  option; it is now read from stdin, and the controller runs under
  `C.UTF-8` instead of `C` for non-ASCII input.
- `create --no-start` and a failed create on a shared GPU released every
  holder's lease instead of only the new instance's.
- Security: an agent token whose `exec_targets` named another instance could
  change that instance's GPU lease mode (and VRAM reservation). Changing a
  lease now needs ownership.
- Security: a spawn token without the GPU grant could still get a GPU by
  choosing a profile with `gpu: true`. A GPU profile now passes the same
  `api.spawn.allow_gpu` + `--spawn-gpu` gate as `"gpu"` in the body.
- Security: any agent token could ask `POST /v1/reconcile` for `prune`
  (destroying orphan guests). `prune`, like `fix`, is now admin-only. A
  `prune` without `fix` also crashed with a NameError.
- `POST /v1/tokens` silently dropped `exec_targets` (the SDKs send it).
- Data loss: `mvm volume adopt .` (or the root's own path) registered the whole
  volumes root as one volume, and `mvm volume rm --force` on it deleted every
  volume. Adopting a root or a path that overlaps another volume is refused,
  and a root is never deleted.
- `reconcile --fix` marked every instance LOST when Proxmox could not be
  listed (pvesh down, or an empty guest list). It now reports only, and
  explains why in `fix_refused`.
- A failed start right after `create` kept the GPU lease of a stopped
  instance. A failed `restart` did the same, and a failed `start` on a
  running instance dropped the lease it was still using.
- Volume attach/detach on a running GPU instance re-took its lease without
  the VRAM reservation check and without `gpu.mode` defaults.
- The IP pool treated `10.0.0.5` as taken when a guest used `10.0.0.50`.
- An exposure whose listener could not start stayed registered. Destroying an
  instance left its exposure listeners open until mvm-api restarted.
- Migrating node-less GPU leases failed on a shared GPU (several rows).
- One unreadable storage definition made placement think the node had no
  storage at all.
- A spawn token's dry-run create was logged as a real `instance.spawn`.
- Security: a spawn token could give its child any fixed address (e.g. the
  gateway's). It may now only use `ip: pool`, `dhcp` or the default.
- Two creates running at once could both be handed the same `ip_pool`
  address. Addresses are now claimed atomically (`ip_reservations`), like
  vmids.
- vmids reserved by a create that crashed were never released
  (`clear_stale_reservations` had no caller). Claims older than six hours are
  now dropped when vmids are allocated.

### SDK 0.10.0 (Python and Node)

- Security: names were put into the URL unencoded, so a name such as
  `pod?force=true#` turned `destroy(..., dry_run=True)` into a real, forced
  destroy. Every name is now one encoded path segment.
- `instances.get()` returned an object with `name` / `vmid` unset: the API
  nests the row under `instance`. It is now flattened.
- `Instance.gpu` / `created`, `Operation.time` / `status`,
  `Exposure.address` and `Volume.host_path` / `instances` were always empty
  because the API names them differently. They are now filled from
  `gpu_id` / `created_at`, `ts` / `result`, `listen_address` and
  `path` / `attached_to`.
- 5xx responses were never retried (the retry code was unreachable), and the
  Node client did not even retry connection errors. Both now retry retryable
  requests.
- `restart` is no longer retried by default: a retry after a timeout rebooted
  the guest twice.
- Node: `min_api_version` compared versions place by place, so API 3.1.0
  was rejected as older than 0.9.0. `reconcile()` dropped `prune`.
  `exposes.create` accepts `listenPort`.
- Python: a non-JSON error page (e.g. a proxy's 502) is reported with its
  HTTP status instead of `invalid_json`.
- The README's install line pointed at the v0.9.0 tag.

## [3.0.0] - 2026-11-29

### Removed

- BREAKING: federation. The `providers` config block, `/v1/providers` and
  `/v1/providers/{provider}/forward`, the provider token files under
  `/etc/mvm/providers`, provider-aware CLI/SDK transports and all provider
  views in the panel are gone. mvm talks to the local API only.
- BREAKING: self-update. `mvm update`, `/v1/update`, the `update` token action
  and the `update.repo` config key are gone. Install releases with the normal
  `deploy.sh` upgrade path or a wheel over `/opt/mvm`.
- BREAKING: persistent sessions. `mvm session` (`new`/`ls`/`attach`/`kill`),
  `/v1/sessions`, the session holder/directory and its config key are gone.
  `mvm enter` is now a one-shot console again: it runs `pct enter` on the
  caller's terminal and returns its exit code; nothing survives a disconnect.
  `mvm exec -t/--tty` (which used the session machinery) is also gone; use
  `mvm enter` for a terminal and `mvm exec` for command output.
- BREAKING: the CPU sampler. `/v1/cpu`, `mvm/cpu.py`, the sample models and the
  panel's separate CPU view are gone. Per-node CPU figures stay in
  `/v1/nodes` and the overview rings.
- BREAKING: the `dev/` development container. `mvm-dev`, `mvm-dev-check`,
  `mvm-dev-deploy` and the root-side `mvm-dev-deployd` are deleted along with
  their deploy/CI/documentation hooks. `deploy.sh` no longer excludes or
  mentions `dev/`.
- BREAKING: `mvm token issue --all`. Use `--actions '*'` (the same wildcard).
- BREAKING: the `--provider` (`exec`) and `--include-remote` (`reconcile`)
  options, and the corresponding SDK arguments.

### Migration

- A stored agent token that still carries the `update` action is now refused
  loudly (`action_forbidden`) instead of silently keeping a grant with no
  route. Revoke it (`mvm token revoke ID`) and issue a new token.
- `mvm enter` no longer re-attaches to a detached shell. Run it again for a
  fresh console; use `mvm exec` for non-interactive commands.
- Replace `mvm token issue ... --all` with `mvm token issue ... --actions '*'`.
- Remove `session_dir`, `update:` and `providers:` from `/etc/mvm/config.yaml`;
  they are ignored. Existing `mvm update` installs should switch to
  `deploy.sh`. Existing `/etc/mvm/providers/` tokens can be deleted.
- The panel no longer has provider or CPU views; `/v1/cpu`,
  `/v1/providers` and `/v1/sessions` now return 404.

## [2.1.2] - 2026-11-29

### Fixed

- `mvm template build` pushed files into a container that was never started
  (`can only push files to a running CT` on the first live bake). The bake
  guest is now started explicitly, booted status and package-mirror DNS are
  awaited with loud timeouts, and the smoke stub refuses push into a stopped
  guest so the ordering cannot regress.

## [2.1.1] - 2026-11-29

### Fixed

- `mvm template build` picked a VMID already owned by an instance
  (`CT 352 already exists` on the first live bake). The reservation now
  skips DB instances, reservations, and live Proxmox guests under the same
  rule as instance creation, and a guest-list failure is a 502 instead of a
  guess.

## [2.1.0] - 2026-11-29

### Added

- `mvm template ls` / `mvm template build --builtin NAME`: server-side
  template baking. The API (running as root) runs the whole
  create-provision-cleanup-clone-export flow, so operators and `templates`
  holders bake templates with no sudo and no `pct` knowledge. Build VMIDs are
  reserved, concurrent builds are serialised, and failures always clean up
  both guests. `GET /v1/templates` lists the cache (read permission).

## [2.0.1] - 2026-11-29

### Fixed

- `/v1/nodes` storage `path` was always empty because the config was read
  from the per-node status endpoint (`GET /nodes/{node}/storage/{name}`),
  which carries no `path`. It now reads the cluster definition
  (`GET /storage/{name}`). Same-filesystem definitions stay separate rows
  with their real paths instead of looking like duplicate numbers.

## [2.0.0] - 2026-11-29

### Added

- `/v1/nodes` storage rows now carry their Proxmox `path`, so two definitions
  sharing one filesystem are distinguishable without guessing from numbers.
- The `browser` template (headless Chromium + Playwright + sshd/rsync, no X
  server; use `desktop-light` when a screen is needed).

### Changed

- BREAKING: outward vocabulary is `instance` only. All CLI help, examples and
  user-facing strings that said `pod` now say `instance` (or
  `instance name or VMID` for exec/enter/logs). Internal variable names and
  comments are unchanged.

### Removed

- BREAKING: the `mvm pods` alias for `mvm list`. Use `mvm list` or `mvm ls`.

## [1.0.3] - 2026-11-29

### Fixed

- `mvm/cli.py` still named `SpaceError` in the except tuple of `main()` after
  the Cua Spaces removal, so *any* failing command exited with a `NameError`
  traceback instead of the error message. `docs_cli_smoke.sh` now runs a
  deliberately failing command and fails when the traceback contains a
  `NameError`, so a removed name cannot survive in an exception tuple again.

## [1.0.2] - 2026-11-29

### Fixed

- `/v1/nodes` folded two storage definitions into one row only when their
  allowed content lists also matched. The content list is a per-definition
  restriction (a backup-only view of the same device), not part of the
  device's identity, so a directory storage and its backup-only alias stayed
  as two rows with identical numbers. The identity key is now type + host
  path.

## [1.0.1] - 2026-11-29

### Fixed

- `deploy.sh` called `systemctl enable` / `systemctl restart` with an empty
  timer list after the reconcile timer was removed, so an upgrade aborted
  before the services were restarted. The timer loops are now guarded by the
  array length.

## [1.0.0] - 2026-11-29

### Added

- `mvm exec --stdin` and the additive `stdin_b64` field on the exec routes,
  with an exec-only `api.max_stdin_bytes` payload limit (0.8.0/0.9.0).
- `spawn_templates` on agent tokens and `api.spawn.allowed_templates`, so an
  agent may choose only templates granted on both rails.
- Python and Node SDKs plus the generated route contract.
- The `desktop-light` template (Xvfb, openbox, noVNC, authenticated control
  API) and `docs/design-principles.md`.
- `mvm reconcile --prune`, which replaces the separate prune command.
- `ok` and `errors` in the reconcile report, and `aliases` in `/v1/nodes`
  storage rows when several names describe the same Proxmox storage.

### Changed

- BREAKING: `mvm start` is no longer idempotent. Starting an already running
  guest fails, GPU lease conflicts are refused, and a failed `pct start`
  always rolls the lease back. Use a dedicated operation instead of relying on
  the old "already running means success" behaviour.
- BREAKING: `mvm reconcile` is a manual diagnostic command. It no longer
  acquires or releases GPU leases, and no timer runs it in the background.
- `except ...: pass` and `check=False` are capped by
  `tests/no_swallow_smoke.sh`; new silent fallbacks are not allowed.
- `mvm reconcile --fix` exits non-zero and names the failed action instead
  of reporting success when `sync_names` or `refresh_guest_cli` fails.

### Removed

- BREAKING: `GET /v1/guests` and `mvm guests`. Unmanaged containers are no
  longer listed; `mvm exec` / `enter` / `logs` refuse anything that is not an
  mvm instance. Internal `cluster_guests()` use for VMID allocation,
  placement and orphan detection remains.
- BREAKING: `mvm prune` and `POST /v1/prune`; use `mvm reconcile --prune`.
- BREAKING: Cua Spaces and the `/v1/spaces*` routes.
- BREAKING: the volume `size_hint` field.
- The `mvm-reconcile.service` / `.timer` units and their deploy.sh enablement.

### Fixed

- A failed database write after `pct create` now destroys the container
  instead of leaving an orphan.
- Oversized stdin requests return a readable 413 instead of a broken pipe.
- `reconcile` text output no longer lists unowned container names.
- `/v1/nodes` folds storage aliases using Proxmox path/content instead of
  presenting two names with identical usage numbers as separate storages.

## [0.9.0] - 2026-11-28

Previous release. See the git history for details.

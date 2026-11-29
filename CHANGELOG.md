# Changelog

All notable changes to mvm are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

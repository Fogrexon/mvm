# Agent tokens

English | [日本語](ja/agent-tokens.md) | [简体中文](zh-CN/agent-tokens.md)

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
mvm token issue agent --actions '*' --target '*' \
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
mvm token issue agent --actions '*' ...            # wildcard
mvm token issue agent --spawn-profile lightweight --max-children 2 ... --install
mvm token issue agent --spawn-profile gpu --spawn-gpu \
    --spawn-volume models --max-children 2 ... --install   # GPU + data disk
mvm token issue agent --spawn-profile lightweight \
    --spawn-template local:vztmpl/mvm-desktop-light.tar.zst \
    --max-children 2 ... --install          # also needs the config gate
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
| `templates`: build a builtin LXC template server-side (`mvm template build`) - node root | custom provision scripts; deleting cached templates (host admin only) |
| `tokens`: mint/revoke tokens **for instances it owns**, clamped to its own rights | minting for an instance it does not own, or granting more than it holds |
| — | publishing a port (`mvm expose` is operator-only: it opens a host address) |
| read-only `nodes` / `gpus` / `profiles` / `guests` / `operations` / read-only `reconcile` | |
| `--spawn-gpu` when `api.spawn.allow_gpu` is on | a GPU without the grant, or with the config gate off |
| `--spawn-volume NAME` for names in `api.spawn.allowed_volumes` | any other volume, and any volume not granted to the token |
| `--spawn-template REF` for refs in `api.spawn.allowed_templates` | a template not granted to the token, or one the host config did not allow (empty config = nobody may choose) |
| `*` (wildcard action) = all of the above, and future actions | still not: self-stop/self-delete, `reconcile --fix` |

Two rails stay even for a `*` token: it cannot stop/restart its own instance
(there would be nothing left inside to start it again) and it cannot delete
itself. Both are the only "you cannot come back from this" cases; the operator
admin token does them from the host.

`templates` is the grant that reaches node root rather than just Proxmox
objects: building a template writes the template cache and runs `pct create` as
the root-run API, so an operator on the unix socket (uid auth) needs no sudo on
the caller side; an agent token needs the `templates` action. Give it only to an
instance that is already trusted with the node, never to a sandbox that runs
untrusted code. The wildcard `*` includes it.

### The token a new instance gets automatically

Nobody has to hand a instance a key: when a container is created (and on every
`start`, if the guest has no token file yet) `mvm.agent.provision()` runs and
writes the credential plus the CLI **into** the guest:

| Step | What happens |
| --- | --- |
| token | issued for that instance only: no `targets`, never expires |
| `/etc/mvm/agent-token` | the token, mode 0600, owned by the guest's first regular user (`api.agent_user`) |
| `/etc/mvm/agent.env` | `MVM_API_URL`, `MVM_INSTANCE`, `MVM_AGENT_TOKEN_FILE` |
| `/etc/mvm/config.yaml` | API-mode config pointing at that token file |
| `/usr/local/bin/mvm` + `/usr/local/lib/mvm` | the CLI itself (plus PyYAML vendored from the host) |

So inside a fresh instance `mvm ls`, `mvm exec ...` and `mvm token whoami` just work.
It is idempotent (a live token is kept and only the CLI is refreshed) and it
retires stale rows when an instance is recreated under the same name without the
old token file. The container is already booted when this runs, so a bootstrap
failure is not hidden and not turned into a phantom failed create: it is
recorded as `token.provision failed` in `operations`, returned as `agent.error`
and printed by the CLI as a warning.

**Which rights the automatic token gets**

| instance created by | Token |
| --- | --- |
| the operator (admin token) | `api.agent_actions` - by default `inspect, exec, start, stop, restart, logs`; no `create`, no volumes, no targets |
| another token (e.g. `mvm create agent-worker-1` from inside agent) | the *creating* token's rights, clamped exactly like an explicit delegation: same actions, same spawn profiles/GPU/volumes, `max_children` no higher, `ttl` no longer - and **no targets** (a child has no say over its neighbours) |

`api.child_inherit: false` switches that second row to strict least privilege: a
spawned instance gets `api.agent_actions` like an operator-created one, so nothing a
instance spawns can itself spawn, mint tokens or move volumes unless you grant it
with `mvm token issue` afterwards. Either way the child can never exceed the
token that created it, and `api_tokens.parent_token` records the issuer.

`create` itself is default-deny: a token only carries it when it was issued with
`create` / `--spawn-profile` / `*`. An automatic token never includes `create`
unless its creator had it.

### Keeping the in-guest CLI current

A instance runs its own copy of mvm, so a host upgrade would otherwise leave agents
with an old CLI (`mvm dns`, `mvm expose`, ... missing). The control plane keeps
it in step:

- `create` and `start` install the CLI and write `/usr/local/lib/mvm/VERSION`.
- `reconcile --fix` (manual) reads that marker in every running
  guest and reinstalls only where it differs.
- `./deploy.sh --restart` does the same at the end of an upgrade and prints
  which instances were refreshed (`guest CLI refreshed: dsh: 0.5.0 -> 0.7.0`).
- `mvm token install-cli instance` forces a refresh by hand.

The comparison is one `cat` per running guest, so the timer stays cheap.

### Delegation: a instance can issue the key its child needs

An agent token that carries the `tokens` action may mint and revoke tokens for
the instances it owns - itself, its `--target`s and the children it created.
The agent token has it through `*`, so a instance can bootstrap its own instances without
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
| `spawn_templates` | subset of the issuer's spawn templates (compared after resolving to a volume ID) |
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
    allowed_profiles: [lightweight, standard, gpu]  # `gpu` profile for GPU instances
    allow_gpu: true                                # config gate
    allowed_volumes: [models]                      # volume names a token may attach
    allowed_templates: [mvm-desktop-light.tar.zst] # template refs a token may pick
    max_memory_mb: 24576                           # gpu profile default memory
```

Templates are doubly gated in the same way: a token issued with
`--spawn-template REF` may only choose a template that
`api.spawn.allowed_templates` also lists; both sides are resolved with
`template_volid()` first, so a bare filename and a full volume ID match.
If either list is empty, an agent passing `--template` still gets the old
`403 a spawn token cannot choose a template`. Set the service-side list and
reissue (or update) the token to let an agent pick a DESKTOP/BROWSER image.

### Example: an operator-grade agent sandbox

When one sandbox (here `agent`) is trusted like an operator, its token can carry
`actions=*`, `targets=*`, every profile, chosen volumes, `--spawn-gpu`, and
unlimited children:

```bash
mvm token issue agent --actions '*' --target '*' \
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

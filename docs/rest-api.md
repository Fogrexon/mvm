# REST API

English | [日本語](ja/rest-api.md) | [简体中文](zh-CN/rest-api.md)

`mvm-api.service` runs `mvm api serve` as root on `127.0.0.1:8787` and on the
operator socket `/run/mvm/mvm.sock`. Over TCP every endpoint requires
`Authorization: Bearer <token>`; over the socket the caller's uid is the
credential (see [Access model](access.md)).
Responses are JSON; errors use a non-200 status and `{"error": "..."}`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/health` | service, nodes, PVE reachability, DB counts |
| GET | `/v1/nodes` | per-node capacity, guests, GPUs, storages (with `aliases` for the same Proxmox storage), placement flag |
| GET | `/v1/gpus` | GPU inventory (per node) + leases, VRAM capacity / reservations / live use (`?usage=0` skips the probe) |
| GET | `/v1/profiles` | resource profiles |
| POST | `/v1/exec` | exec in any guest (`{"guest":"301","command":["hostname"]}`) |
| POST | `/v1/logs` | guest journal (`{"guest":"301","lines":200}`) |
| POST | `/v1/console` | interactive console - **unix socket only** (terminal fds via `SCM_RIGHTS`) |
| POST | `/v1/instances/{name}/agent` | (re)install the in-guest CLI |
| POST | `/v1/instances/{name}/gpu-mode` | switch the GPU lease mode (`{"mode":"shared"}`) |
| POST | `/v1/instances/{name}/gpu-mem` | set the VRAM reservation (`{"mem":"6G"}`, `0` drops it) |
| POST | `/v1/instances/{name}/gpu` | attach a GPU to a stopped instance (`{"gpu":"nvidia-gpu0","mode":"shared","mem":"6G"}`, all optional) |
| DELETE | `/v1/instances/{name}/gpu` | detach the GPU from a stopped instance |
| POST | `/v1/tokens` | issue a token (`"install": true` writes it into the running guest) |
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
| GET | `/v1/templates` | built templates in the cache (name/path/size_bytes) |
| POST | `/v1/templates/build` | bake a builtin (`{"name":...,"source":{"kind":"builtin","template":"desktop-light"}}`; operator or `templates` action) |
| GET | `/v1/names` | instance name -> address (the `/etc/hosts` block) |
| POST | `/v1/names/sync` | rewrite the block (`{"name": "..."}` for one guest) |
| GET | `/v1/exposures` | published ports |
| POST | `/v1/exposures` | publish (`{"name","instance","guest_port","bind","listen_port"?}`; operator only) |
| DELETE | `/v1/exposures/{name}` | stop publishing |
| POST | `/v1/reconcile` | drift report (`{"fix": true}` for fixes); the response adds `ok` and `errors` when a follow-up action fails |
| GET | `/v1/operations?limit=N` | operations log |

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

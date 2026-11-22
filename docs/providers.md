# Providers: managing several mvm instances from one CLI

`mvm` normally manages the Proxmox node it runs on. **Providers** add a
federated view: other mvm control planes (a VPS, another homelab node) can be
registered and their instances ("pods") listed and driven from the same CLI and
API.

A provider is either

| kind     | meaning                                                       | transport                     |
|----------|---------------------------------------------------------------|-------------------------------|
| `local`  | this mvm installation (implicit, always present)              | direct / local REST API       |
| `remote` | another mvm control plane elsewhere                           | its REST API over HTTP(S)     |

The local provider is never reached over HTTP by the CLI, so the local path
(`ApiBackend` with its direct-mode fallback, including `pct`/`pvesm`) is exactly
as it was before federation existed.

---

## Configuration

Federation is configured in `/etc/mvm/config.yaml` (or `$MVM_CONFIG`) and is
completely optional: a config without a `providers:` block behaves like before.

```yaml
providers:
  - name: local            # implicit; may be omitted entirely
  - name: vps1
    url: https://vps1.example.ts.net:8787
    token_file: /etc/mvm/providers/vps1.token   # 0600, one token per remote
    verify_tls: true       # false for a self-signed certificate
    timeout: 10
  - name: homelab
    url: http://10.0.0.12:8787
    token_file: /etc/mvm/providers/homelab.token
```

### Fields

| field        | required | default                              | notes |
|--------------|----------|--------------------------------------|-------|
| `name`       | yes      | –                                    | lowercase letters, digits, `-`, `_`; max 32 chars. `local` is reserved for this host. |
| `url`        | remote   | –                                    | `http://` or `https://`; must include `host[:port]`. The local provider may not set one. |
| `token_file` | no       | `/etc/mvm/providers/<name>.token`    | must be mode `0600`; contents are never printed. |
| `verify_tls` | no       | `true`                               | set `false` only for a self-signed certificate you control. |
| `timeout`    | no       | `10`                                 | seconds, 1–120. Upper bound for each HTTP call made to that provider. |

Rules enforced at startup / on first use:

* provider names are unique and case-sensitive;
* a remote provider needs a `url`; the local provider may not have one;
* an unknown `--provider` name is an **error** – there is no fallback to the
  local node;
* an invalid block (bad URL, duplicate name, timeout out of range) is a config
  error (`mvm` exits non-zero, the API returns HTTP 400).

`config.example.yaml` in the repo is intentionally unchanged by this feature
(federation is additive); copy the block above into `/etc/mvm/config.yaml` when
you need it.

---

## Security model

1. **One token per provider.** A remote mvm has its own bearer token. Never
   copy `/etc/mvm/token` to another host, and never reuse the local token for a
   remote: `token_file` must point at a dedicated file, one per provider.
2. **Tokens are 0600.** A token file with *any* group/other permission bit is
   refused with a message naming the file and the required mode
   (`chmod 600 FILE`). The token value never appears in an error, in the
   operations log, in `--output json` or in any API response (the client
   redacts it defensively).
3. **Strict name resolution.** `--provider NAME` must match a configured
   provider exactly. An unknown name fails; it never means "local". A remote
   provider therefore cannot make the local Proxmox node act.
4. **A remote can never make the local node act.** `GET /v1/instances`
   accepts `?provider=`, but this API refuses any mutation that names another
   provider (`provider=` on a `POST`/`DELETE` is HTTP 400). Mutations on a
   remote are sent to *that* provider's API with *its* token - by the CLI
   directly when it can read the token file (root), otherwise relayed by the
   local `mvm-api` through `POST /v1/providers/NAME/forward`. The relay is
   operator-only (root / `mvm` group on the socket, or the admin token); agent
   tokens cannot reach it.
5. **TLS verification is on by default.** `verify_tls: false` disables
   certificate *and* hostname verification for that one provider – use it only
   for a self-signed certificate on a network you trust (a VPN or an SSH
   tunnel).
6. **Bounded reachability.** Every probe is bounded by the provider's `timeout`
   (plus a small grace period); an unreachable provider is reported as
   `reachable: false` with a short error. It never hangs the CLI or the API, and
   probes run in parallel so one dead host does not delay the others.
7. **Reconcile is local by default.** Remote providers are only contacted with
   `--include-remote` (API: `"include_remote": true`), so the normal reconcile
   output stays exactly as before.

Token files stay readable only by root. Operators (members of the `mvm` group)
do not read them: their CLI talks to the local `mvm-api` over the operator
socket, and the daemon - which can read the provider tokens - relays the call.
So `mvm list --all` and `mvm exec --provider NAME ...` work without sudo.

---

## CLI

```bash
mvm providers                 # configured providers (name, kind, url)
mvm providers --probe         # + reachable, version, guests (live, bounded)
mvm providers --probe -o json # machine-readable / scriptable

mvm list                      # unchanged: local instances only, no PROVIDER column
mvm list --all                # every provider, PROVIDER column, one warning per
                              # unreachable provider (stderr)
mvm pods --all                # alias of `mvm list --all`
mvm list --provider vps1      # one provider only

mvm create dev1 --profile standard --provider vps1
mvm start dev1 --provider vps1     # also stop / restart
mvm destroy dev1 --provider vps1          # add --force to purge
mvm inspect dev1 --provider vps1
mvm exec dev1 --provider vps1 -- hostname
mvm exec dev1 --provider vps1 --timeout 300 -- apt-get update

mvm reconcile                 # local only (default)
mvm reconcile --include-remote            # + read-only report per remote
mvm reconcile --include-remote --fix      # explicit: remote fix is forwarded
```

Notes:

* `--all` and `--provider` are mutually exclusive.
* Aggregated writes do not exist on purpose: `mvm create --all` is not a thing,
  and `destroy --provider all` fails because `all` is not a provider name.
* `mvm list --all -o json` emits instance rows that each carry a `provider`
  field. Unreachable providers are reported on stderr and simply contribute no
  rows; the command still exits 0.
* `mvm exec --provider NAME` proxies the command through the remote API
  (`POST /v1/exec`), so output, exit code and stderr come back unchanged.

### Remote `enter` is not supported

`mvm enter` / `mvm shell` need a TTY (`pct enter`) on the host that owns the
container. Over HTTP there is nothing to hand over, so `enter --provider vps1`
fails with a pointer to `mvm exec --provider vps1 <inst> -- <command>`. To get a
real console on the remote host, run `pct enter <vmid>` there (or SSH to it).

---

## API

### `GET /v1/providers`

Returns a JSON **array**; remote entries also carry `url`:

```json
[
  {"name": "local", "kind": "local", "reachable": true, "version": "0.3.0",
   "nodes": 1, "guests": 5, "error": null},
  {"name": "vps1", "kind": "remote", "url": "https://vps1.example.ts.net:8787",
   "reachable": true, "version": "0.3.0", "nodes": 2, "guests": 7, "error": null},
  {"name": "offline", "kind": "remote", "url": "http://10.0.0.9:8787",
   "reachable": false, "version": null, "nodes": null, "guests": null,
   "error": "provider 'offline' at http://10.0.0.9:8787: timed out after 3s"}
]
```

* `nodes` = Proxmox nodes known to that provider, `guests` = mvm instances it
  manages (for the local provider: its SQLite instance count).
* The call never raises for a provider problem; per-provider errors land in
  `error` and the array is always returned (HTTP 200).

### `GET /v1/instances?provider=<name>`

* no parameter – unchanged local-only payload `{"instances": [...]}`;
* `?provider=local` / any configured name – that provider's instances, each row
  additionally tagged with `"provider"`;
* `?provider=all` – every provider, plus
  `"errors": [{"provider": "...", "error": "..."}]` for the ones that failed.

### `POST /v1/reconcile`

Adds an opt-in `include_remote` boolean to the existing body:

```json
{"fix": false, "include_remote": true}
```

The response gains `"remote": {"vps1": {...report...}, "offline": {"error": "..."}}`.
Without the flag the payload is exactly the local report as before.

---

## Setting up a second provider (remote host)

On the machine you want to manage remotely:

1. Install mvm there (same repo; `sudo ./deploy.sh --restart`). It needs its own
   `/etc/mvm/config.yaml`, database and token – a normal single-node install.
2. Make its API reachable from the host you run the CLI on. The default bind is
   `127.0.0.1:8787`, which is deliberate; expose it through a private network
   (WireGuard, a private VLAN, an SSH tunnel) rather than the public internet:
   * a reverse proxy with TLS in front of `http://127.0.0.1:8787`, or an
     `http://<private-ip>:8787` listener plus a firewall rule;
   * SSH tunnel: `ssh -L 8787:127.0.0.1:8787 user@remote-host`, then use
     `url: http://127.0.0.1:8787` as a provider.
   Set `api.host`/`api.port` in its config if you really need a wider bind, and
   firewall it.
3. Copy that host's token to the machine you administer **with mode 0600**:

   ```bash
   sudo install -d -m 0755 /etc/mvm/providers
   sudo install -m 0600 /dev/stdin /etc/mvm/providers/vps1.token <<< "$REMOTE_TOKEN"
   ```

   (On the remote: `sudo cat /etc/mvm/token`.)
4. Add the provider block to `/etc/mvm/config.yaml` and restart the API so the
   web panel and `mvm providers` see it:

   ```bash
   sudo systemctl restart mvm-api
   mvm providers --probe
   ```

5. Smoke test reads before writes:

   ```bash
   mvm list --provider vps1
   mvm exec <inst> --provider vps1 -- hostname
   ```

### Testing federation without a second host

The local API can be registered as a provider pointing at itself. This is a
convenient end-to-end test of the HTTP path:

```yaml
providers:
  - name: self                      # example only, not needed in production
    url: http://127.0.0.1:8787
    token_file: /etc/mvm/providers/self.token   # a copy of /etc/mvm/token, 0600
    timeout: 5
```

```bash
sudo install -m 0600 /etc/mvm/token /etc/mvm/providers/self.token
mvm providers --probe
mvm list --all
mvm exec --provider self <inst> -- hostname
```

Remove the block (or comment it out) when finished; it adds a duplicate view of
the same instances under a second provider name.

---

## Limitations

* **Interactive `enter`** – no remote TTY (see above). `mvm logs` is also
  local-only.
* **Volumes, Cua Spaces and GPU leases are not federated.** They are global
  local concepts; there are no `--provider` flags for `mvm volume`,
  `mvm space`, `mvm gpu` or `mvm profile`, and the API rejects `provider=` on
  those routes (mutations) / does not implement it (reads).
* **No cross-provider placement.** `mvm create` places on the provider you name
  (or locally); there is no scheduler that picks the least-loaded host across
  providers.
* **No aggregate mutations.** Nothing fans out silently. `reconcile
  --include-remote` is the only federated write path, and it requires the flag;
  with `--fix` the remote fix is forwarded explicitly.
* **Version skew is not negotiated.** A remote is assumed to speak the same
  `/v1` API (same mvm major version). A newer/older remote may reject unknown
  fields; errors are surfaced verbatim (minus the token).
* **Probes are read-only and cheap** (one `/v1/health` per remote). A remote
  that is down makes `mvm providers --probe` and `mvm list --all` wait up to its
  `timeout` per provider, in parallel.
* **No token rotation UI.** Rotate a remote token by writing the new value on
  both sides and restarting the remote API (the token file is re-read per
  request, so the local side needs no restart).
* **The local provider is not authenticated against itself** – it uses the
  existing direct/local-API path, unchanged.

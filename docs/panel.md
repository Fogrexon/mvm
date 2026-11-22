# mvm panel

A single-page, dark "mission control" web UI for `mvm`, served by a tiny
stdlib-only Python process that also proxies the REST API **and injects the
bearer token server-side**. The browser never receives the token.

```
browser ──HTTP──▶ mvm/panel.py (127.0.0.1:8790, root)
                     ├── static  → web/   (index.html, css/, js/, favicon.svg)
                     ├── /healthz → "ok"
                     └── /api/*  → http://127.0.0.1:8787/v1/*  + Authorization: Bearer ***
```

## Files

| Path | Purpose |
| --- | --- |
| `mvm/panel.py` | static file server + token-injecting API proxy (stdlib only) |
| `web/index.html` | SPA shell, nav, inline icon sprite |
| `web/css/base.css` | tokens, background layers, topbar, footer, layout |
| `web/css/components.css` | glass panels, buttons, chips, rings, toasts, modals, fields |
| `web/css/views.css` | overview / instances / volumes / create / spaces layouts + breakpoints |
| `web/js/app.js` | hash router, poll loop, chrome (status, providers, sync) |
| `web/js/api.js` | same-origin fetch client (`<base>/api/...`) |
| `web/js/store.js` | shared state + refresh hook |
| `web/js/ui.js` | DOM helpers, toasts, modals, focus trap, clipboard |
| `web/js/format.js` | byte/percent/time formatting, ring + number tweens |
| `web/js/bg.js` | canvas starfield (pauses when hidden / reduced motion) |
| `web/js/views/*.js` | overview, instances, volumes, create |
| `packaging/mvm-panel.service` | systemd unit (root, loopback, hardened) |
| `tests/panel_smoke.sh` | end-to-end smoke test against a running panel |

No build step, no npm, no CDN, no web fonts. Everything the browser loads comes
from `web/`.

## Security model

The API token lives at `/etc/mvm/token` (mode `0600`, root). `mvm-api.service`
requires it on every request; the panel runs as root so it can read the file and
attaches it to each proxied call:

* **Never sent to the browser.** No route, header, error message or log line
  contains the token. `/api/*` responses are the API's own JSON, unchanged.
* **Read per request, cached by stat signature.** Rotating `/etc/mvm/token`
  (the API re-reads it per request too) is picked up on the next proxied call
  without restarting the panel.
* **Same-origin only.** `/api/*` requests carrying an `Origin` header whose host
  does not match the request `Host` are refused with `403`. This blocks a random
  website from driving the panel with a "simple" cross-origin POST.
* **Writes must be JSON.** `POST`/`PUT`/`PATCH` to `/api/*` require
  `Content-Type: application/json` (`415` otherwise). That forces a CORS
  preflight for cross-origin writes, which the panel never answers.
* **Loopback by default.** Binds `127.0.0.1:8790`; systemd unit additionally uses
  `ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`.
* **Token never logged.** Startup logs the path only; request logs contain
  method, path, status and duration.

What this does **not** give you: the panel has no user accounts or sessions.
Anything that can open a TCP connection to the listen address can drive mvm.
Keep it on loopback and front it with an authenticated reverse proxy (e.g. the
tailnet proxy) if remote access is needed — the UI is prefix-friendly (see
below), and put the proxy's own auth in front of it.

Path traversal is blocked by resolving each request under `web/` and rejecting
anything outside it; directory listings are disabled; a missing asset returns a
JSON 404.

## HTTP surface

| Route | Behaviour |
| --- | --- |
| `GET /` | `web/index.html` (`no-cache`, CSP, `nosniff`) |
| `GET /<asset>` | static file from `web/`, `ETag` + `Cache-Control: public, max-age=300` |
| `GET /healthz` | `ok` (plain text, `no-store`) — liveness probe |
| `* /api/<path>` | proxied to `<upstream>/v1/<path>` with the bearer token added; responses `no-store` |

Upstream status codes and JSON error bodies are passed through unchanged; an
unreachable API becomes `502 {"error": "mvm API is unreachable"}`. Request bodies
are capped at 1 MiB. `POST`/`DELETE` get a 300 s budget (container lifecycle),
reads 60 s.

### API endpoints the UI uses

`GET /v1/health`, `/v1/nodes`, `/v1/gpus`, `/v1/guests`, `/v1/instances`,
`/v1/volumes`, `/v1/volumes/{name}`, `/v1/operations?limit=N`, `/v1/profiles`,
`GET /v1/providers`; `POST /v1/instances` (with `dry_run`), `POST
/v1/instances/{name}/start|stop|restart`, `DELETE /v1/instances/{name}`,
`POST /v1/volumes`, `POST /v1/volumes/adopt`, `POST
/v1/volumes/{name}/attach|detach`.

`GET /v1/providers` is optional: if it 404s, errors, or returns nothing, the UI
silently falls back to one synthetic `local` provider chip. Both an array and
`{"providers": [...]}` are accepted.

## Running

### systemd (normal)

```sh
sudo install -m 0644 packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
sudo systemctl daemon-reload
sudo systemctl enable --now mvm-panel
systemctl status mvm-panel --no-pager
```

The unit expects the package at `/opt/mvm` and starts:

```
/usr/bin/python3 -u /opt/mvm/mvm/panel.py --host 127.0.0.1 --port 8790
```

### Manually

```sh
sudo python3 mvm/panel.py --port 8790
# or, from the deployed tree:
sudo python3 /opt/mvm/mvm/panel.py
```

### Configuration

| Flag | Env | Default |
| --- | --- | --- |
| `--host` | `MVM_PANEL_HOST` | `127.0.0.1` |
| `--port` | `MVM_PANEL_PORT` | `8790` |
| `--root` | `MVM_PANEL_ROOT` | `web/` next to the package |
| `--token-file` | `MVM_PANEL_TOKEN_FILE` | `/etc/mvm/token` |
| `--upstream` | `MVM_API_URL` | `http://127.0.0.1:8787` |
| `--prefix` | `MVM_PANEL_PREFIX` | none |
| `--no-access-log` | — | access log on |

`--prefix /panel` makes the server strip `/panel` before routing (and redirect
`/panel` → `/panel/`), so the whole UI can live under a path prefix. The
frontend resolves assets relatively and derives its API root from
`document.baseURI`, so no rebuild is needed. `/healthz` stays at the root
regardless of prefix.

## UI

* **Overview** — fleet metrics (instances running/total, cluster guests, GPU
  leases, volume attachments), one card per node with animated CPU / RAM / rootfs
  rings and storage bars, a GPU fabric list (free vs leased + mode), and a live
  operations feed.
* **Instances** — one card per mvm-owned container: state pill with a live pulse,
  profile, node/vmid, cores/memory/disk, volume mounts, GPU; per-card start /
  stop / restart / destroy (destroy needs the name typed) and a "shell" action
  that reveals `mvm enter <name>` with a copy button. Filter by state and free
  text.
* **Volumes** — a rack view: each blade shows the host path, size hint, node,
  `shared` badge, and its attachments (possibly several) inline. Attach (instance
  + mount path, default `/workspace`, optional shared), detach, adopt an existing
  directory, create a volume, and expand a blade for lazily fetched disk usage /
  filesystem numbers.
* **Create** — profile picker with live resource preview, optional GPU lease,
  optional volume mounts with per-mount paths, advanced overrides (template,
  cores, memory, IP, tags, onboot), plus a **dry run** that shows the API's exact
  placement/vmid/`pct create` plan before anything is executed.

Polling: one interval per active view (~2.5 s). Endpoints declare an `every`
multiplier so Proxmox-backed calls (nodes, guests, gpus) run every 2–4 ticks.
Overlapping ticks are skipped, the interval stops while the tab is hidden, and
DOM is keyed-reconciled so focus/scroll/animations survive a refresh. Numbers and
rings tween; `prefers-reduced-motion` disables animation and the starfield.

Empty states exist for "no instances", "no volumes", "no GPUs"; failures raise a
non-blocking toast (throttled) and turn the header status chip to *degraded* /
*offline*. The page is responsive down to ~360 px, all icon-only controls have
`aria-label`s, dialogs trap focus and close on Escape, and there are no inline
event handlers anywhere.

## Deployment note (deploy.sh)

`deploy.sh` is the release script and currently installs `mvm/*.py`, the CLI and
`mvm-api.service`. For the panel to run from `/opt/mvm`, it also needs:

```sh
install -d -m 0755 /opt/mvm/web
cp -a "$HERE"/web/. /opt/mvm/web/
install -d -m 0755 /opt/mvm/docs
install -m 0644 "$HERE"/docs/panel.md /opt/mvm/docs/panel.md
install -m 0644 "$HERE"/packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service
# and, with --restart or a separate step:
systemctl daemon-reload && systemctl enable --now mvm-panel
```

`mvm/*.py` already covers `panel.py` via the existing glob.

## Limitations

* No authentication of its own (see above). Treat the port as root-equivalent.
* Not an agent for the API: it only forwards what the UI asks for. There is no
  SSE/streaming; updates are polled.
* Destroy uses `DELETE /v1/instances/{name}` without `?force`, so a container
  whose directory holds data may refuse to purge — that is deliberate.
* Volume attach/detach can restart containers (the API decides); the UI shows
  the API's error if a container is mid-operation.
* "Shared" volumes only work when the mvm config declares the volume backend as
  shared; otherwise the API refuses the second attachment and the UI surfaces
  that message.
* The create form's template/cores/memory fields are pass-through overrides; the
  profile is still required by the API.

## Troubleshooting

```sh
curl -s http://127.0.0.1:8790/healthz                  # ok
curl -s http://127.0.0.1:8790/api/health | head -c 200 # API health through the proxy
journalctl -u mvm-panel -n 50 --no-pager               # panel log (never contains the token)
systemctl status mvm-api mvm-panel --no-pager
```

* `503 API token is not available/readable` — the panel cannot read
  `/etc/mvm/token`; it must run as root (or with a readable token file via
  `--token-file`).
* `502 mvm API is unreachable` — check `mvm-api.service` and `--upstream`.
* Blank page with a 200 HTML response — check the browser console; assets are
  served from `/css` and `/js` next to `index.html`.

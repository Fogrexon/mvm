# desktop-light template

A Debian 13 LXC template for a small, disposable desktop: Xvfb + openbox,
x11vnc on localhost, noVNC with Bearer auth, and an authenticated control API
for screenshots, pointer/keyboard input and argv-only command execution.
Playwright is installed into `/opt/pw` but **browser binaries are not**: use
`executable_path="/usr/bin/chromium"`.

Files: `provision.sh` (run inside the container), `desktop-ctl.py` (installed to
`/usr/local/bin/desktop-ctl.py`), `cleanup.sh` (run immediately before export).
Nothing here needs or performs host root work; the operator runs the `pct`
commands below.

## 1. Bake the template (on the Proxmox host, as root)

Follow the same method as INSTALL.md §4: install and clean in a running
container, then export from a *clone* so the tarball carries container-view
UIDs (tarring a host bind mount would produce `uid+100000` files that `pct
create` refuses).

```bash
# Start from the same base image INSTALL.md uses (adjust vmid/storage to taste).
pct create 910 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst \
  --hostname desktop-bake --cores 2 --memory 2048 --swap 512 \
  --rootfs local-lvm:16 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --start 1

# Copy this directory into the container, then provision it.
pct push 910 ./templates/desktop-light /opt/desktop-light
pct exec 910 -- bash /opt/desktop-light/provision.sh

# Remove everything instance-specific.
pct exec 910 -- bash /opt/desktop-light/cleanup.sh
pct exec 910 -- rm -rf /opt/desktop-light

# Export from a throwaway clone, NOT from a host mount of the rootfs.
pct clone 910 911 --full 1 --hostname desktop-export
pct start 911 && sleep 5
pct exec 911 -- tar -C / --numeric-owner --acls --xattrs -cf - \
    --exclude=./proc --exclude=./sys --exclude=./dev \
    --exclude=./run  --exclude=./tmp --exclude=./var/log/journal . \
  | zstd -q -19 -o /var/lib/vz/template/cache/mvm-desktop-light.tar.zst
pct stop 911 && pct destroy 911
pct stop 910        # keep as a reference/rollback copy
```

Verify the archive like INSTALL.md §4 does: setuid bits and numeric owner IDs
must survive. `cleanup.sh` deletes `/etc/mvm-desktop/token`, so the first boot
of a real pod generates a fresh token through `provision.sh`-installed units
only if provisioning is re-run — see the next section for the intended flow.

## 2. Create a pod from the template

```bash
mvm create desk1 --profile lightweight --template \
  local:vztmpl/mvm-desktop-light.tar.zst
```

The operator must have granted this template on **both** rails:

```yaml
# /etc/mvm/config.yaml (host)
api:
  spawn:
    allowed_templates: [local:vztmpl/mvm-desktop-light.tar.zst]
```

```bash
# only when the pod is created by an agent token
mvm token issue <POD> --spawn-template local:vztmpl/mvm-desktop-light.tar.zst \
  --spawn-profile lightweight --max-children 2 ... --install
```

If a token was baked into the template it would be shared by every clone, so
`cleanup.sh` removes it. Generate a per-pod token after creation:

```bash
mvm exec desk1 -- sh -c \
  'mkdir -p /etc/mvm-desktop; openssl rand -hex 32 > /etc/mvm-desktop/token; \
   chmod 0700 /etc/mvm-desktop; chmod 0600 /etc/mvm-desktop/token; \
   systemctl restart mvm-desktop-ctl mvm-desktop-novnc'
TOKEN=$(mvm exec desk1 -- cat /etc/mvm-desktop/token)
```

## 3. Expose and use it

`mvm expose` has no authentication of its own, so the token above is the only
defence: keep both listeners behind it and never expose 5900 (x11vnc is bound
to localhost).

```bash
mvm expose add desk1 6080
mvm expose add desk1 6081
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:6081/health
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:6081/screenshot.png -o before.png
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"x":400,"y":300,"action":"click","button":1}' \
  http://127.0.0.1:6081/pointer
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"text":"hello"}' http://127.0.0.1:6081/type
```

noVNC on 6080 also requires `Authorization: Bearer <token>` on both the page
and the WebSocket upgrade. Browsers cannot set that header on a WebSocket by
themselves, so reach it through an authenticating reverse proxy (or a client
that can add the header); a plain `http://.../vnc.html?token=...` URL is
deliberately not accepted.

Endpoints of the controller (all except a failed auth need the Bearer header):

| Method | Path | Body / result |
| --- | --- | --- |
| GET | `/health` | `{"ok":true,"display":":1","size":[1280,800],"vnc":6080}` |
| GET | `/screenshot.png` | PNG bytes |
| GET | `/windows` | `{"windows":[...]}` |
| POST | `/pointer` | `{"x":..,"y":..,"action":"click\|double\|move\|down\|up","button":1}` |
| POST | `/type` | `{"text":"..."}` (`xdotool type --delay 12`) |
| POST | `/key` | `{"key":"Return"}` or `{"key":"ctrl+s"}` |
| POST | `/exec` | `{"command":["..."],"timeout":30}` → `returncode`, text and `*_b64` for stdout/stderr |

Commands are argv arrays, never shell strings. Every X action is serialized
under one lock, and each subprocess has a timeout.

## 4. What cleanup removes

`/etc/mvm/agent-token`, `/etc/mvm/agent.env`, `/etc/mvm/config.yaml`,
`/etc/mvm-desktop/token`, `/etc/machine-id`, `/etc/ssh/ssh_host_*`,
`/root/.bash_history`, apt cache and lists, `/var/lib/mvm`, `/tmp/*` and logs.
Re-run `provision.sh` only during baking; a created pod needs just the per-pod
token step above.

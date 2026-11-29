# browser template

A minimal Debian 13 template for **headless** browsing: Chromium plus
Playwright in `/opt/pw`, Japanese fonts, sshd and rsync. There is no X display,
no window manager, no VNC and no control API. **If you need to see a screen,
use `templates/desktop-light/` instead** — this template is for scripts only.

Files: `provision.sh` (inside the container), `cleanup.sh` (before export).
Neither runs `playwright install`; point Playwright at the distro browser with
`executable_path="/usr/bin/chromium"`.

## 1. Bake it (Proxmox host, root)

Use the same export method as INSTALL.md §4 and `templates/desktop-light/`:
install and clean in a running container, then export from a *throwaway clone*
so the tarball carries container-view UIDs (tarring a host bind mount would
produce `uid+100000` files that `pct create` refuses).

```bash
pct create 920 local:vztmpl/debian-13-standard_13.6-1_amd64.tar.zst \
  --hostname browser-bake --cores 2 --memory 2048 --swap 512 \
  --rootfs local-lvm:8 --unprivileged 1 --features nesting=1,keyctl=1 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --start 1

pct push 920 ./templates/browser /opt/browser
pct exec 920 -- bash /opt/browser/provision.sh
pct exec 920 -- bash /opt/browser/cleanup.sh
pct exec 920 -- rm -rf /opt/browser

pct clone 920 921 --full 1 --hostname browser-export
pct start 921 && sleep 5
pct exec 921 -- tar -C / --numeric-owner --acls --xattrs -cf - \
    --exclude=./proc --exclude=./sys --exclude=./dev \
    --exclude=./run  --exclude=./tmp --exclude=./var/log/journal . \
  | zstd -q -19 -o /var/lib/vz/template/cache/mvm-browser.tar.zst
pct stop 921 && pct destroy 921
pct stop 920
```

## 2. Create an instance

```bash
mvm create browser1 --profile lightweight --template \
  local:vztmpl/mvm-browser.tar.zst
```

The operator must allow the template on both rails (`api.spawn.allowed_templates`
in `/etc/mvm/config.yaml`, and `--spawn-template` on an agent token).

## 3. Use it

Inside the instance, `playwright` is already installed and Chromium is the
system binary:

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path="/usr/bin/chromium",
                                headless=True, args=["--no-sandbox"])
    page = browser.new_page()
    page.goto("data:text/html,<title>ok</title><h1>hello</h1>")
    assert page.title() == "ok"
    page.screenshot(path="/tmp/shot.png")
    browser.close()
```

No port needs exposing for headless work. To copy files in, use ssh + rsync
(`contrib/push2pod`); `cleanup.sh` removes host keys, so each instance gets its
own identity.

#!/bin/sh
# Deploy this working copy into the live locations on the Proxmox host.
#
#   ./deploy.sh            install code, units and web assets (no restart)
#   ./deploy.sh --restart  also (re)start mvm-api and mvm-panel
#
# Live layout:
#   /opt/mvm              Python package (PYTHONPATH root) + docs/ + web/
#   /usr/local/bin/mvm    CLI wrapper
#   /etc/mvm/             config.yaml + token (NOT touched here)
#   /etc/systemd/system/  mvm-api.service, mvm-panel.service
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RESTART=0
[ "${1:-}" = "--restart" ] && RESTART=1

[ "$(id -u)" -eq 0 ] || { echo "deploy.sh must run as root (sudo)" >&2; exit 1; }

# --- Python package -------------------------------------------------------
install -d -m 0755 /opt/mvm
rm -rf /opt/mvm/mvm
install -d -m 0755 /opt/mvm/mvm
install -m 0644 "$HERE"/mvm/*.py /opt/mvm/mvm/
install -m 0644 "$HERE"/README.md /opt/mvm/README.md
[ -f "$HERE/INSTALL.md" ] && install -m 0644 "$HERE/INSTALL.md" /opt/mvm/INSTALL.md
install -m 0644 "$HERE"/config.example.yaml /opt/mvm/config.yaml

# --- web panel assets -----------------------------------------------------
install -d -m 0755 /opt/mvm/docs
rm -rf /opt/mvm/web
install -d -m 0755 /opt/mvm/web
cp -a "$HERE"/web/. /opt/mvm/web/
[ -f "$HERE/docs/panel.md" ] && install -m 0644 "$HERE/docs/panel.md" /opt/mvm/docs/panel.md
[ -f "$HERE/docs/providers.md" ] && install -m 0644 "$HERE/docs/providers.md" /opt/mvm/docs/providers.md

# --- CLI + systemd units --------------------------------------------------
install -m 0755 "$HERE"/bin/mvm /usr/local/bin/mvm
install -m 0644 "$HERE"/packaging/mvm-api.service /etc/systemd/system/mvm-api.service
install -m 0644 "$HERE"/packaging/mvm-panel.service /etc/systemd/system/mvm-panel.service

python3 -m compileall -q /opt/mvm/mvm

if [ "$RESTART" -eq 1 ]; then
  systemctl daemon-reload
  systemctl enable mvm-api >/dev/null 2>&1 || true
  systemctl restart mvm-api
  systemctl enable mvm-panel >/dev/null 2>&1 || true
  systemctl restart mvm-panel
  sleep 1
  printf 'mvm-api: %s   mvm-panel: %s\n' \
    "$(systemctl is-active mvm-api)" "$(systemctl is-active mvm-panel)"
fi

echo "deployed $(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$HERE"/mvm/__init__.py) to /opt/mvm"

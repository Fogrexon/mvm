#!/usr/bin/env bash
# Provision a Debian 13 container as the desktop-light template.
# Safe to run more than once: packages, the token, the venv and the units are
# all installed/created only when missing; units are rewritten and restarted.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C

say() { printf 'desktop-light: %s\n' "$*" >&2; }
die() { printf 'desktop-light: ERROR: %s\n' "$*" >&2; exit 1; }

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
[ -f "$SCRIPT_DIR/desktop-ctl.py" ] || die "desktop-ctl.py not found next to provision.sh"

say "installing packages"
apt-get update -qq
apt-get install -y --no-install-recommends \
    xvfb openbox x11vnc novnc websockify xdotool x11-apps imagemagick \
    fonts-noto-cjk chromium python3 python3-venv python3-pip \
    openssh-server openssh-client rsync openssl curl ca-certificates \
    xclip

say "preparing /etc/mvm-desktop"
mkdir -p /etc/mvm-desktop
if [ ! -s /etc/mvm-desktop/token ]; then
    openssl rand -hex 32 > /etc/mvm-desktop/token
fi
chmod 0700 /etc/mvm-desktop
chmod 0600 /etc/mvm-desktop/token

# websockify has no Bearer auth plugin; this one checks the same token as the
# control API on both the HTTP web UI and the WebSocket upgrade.
cat > /etc/mvm-desktop/bearer_auth.py <<'PYEOF'
import hmac

from websockify.auth_plugins import AuthenticationError


class BearerAuth:
    def __init__(self, src=None):
        with open("/etc/mvm-desktop/token", "r", encoding="ascii") as handle:
            self.token = handle.read().strip()

    def authenticate(self, headers, target_host, target_port):
        value = headers.get("Authorization", "")
        prefix = "Bearer "
        if not value.startswith(prefix) or not hmac.compare_digest(
                value[len(prefix):].strip(), self.token):
            raise AuthenticationError(
                response_code=401,
                response_headers={"WWW-Authenticate": "Bearer"},
                response_msg="Unauthorized")
PYEOF
chmod 0644 /etc/mvm-desktop/bearer_auth.py

say "installing the controller"
install -m 0755 "$SCRIPT_DIR/desktop-ctl.py" /usr/local/bin/desktop-ctl.py

if [ ! -x /opt/pw/bin/python ]; then
    python3 -m venv /opt/pw
fi
/opt/pw/bin/pip install -q --disable-pip-version-check playwright

cat > /etc/systemd/system/mvm-desktop-xvfb.service <<'EOF'
[Unit]
Description=mvm desktop Xvfb (:1, 1280x800x24)
After=network.target

[Service]
Type=simple
ExecStartPre=-/bin/mkdir -p /tmp/.X11-unix
ExecStart=/usr/bin/Xvfb :1 -screen 0 1280x800x24 -ac +extension GLX +render -noreset
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/mvm-desktop-wm.service <<'EOF'
[Unit]
Description=mvm desktop window manager (openbox)
Requires=mvm-desktop-xvfb.service
After=mvm-desktop-xvfb.service

[Service]
Type=simple
Environment=DISPLAY=:1
ExecStart=/usr/bin/openbox
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/mvm-desktop-vnc.service <<'EOF'
[Unit]
Description=mvm desktop x11vnc (localhost 5900)
Requires=mvm-desktop-xvfb.service
After=mvm-desktop-xvfb.service

[Service]
Type=simple
ExecStart=/usr/bin/x11vnc -display :1 -forever -nopw -localhost -shared -rfbport 5900
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/mvm-desktop-novnc.service <<'EOF'
[Unit]
Description=mvm desktop noVNC (Bearer auth, 0.0.0.0:6080 -> 127.0.0.1:5900)
Requires=mvm-desktop-vnc.service
After=mvm-desktop-vnc.service

[Service]
Type=simple
Environment=PYTHONPATH=/etc/mvm-desktop
ExecStart=/usr/bin/websockify --web=/usr/share/novnc --web-auth \
  --auth-plugin=bearer_auth.BearerAuth 0.0.0.0:6080 127.0.0.1:5900
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/mvm-desktop-ctl.service <<'EOF'
[Unit]
Description=mvm desktop control API (Bearer auth, 0.0.0.0:6081)
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/desktop-ctl.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

say "starting units"
systemctl daemon-reload
for unit in mvm-desktop-xvfb mvm-desktop-wm mvm-desktop-vnc \
            mvm-desktop-novnc mvm-desktop-ctl; do
    systemctl enable "$unit" >/dev/null
    systemctl restart "$unit"
done
systemctl enable ssh >/dev/null 2>&1 || true
systemctl start ssh >/dev/null 2>&1 || true

say "ready: token at /etc/mvm-desktop/token (mode 0600)"

#!/usr/bin/env bash
# Provision a Debian 13 container as the browser-light template: headless
# Chromium + Playwright, no display and no control API.  Idempotent.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C

say() { printf 'browser: %s\n' "$*" >&2; }
die() { printf 'browser: ERROR: %s\n' "$*" >&2; exit 1; }

say "installing packages"
apt-get update -qq
apt-get install -y --no-install-recommends \
    chromium fonts-noto-cjk python3 python3-venv python3-pip \
    openssh-server openssh-client rsync curl ca-certificates

say "preparing /opt/pw"
if [ ! -x /opt/pw/bin/python ]; then
    python3 -m venv /opt/pw
fi
/opt/pw/bin/pip install -q --disable-pip-version-check playwright

say "starting sshd"
systemctl enable ssh >/dev/null 2>&1 || true
systemctl start ssh >/dev/null 2>&1 || true

say "ready: /opt/pw/bin/python with playwright; chromium at /usr/bin/chromium"

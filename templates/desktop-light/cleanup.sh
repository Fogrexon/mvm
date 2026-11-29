#!/usr/bin/env bash
# Remove per-instance identity, credentials and disposable state before the
# container is exported as the desktop-light template.  Idempotent.
set -euo pipefail

export LC_ALL=C
say() { printf 'desktop-light cleanup: %s\n' "$*" >&2; }

say "removing agent credentials and instance identity"
rm -f /etc/mvm/agent-token /etc/mvm/agent.env /etc/mvm/config.yaml
rm -f /etc/mvm-desktop/token
rm -f /etc/machine-id
rm -f /etc/ssh/ssh_host_*

say "removing shell history and local mvm state"
rm -f /root/.bash_history /root/.python_history
rm -rf /var/lib/mvm

say "clearing apt cache"
apt-get clean || true
rm -rf /var/lib/apt/lists/*

say "clearing temporary files and logs"
find /tmp -mindepth 1 -maxdepth 1 -exec rm -rf {} +
find /var/log -type f \( -name '*.log' -o -name '*.gz' -o -name '*.old' \) -delete
find /var/log -type f -exec truncate -s 0 {} + 2>/dev/null || true
rm -rf /var/log/journal/*

say "done"

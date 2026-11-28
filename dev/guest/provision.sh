#!/usr/bin/env bash
# Inside-the-container setup for the mvm development container.
#
# Called by dev/host/setup.sh through `mvm exec`; safe to re-run.  Installs the
# toolchain, the `/usr/local/bin` helpers and the GitHub credential, then
# leaves the checkout in /workspace/src ready to edit.
set -euo pipefail

DEVENV=/workspace/deploy
SRC=/workspace/src
export DEBIAN_FRONTEND=noninteractive

packages=(
    git
    python3
    python3-yaml
    python3-venv
    python3-pip
    rsync
    curl
    ca-certificates
    jq
    ripgrep
    less
    vim-tiny
    tmux
    gh
    shellcheck
    build-essential
    procps
    psmisc
    unzip
    zstd
)
# Optional: only used for the wheel-build gate from CI.
apt-cache show python3-build >/dev/null 2>&1 && packages+=(python3-build)
apt-cache show python3-pytest >/dev/null 2>&1 && packages+=(python3-pytest)

echo "==> packages"
apt-get update -qq
apt-get install -y -qq --no-install-recommends "${packages[@]}"

echo "==> container helpers"
for helper in mvm-dev mvm-dev-deploy mvm-dev-check; do
    install -m 0755 "$DEVENV/$helper" "/usr/local/bin/$helper"
    # `pct exec` runs with a minimal PATH that has /usr/bin but not /usr/local/bin.
    ln -sfn "/usr/local/bin/$helper" "/usr/bin/$helper"
done

echo "==> git identity"
if [ -f "$DEVENV/gitconfig" ]; then
    install -m 0644 "$DEVENV/gitconfig" /root/.gitconfig
fi
git config --global --add safe.directory "$SRC"
git config --global init.defaultBranch main
git config --global pull.rebase false

echo "==> GitHub credential"
if [ -s "$DEVENV/github.token" ]; then
    gh auth login --with-token <"$DEVENV/github.token" >/dev/null
    gh auth setup-git >/dev/null 2>&1 || true
    rm -f "$DEVENV/github.token"
fi

cat >/etc/motd <<'EOF'
 mvm development container
 ------------------------
   /workspace/src          the checkout (host: /mnt/volumes/mvm-dev/src)
   mvm-dev <args>          run that checkout as the CLI (host API, scoped token)
   mvm-dev-check           the CI gates that do not need Proxmox
   mvm-dev-deploy status   checkout vs installed version on the host
   mvm-dev-deploy          install the checkout on the host + restart services
   mvm enter mvm-dev       ... from the Proxmox host

 Editing is live on the host; only `mvm-dev-deploy` touches /opt/mvm.
EOF

if [ -f /root/.bashrc ] && ! grep -q 'mvm-development' /root/.bashrc; then
    cat >>/root/.bashrc <<'EOF'

# mvm-development
export PATH="/usr/local/bin:$PATH"
alias src='cd /workspace/src'
EOF
fi

echo "==> versions"
python3 -V
git --version
mvm-dev --version 2>/dev/null || mvm-dev --help >/dev/null
echo "container ready: $SRC"

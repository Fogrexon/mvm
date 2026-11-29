#!/usr/bin/env bash
#
# setup.sh - create (or repair) the mvm development container on this node.
#
#   sudo dev/host/setup.sh              # idempotent
#   sudo dev/host/setup.sh --reseed     # replace the checkout in the volume
#
# What it builds:
#
#   volume  mvm-dev        /mnt/volumes/mvm-dev -> /workspace in the guest
#   guest   mvm-dev        unprivileged LXC, onboot, static IP from the pool
#   host    mvm-dev-deployd  root-side agent behind `mvm-dev-deploy`
#
# The guest edits /workspace/src (the same files the host sees under
# /mnt/volumes/mvm-dev/src) and installs them with `mvm-dev-deploy`, which runs
# `deploy.sh --restart` as root on this node.  It never gets host root itself:
# see dev/README.md for the trade-off.
#
# Environment: MVM_DEV_NAME (mvm-dev), MVM_DEV_ROOT, MVM_DEV_PROFILE
# (standard), MVM_CONFIG (/etc/mvm/config.yaml).

set -euo pipefail

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO=$(CDPATH= cd -- "$HERE/../.." && pwd)
NAME=${MVM_DEV_NAME:-mvm-dev}
ROOT=${MVM_DEV_ROOT:-/mnt/volumes/$NAME}
PROFILE=${MVM_DEV_PROFILE:-standard}
CONFIG=${MVM_CONFIG:-/etc/mvm/config.yaml}
RESEED=0

step() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

for arg in "$@"; do
    case "$arg" in
        --reseed) RESEED=1 ;;
        -h|--help) sed -n '3,26p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $arg (try --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0"
MVM=$(command -v mvm) || die "mvm CLI not found (run deploy.sh first)"
[ -f "$CONFIG" ] || die "config not found: $CONFIG"
[ -f "$REPO/pyproject.toml" ] && [ -d "$REPO/mvm" ] \
    || die "$REPO is not an mvm checkout"

read -r VUID VGID < <(python3 - "$CONFIG" <<'PY'
import sys
import yaml

cfg = yaml.safe_load(open(sys.argv[1])) or {}
print(int(cfg.get("volume_uid") or 100000), int(cfg.get("volume_gid") or 100000))
PY
)

# ---------------------------------------------------------------- volume ----
step "Volume $NAME at $ROOT"
install -d -m 0755 -o "$VUID" -g "$VGID" "$ROOT" "$ROOT/src" "$ROOT/deploy"
if "$MVM" volume inspect "$NAME" >/dev/null 2>&1; then
    note "already registered"
else
    "$MVM" volume adopt "$ROOT" --name "$NAME"
fi

# ---------------------------------------------------------------- source ----
step "Source tree"
if [ -e "$ROOT/src/.git" ] && [ "$RESEED" -eq 0 ]; then
    note "checkout already present (use --reseed to replace it)"
else
    rsync -a --delete \
        --exclude=__pycache__ --exclude='*.pyc' --exclude='/.venv/' \
        --exclude=/build/ --exclude=/dist/ --exclude='*.egg-info/' \
        --exclude='*.bak-*' \
        "$REPO"/ "$ROOT/src"/
    chown -R "$VUID:$VGID" "$ROOT/src"
    note "seeded from $REPO"
fi

# --------------------------------------------------------- guest helpers ----
step "Guest helpers"
for helper in provision.sh mvm-dev mvm-dev-deploy mvm-dev-check; do
    install -m 0755 -o "$VUID" -g "$VGID" \
        "$HERE/../guest/$helper" "$ROOT/deploy/$helper"
done
HOST_USER=${SUDO_USER:-root}
HOST_HOME=$(getent passwd "$HOST_USER" | cut -d: -f6)
if [ -n "$HOST_HOME" ] && [ -f "$HOST_HOME/.gitconfig" ]; then
    install -m 0644 -o "$VUID" -g "$VGID" \
        "$HOST_HOME/.gitconfig" "$ROOT/deploy/gitconfig"
    note "git identity from $HOST_HOME/.gitconfig"
fi
# The repository is private: hand the release token to the guest once, where
# provision.sh runs `gh auth login` and deletes it.
if [ -s /etc/mvm/github.token ]; then
    install -m 0600 -o "$VUID" -g "$VGID" \
        /etc/mvm/github.token "$ROOT/deploy/github.token"
    note "GitHub token handed over (removed inside the guest after login)"
fi

# -------------------------------------------------------------- daemon ------
step "Deploy agent (host root side)"
install -d -m 0755 /opt/mvm-dev
install -m 0755 "$HERE/mvm-dev-deployd.py" /opt/mvm-dev/mvm-dev-deployd.py
install -m 0644 "$HERE/mvm-dev-deployd.service" \
    /etc/systemd/system/mvm-dev-deployd.service
systemctl daemon-reload
systemctl enable mvm-dev-deployd.service >/dev/null
systemctl restart mvm-dev-deployd.service
note "mvm-dev-deployd: $(systemctl is-active mvm-dev-deployd.service)"

# ------------------------------------------------------------ container -----
step "Container $NAME (profile $PROFILE)"
if "$MVM" inspect "$NAME" >/dev/null 2>&1; then
    note "already exists"
else
    "$MVM" create "$NAME" \
        --profile "$PROFILE" \
        --volume "$NAME:/workspace" \
        --onboot \
        --ip pool \
        --tags "mvm,dev"
fi

step "Waiting for the guest"
ready=0
for _ in $(seq 1 90); do
    if "$MVM" exec "$NAME" -- true >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
[ "$ready" -eq 1 ] || die "guest did not become reachable (mvm logs $NAME)"
note "reachable"

# ------------------------------------------------------------ provision -----
step "Provisioning the guest (packages, helpers, git)"
"$MVM" exec --timeout 1800 "$NAME" -- bash -lc \
    'bash /workspace/deploy/provision.sh'

# ---------------------------------------------------------------- token -----
step "Agent token"
if [ -e "$ROOT/deploy/.token-issued" ]; then
    note "already installed"
else
    # Self + the children this container creates; no targets '*' and no
    # volumes/spaces actions.  `templates` and `update` are the two root-side
    # grants this container needs (build an LXC template, install a release);
    # deploying its own checkout is granted separately by the daemon.
    if ! out=$("$MVM" token issue "$NAME" \
        --actions inspect,exec,start,stop,restart,logs,create,delete,tokens,templates,update \
        --spawn-profile lightweight \
        --spawn-profile standard \
        --max-children 4 \
        --note "mvm dev container" \
        --install 2>&1); then
        printf '%s\n' "$out" >&2
        die "token issue failed"
    fi
    # The token is installed in the guest; keep it out of the terminal and logs.
    printf '%s\n' "$out" | sed -E 's/mvm_[A-Za-z0-9_-]{16,}/mvm_<redacted>/g'
    : >"$ROOT/deploy/.token-issued"
    chown "$VUID:$VGID" "$ROOT/deploy/.token-issued"
fi

# --------------------------------------------------------------- verify -----
step "Verifying"
"$MVM" exec "$NAME" -- mvm-dev-deploy status
if "$MVM" exec "$NAME" -- mvm-dev ls >/dev/null 2>&1; then
    note "guest reaches the host API with its scoped token"
else
    note "warning: the guest could not list instances (mvm exec $NAME -- mvm-dev ls)"
fi

cat <<EOF

==> done
    shell    sudo mvm enter $NAME
    source   /workspace/src        (host: $ROOT/src)
    deploy   mvm-dev-deploy [--dry-run]
    check    mvm-dev-check
    token    /etc/mvm/agent-token  (self + spawned children, templates, update)
EOF

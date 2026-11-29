#!/usr/bin/env bash
#
# deploy.sh — install or upgrade mvm on a Proxmox VE node.
#
#   sudo ./deploy.sh                 install / upgrade, leave services running
#   sudo ./deploy.sh --restart       ... and restart API, panel and timers
#   sudo ./deploy.sh --grant alice   also make alice an mvm operator (repeatable)
#   sudo ./deploy.sh --no-grant      do not add the sudo-invoking user
#   sudo ./deploy.sh --dry-run       show what would change, change nothing
#   sudo ./deploy.sh --uninstall     remove code, CLI and units (keeps data)
#
# Operators use the CLI without sudo: mvm-api listens on /run/mvm/mvm.sock and
# authenticates them by uid (SO_PEERCRED) - no token, no group, no re-login.
# The list lives in /etc/mvm/operators (one line per user, edit it with
# `mvm operator ls|add|rm`).  The user who runs this script through sudo is
# recorded automatically; --grant USER adds more.  Being listed is equivalent
# to holding the admin token, so only add people you would give root on a
# container to.
#
# Live layout:
#   /opt/mvm              Python package (PYTHONPATH root) + docs/ + web/
#   /usr/local/bin/mvm    CLI wrapper
#   /usr/local/bin/mvm-panel  panel launcher
#   /etc/mvm/             config.yaml (0644: no secrets) + token (root 0600)
#                         + operators (who may use the socket), never overwritten
#   /run/mvm/mvm.sock     operator socket (made by mvm-api; uid auth)
#   /etc/systemd/system/  mvm-*.service, mvm-*.timer
#   /var/lib/mvm/         database + volumes    (never overwritten)
#
# An upgrade therefore never destroys configuration or state.

set -euo pipefail

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
MVM_HOME=/opt/mvm
BIN_DIR=/usr/local/bin
MVM_ETC=/etc/mvm
MVM_STATE=/var/lib/mvm

RESTART=0
DO_UNITS=1
DO_TIMERS=1
DRY_RUN=0
UNINSTALL=0
GRANT_INVOKER=1
GRANTS=()

UNITS=(mvm-api.service mvm-panel.service)
ONESHOTS=()
TIMERS=()

if [ -t 1 ]; then
    OK=$'\033[32m'; WARN=$'\033[33m'; ERR=$'\033[31m'; DIM=$'\033[2m'; OFF=$'\033[0m'
else
    OK=; WARN=; ERR=; DIM=; OFF=
fi

step() { printf '\n%s==>%s %s\n' "$OK" "$OFF" "$*"; }
info() { printf '    %s\n' "$*"; }
dim()  { printf '    %s%s%s\n' "$DIM" "$*" "$OFF"; }
warn() { printf '%s  !%s %s\n' "$WARN" "$OFF" "$*" >&2; }
die()  { printf '%s error:%s %s\n' "$ERR" "$OFF" "$*" >&2; exit 1; }

run() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '    %s+ %s%s\n' "$DIM" "$*" "$OFF"
    else
        "$@"
    fi
}

usage() { sed -n '3,20p' "$HERE/deploy.sh" | sed 's/^# \{0,1\}//'; }

# --------------------------------------------------------------------- args --
while [ $# -gt 0 ]; do
    case "$1" in
        --restart)    RESTART=1 ;;
        --no-units)   DO_UNITS=0 ;;
        --no-timers)  DO_TIMERS=0 ;;
        --dry-run|-n) DRY_RUN=1 ;;
        --uninstall)  UNINSTALL=1 ;;
        --grant)      [ $# -ge 2 ] || die "--grant needs a user name"
                      GRANTS+=("$2"); shift ;;
        --grant=*)    GRANTS+=("${1#--grant=}") ;;
        --no-grant)   GRANT_INVOKER=0 ;;
        -h|--help)    usage; exit 0 ;;
        *)            if [ "$1" = "--restart=true" ]; then RESTART=1
                      else die "unknown option: $1 (try --help)"; fi ;;
    esac
    shift
done

# ---------------------------------------------------------------- preflight --
step "Preflight"

[ "$(id -u)" -eq 0 ] || die "must run as root (sudo ./deploy.sh)"
info "root: ok"

command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "python3 >= 3.11 required, found $(python3 -V 2>&1)"
info "python3: $(python3 -V 2>&1 | awk '{print $2}')"

if ! python3 -c 'import yaml' 2>/dev/null; then
    warn "PyYAML is not importable; installing python3-yaml"
    command -v apt-get >/dev/null || die "PyYAML missing and apt-get unavailable"
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y python3-yaml
    [ "$DRY_RUN" = 1 ] || python3 -c 'import yaml' 2>/dev/null \
        || die "PyYAML still missing: apt install python3-yaml"
fi
info "PyYAML: ok"

[ -f "$HERE/pyproject.toml" ] && [ -d "$HERE/mvm" ] \
    || die "$HERE is not an mvm checkout (run deploy.sh from the repo root)"
info "source: $HERE ($(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$HERE/mvm/__init__.py"))"

RSYNC=0
command -v rsync >/dev/null && RSYNC=1
[ "$RSYNC" = 1 ] || warn "rsync not found; using tar (no pruning of stale files)"

# ---------------------------------------------------------------- uninstall --
if [ "$UNINSTALL" = 1 ]; then
    step "Uninstalling"
    for unit in "${UNITS[@]}" "${TIMERS[@]}"; do
        systemctl disable --now "$unit" >/dev/null 2>&1 || true
    done
    systemctl daemon-reload || true
    for unit in "${UNITS[@]}" "${ONESHOTS[@]}" "${TIMERS[@]}"; do
        run rm -f "/etc/systemd/system/$unit"
    done
    run systemctl daemon-reload || true
    run rm -f "$BIN_DIR/mvm" "$BIN_DIR/mvm-panel"
    run rm -rf "$MVM_HOME"
    printf '\n'
    info "removed code, CLI and systemd units."
    warn "kept on purpose — delete by hand if you really want to:"
    info "  $MVM_ETC/    config + API token"
    info "  $MVM_ETC/operators   who may run mvm without root"
    info "  $MVM_STATE/  database + volumes (your data)"
    warn "destroy mvm containers (mvm list, mvm destroy) before deleting the database"
    exit 0
fi

# -------------------------------------------------------------------- code --
# ------------------------------------------------------------------ backup --
# One-shot safety copy before the code tree and the database are touched.
step "Backing up the current install"
OLD_VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$MVM_HOME/mvm/__init__.py" 2>/dev/null || true)
if [ -f "$MVM_STATE/mvm.db" ] && [ ! -f "$MVM_STATE/mvm.db.pre-0.9.0" ]; then
    if command -v sqlite3 >/dev/null 2>&1; then
        run sqlite3 "$MVM_STATE/mvm.db" ".backup $MVM_STATE/mvm.db.pre-0.9.0"
    else
        run python3 -c "import sqlite3; s=sqlite3.connect('$MVM_STATE/mvm.db'); d=sqlite3.connect('$MVM_STATE/mvm.db.pre-0.9.0'); s.backup(d); d.close()"
    fi
    info "db:   $MVM_STATE/mvm.db.pre-0.9.0"
else
    info "db:   kept (already backed up, or nothing to back up)"
fi
if [ -d "$MVM_HOME/mvm" ] && [ ! -d "$MVM_HOME.pre-0.9.0" ]; then
    run cp -a "$MVM_HOME" "$MVM_HOME.pre-0.9.0"
    info "code: $MVM_HOME.pre-0.9.0 (${OLD_VERSION:-unknown})"
else
    info "code: kept (already backed up, or nothing to back up)"
fi

step "Installing code to $MVM_HOME"
run install -d -m 0755 "$MVM_HOME"

# config.yaml/token/db under MVM_HOME are host state from older layouts.
PROTECT=(--exclude=/config.yaml --exclude=/token --exclude='/*.token'
         --exclude='/*.db' --exclude='/*.db-*')
if [ "$RSYNC" = 1 ]; then
    run rsync -a --delete "${PROTECT[@]}" \
        --exclude=/.git/ --exclude=/__pycache__/ --exclude='*.pyc' \
        --exclude=/build/ --exclude=/dist/ --exclude='*.egg-info/' \
        --exclude='*.bak-*' --exclude=/tests/ --exclude=/.github/ \
        --exclude=/dev/ \
        "$HERE"/ "$MVM_HOME"/
else
    run_sh_copy() {
        if [ "$DRY_RUN" = 1 ]; then
            printf '    %s+ tar copy %s -> %s%s\n' "$DIM" "$HERE" "$MVM_HOME" "$OFF"
        else
            ( cd "$HERE" && tar -cf - \
                --exclude=.git --exclude=__pycache__ --exclude=build \
                --exclude=dist --exclude='*.egg-info' --exclude='*.bak-*' \
                --exclude=config.yaml --exclude=tests --exclude=.github \
                --exclude=dev . ) \
                | tar -xf - -C "$MVM_HOME"
        fi
    }
    run_sh_copy
fi
# Never keep the checkout's ownership: the source can live on a volume (the
# dev container's /workspace is owned by that container's root, i.e. a mapped
# uid on this host), and a non-root-owned /opt/mvm is writable by an
# unprivileged guest - which would let any pod rewrite the control plane.
run chown -R 0:0 "$MVM_HOME"
run chmod -R go-w "$MVM_HOME"
# Compatibility path for the panel: /opt/mvm/web.
[ -e "$MVM_HOME/web" ] || run ln -sfn mvm/web "$MVM_HOME/web"

# ----------------------------------------------------------------- wrapper --
step "Installing CLI to $BIN_DIR"
run install -m 0755 "$HERE/bin/mvm" "$BIN_DIR/mvm"

TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
cat >"$TMP" <<'EOF'
#!/bin/sh
# Launcher for the mvm web panel (installed by deploy.sh).
PYTHONPATH="/opt/mvm${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH
MVM_CONFIG="${MVM_CONFIG:-/etc/mvm/config.yaml}"
export MVM_CONFIG
exec python3 -m mvm.panel "$@"
EOF
if [ "$DRY_RUN" = 1 ]; then
    printf '    %s+ install -m 0755 <generated> %s/mvm-panel%s\n' "$DIM" "$BIN_DIR" "$OFF"
else
    install -m 0755 "$TMP" "$BIN_DIR/mvm-panel"
fi
info "$BIN_DIR/mvm, $BIN_DIR/mvm-panel"

# ------------------------------------------------------------------- state --
step "Preparing $MVM_ETC and $MVM_STATE"
if [ "$DRY_RUN" = 1 ]; then
    printf '    %s+ install -d -m 0755 %s %s/providers %s/providers 0700%s\n' \
        "$DIM" "$MVM_ETC" "$MVM_ETC" "$MVM_STATE" "$OFF"
    printf '    %s+ install -d -m 0700 %s%s\n' "$DIM" "$MVM_STATE" "$OFF"
else
    install -d -m 0755 "$MVM_ETC"
    install -d -m 0750 "$MVM_ETC/providers"
    install -d -m 0700 "$MVM_STATE"
fi

# config.yaml carries no secrets (tokens are separate 0600 files), and any
# local user may need to read it to find the API: keep it world-readable.
if [ -e "$MVM_ETC/config.yaml" ]; then
    run chmod 0644 "$MVM_ETC/config.yaml"
    info "$MVM_ETC/config.yaml exists — left untouched (mode 0644)"
else
    run install -m 0644 "$HERE/config.example.yaml" "$MVM_ETC/config.yaml"
    warn "$MVM_ETC/config.yaml created from the example — EDIT IT"
    dim "  at minimum: network (bridge, ip_pool), storage.*, volumes_root"
fi
# Older installs read the config from /opt/mvm/config.yaml; keep a copy there.
run install -m 0644 "$HERE/config.example.yaml" "$MVM_HOME/config.yaml"

# ---------------------------------------------------------------- operators --
# Who may use the operator socket.  No group is needed: the daemon authorises
# each request by uid against this file, so changes apply at once.
MVM_OPERATORS=$(PYTHONPATH="$HERE" MVM_CONFIG="$MVM_ETC/config.yaml" python3 -c '
import mvm.config as c
print(c.socket_settings(c.load_config())["operators"])' 2>/dev/null) || \
    MVM_OPERATORS=$MVM_ETC/operators
step "Operators (${MVM_OPERATORS:-<none>})"
if [ -z "$MVM_OPERATORS" ]; then
    warn "api.socket_operators_file is empty: only root can use the operator socket"
else
    run install -d -m 0755 "$MVM_ETC"
    if [ ! -e "$MVM_OPERATORS" ]; then
        if [ "$DRY_RUN" = 1 ]; then
            printf '    %s+ create %s%s\n' "$DIM" "$MVM_OPERATORS" "$OFF"
        else
            printf '# Users who may run mvm without sudo (one name or uid per line).\n# They are operators, i.e. equivalent to the admin token.\n# Manage with: mvm operator ls | add USER | rm USER\n' \
                > "$MVM_OPERATORS"
            chmod 0644 "$MVM_OPERATORS"
        fi
    fi
    if [ "$GRANT_INVOKER" = 1 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
        GRANTS+=("$SUDO_USER")
    fi
    for user in "${GRANTS[@]}"; do
        id "$user" >/dev/null 2>&1 || die "--grant: no such user: $user"
        if grep -qx "$user" "$MVM_OPERATORS" 2>/dev/null; then
            info "$user: already an operator"
        elif [ "$DRY_RUN" = 1 ]; then
            printf '    %s+ echo %s >> %s%s\n' "$DIM" "$user" "$MVM_OPERATORS" "$OFF"
        else
            printf '%s\n' "$user" >> "$MVM_OPERATORS"
            info "$user: is now an operator (effective immediately)"
        fi
    done
    if [ "$DRY_RUN" = 0 ]; then
        info "operators: $(grep -v '^#' "$MVM_OPERATORS" | grep -v '^$' | tr '\n' ' ' || true)"
    fi
fi
# Secrets are never group- or world-readable, whatever an older install left.
for secret in "$MVM_ETC/token" "$MVM_ETC"/providers/*.token; do
    [ -e "$secret" ] || continue
    run chown root:root "$secret"
    run chmod 0600 "$secret"
done
if [ -d "$MVM_ETC/providers" ]; then
    run chown root:root "$MVM_ETC/providers"
    run chmod 0750 "$MVM_ETC/providers"
fi

# ------------------------------------------------------------------- units --
if [ "$DO_UNITS" = 1 ]; then
    step "Installing systemd units"
    for unit in "${UNITS[@]}" "${ONESHOTS[@]}"; do
        run install -m 0644 "$HERE/packaging/$unit" "/etc/systemd/system/$unit"
        info "$unit"
    done
    if [ "$DO_TIMERS" = 1 ]; then
        for unit in "${TIMERS[@]}"; do
            run install -m 0644 "$HERE/packaging/$unit" "/etc/systemd/system/$unit"
            info "$unit"
        done
    fi
    run systemctl daemon-reload
    # A unit with a bad setting loads as "bad-setting" instead of failing the
    # install, and the failure only shows up later (e.g. a timer refusing to
    # start).  Check the load state now, while we can still say what broke.
    if [ "$DRY_RUN" = 0 ]; then
        bad=0
        for unit in "${UNITS[@]}" "${ONESHOTS[@]}" "${TIMERS[@]}"; do
            state=$(systemctl show -p LoadState --value "$unit" 2>/dev/null || echo unknown)
            case "$state" in
                loaded) : ;;
                *) warn "$unit: LoadState=$state"; bad=1 ;;
            esac
        done
        [ "$bad" = 0 ] || die "systemd rejected a unit file (see above)"
        info "units load cleanly"
    fi
    run systemctl enable "${UNITS[@]}"
    # The timer list is empty once every timer is gone; `systemctl enable` with
    # no arguments fails, so only call it when there is something to enable.
    if [ "$DO_TIMERS" = 1 ] && [ "${#TIMERS[@]}" -gt 0 ]; then
        run systemctl enable "${TIMERS[@]}"
    fi
else
    step "systemd units: skipped (--no-units)"
fi

# ----------------------------------------------------------------- restart --
if [ "$RESTART" = 1 ]; then
    step "Restarting services"
    for unit in "${UNITS[@]}"; do
        run systemctl restart "$unit"
        info "$unit restarted"
    done
    if [ "$DO_UNITS" = 1 ] && [ "$DO_TIMERS" = 1 ]; then
        for unit in "${TIMERS[@]}"; do
            if run systemctl restart "$unit"; then
                if [ "$DRY_RUN" = 0 ] && ! systemctl is-active --quiet "$unit"; then
                    warn "$unit failed to start (journalctl -u $unit)"
                else
                    info "$unit restarted"
                fi
            else
                warn "$unit restart failed (journalctl -u $unit)"
            fi
        done
    fi
else
    dim "services not restarted (pass --restart to apply now)"
fi

# --------------------------------------------------------------- verifying --
step "Verifying"
if [ "$DRY_RUN" = 1 ]; then
    dim "skipped under --dry-run"
else
    if out=$("$BIN_DIR/mvm" --version 2>&1); then
        info "CLI: $out"
    else
        die "CLI does not run: $out"
    fi
    if [ "$RESTART" = 1 ]; then
        # Give the API a moment: restarting and probing in the same breath races.
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            systemctl is-active --quiet mvm-api.service || { sleep 1; continue; }
            code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 \
                   http://127.0.0.1:8787/v1/instances 2>/dev/null) || code=000
            [ "$code" = 401 ] || [ "$code" = 200 ] && break
            sleep 1
        done
    fi
    if systemctl is-active --quiet mvm-api.service 2>/dev/null; then
        sock=/run/mvm/mvm.sock
        if [ -S "$sock" ]; then
            info "socket: $(stat -c '%n %U:%G %a' "$sock") (uid-authenticated)"
            for user in "${GRANTS[@]}"; do
                if out=$(runuser -u "$user" -- "$BIN_DIR/mvm" token whoami 2>&1); then
                    info "$user: CLI works without root ($(printf '%s' "$out" | tr -s ' \n' ' ' | cut -c1-70))"
                else
                    warn "$user: CLI check failed: $out"
                fi
            done
        else
            warn "operator socket $sock missing (restart mvm-api: --restart)"
        fi
        # 401 is healthy: the API is up and rejecting an unauthenticated probe.
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 \
               http://127.0.0.1:8787/v1/instances 2>/dev/null) || code=000
        case "$code" in
            200|401) info "API: responsive (HTTP $code)" ;;
            000)     warn "API: no response — journalctl -u mvm-api" ;;
            *)       warn "API: HTTP $code — journalctl -u mvm-api" ;;
        esac
    else
        dim "API not running yet (starts on --restart or at boot)"
    fi

    # Pods carry their own copy of the CLI (agents run `mvm` inside them).
    # Refresh the ones that lag behind this version, so an upgrade reaches the
    # guests without anyone entering them.
    if [ "$RESTART" = 1 ]; then
        if out=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 \
                 --unix-socket /run/mvm/mvm.sock http://mvm/v1/health 2>/dev/null); then
            if [ "$out" = "200" ]; then
                if refreshed=$(curl -sS --max-time 300 --unix-socket /run/mvm/mvm.sock \
                        -X POST -H 'Content-Type: application/json' -d '{"fix":true}' \
                        http://mvm/v1/reconcile 2>/dev/null); then
                    summary=$(printf '%s' "$refreshed" | python3 -c '
import json
import sys

data = json.load(sys.stdin)
cli = data.get("guest_cli") or {}
rows = cli.get("updated") or []
print(", ".join(
    "{0}: {1} -> {2}".format(r.get("name"), r.get("was"), r.get("now"))
    for r in rows
))
' 2>/dev/null) || summary=""
                    if [ -n "$summary" ]; then
                        info "guest CLI refreshed: $summary"
                    else
                        info "guest CLI: every running pod already has $(mvm --version | awk '{print $2}')"
                    fi
                else
                    warn "could not refresh the in-guest CLI (mvm reconcile --fix)"
                fi
            fi
        fi
    fi
fi

cat <<EOF

${OK}deployed to $MVM_HOME${OFF}

  next, on a fresh install:
    1. edit $MVM_ETC/config.yaml
    2. build a base template       (INSTALL.md §4)
    3. mvm create demo --profile lightweight    (as root or an operator: mvm operator ls)
EOF

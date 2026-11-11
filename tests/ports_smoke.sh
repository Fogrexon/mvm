#!/bin/bash
# Smoke test for `mvm port` (port publishing to the tailnet).
#
# Read-only by design: it never creates tailscale serve entries or containers.
# It exercises argument handling, the config block, the tailscale adapter's
# parsing, and the CLI/API surface. Run as root (the DB and token are 0600).
set -uo pipefail

PASS=0; FAIL=0; SKIP=0
ok()   { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s\n' "$1"; }
skip() { SKIP=$((SKIP+1)); printf '  skip %s\n' "$1"; }
# expect_ok <desc> <cmd...>
expect_ok() {
  local desc=$1; shift
  if "$@" >/dev/null 2>&1; then ok "$desc"; else bad "$desc"; fi
}
expect_fail() {
  local desc=$1; shift
  if "$@" >/dev/null 2>&1; then bad "$desc (expected failure)"; else ok "$desc"; fi
}

HERE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$HERE" || exit 1

echo "mvm port smoke test"

# -- module-level ---------------------------------------------------------
if python3 -c "
import sys; sys.path.insert(0, '.')
from mvm.ports import validate_port, validate_mode, validate_path
assert validate_port(8080) == 8080
for bad_port in (0, 65536, 'x', None):
    try:
        validate_port(bad_port)
    except Exception:
        pass
    else:
        raise SystemExit(f'validate_port accepted {bad_port!r}')
assert validate_mode('tcp') == 'tcp'
try:
    validate_mode('nope')
except Exception:
    pass
else:
    raise SystemExit('validate_mode accepted an unknown mode')
assert validate_path('api') == '/api'
print('ok')
" >/dev/null 2>&1; then ok "port validators accept/reject correctly"; else bad "port validators"; fi

# -- config ---------------------------------------------------------------
if python3 -c "
import sys; sys.path.insert(0, '.')
from mvm.config import load_config, ports_settings
cfg = ports_settings(load_config('config.example.yaml'))
assert cfg['enabled'] is True
assert cfg['mode'] == 'https'
assert cfg['range'] == [10000, 10999]
print('ok')
" >/dev/null 2>&1; then ok "ports config block parses"; else bad "ports config block"; fi

# -- tailscale adapter parsing (no mutation) ------------------------------
if command -v tailscale >/dev/null 2>&1; then
  if python3 -c "
import sys; sys.path.insert(0, '.')
from mvm.ports import Tailscale
ts = Tailscale('tailscale')
st = ts.status()
assert isinstance(st, dict)
name = ts.dns_name()
assert name and ' ' not in name
print('ok')
" >/dev/null 2>&1; then ok "tailscale adapter reads status and DNS name"; else bad "tailscale adapter"; fi
else
  skip "tailscale not installed"
fi

# -- CLI surface ----------------------------------------------------------
expect_ok "mvm port --help"            python3 -m mvm port --help
expect_ok "mvm port map --help"        python3 -m mvm port map --help
expect_ok "transport flag is exposed"  bash -c "python3 -m mvm port map --help | grep -q -- '--transport'"

if id -u | grep -qx 0; then
  expect_ok   "mvm port ls runs"            python3 -m mvm port ls
  expect_ok   "mvm port sync runs"          python3 -m mvm port sync
  if python3 -m mvm port ls 2>/dev/null | grep -qi "unknown\|error"; then
    bad "mvm port ls reports an error"
  else
    ok "mvm port ls has no error output"
  fi
  # A mapping for an unknown instance must be refused.
  expect_fail "unknown instance is refused" python3 -m mvm port map definitely-not-an-instance 8080
  # A bad guest port must be refused before any tailscale call.
  expect_fail "invalid guest port is refused" python3 -m mvm port map anything 70000
else
  skip "not root: live CLI checks"
fi

# -- API surface ----------------------------------------------------------
TOKEN_FILE=/etc/mvm/token
if [ -r "$TOKEN_FILE" ] && curl -s -o /dev/null --max-time 5 http://127.0.0.1:8787/v1/health; then
  TOKEN=$(cat "$TOKEN_FILE")
  code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
         --max-time 10 http://127.0.0.1:8787/v1/ports)
  [ "$code" = "200" ] && ok "GET /v1/ports returns 200" || bad "GET /v1/ports returned $code"
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8787/v1/ports)
  [ "$code" = "401" ] && ok "GET /v1/ports needs a token" || bad "unauthenticated /v1/ports returned $code"
else
  skip "mvm-api not reachable"
fi

printf '\npassed %d, failed %d, skipped %d\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ]

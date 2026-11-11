#!/bin/bash
# Smoke test for address allocation (DHCP vs. the static IP pool).
#
# Pure unit-level checks against a throwaway database: it never creates
# containers and never touches the live mvm state. Run as root.
set -uo pipefail

PASS=0; FAIL=0; SKIP=0
ok()   { PASS=$((PASS+1)); printf '  ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL %s\n' "$1"; }
skip() { SKIP=$((SKIP+1)); printf '  skip %s\n' "$1"; }

HERE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$HERE" || exit 1

echo "mvm address-allocation smoke test"

# -- ip_pool_settings -----------------------------------------------------
if python3 -c "
import sys; sys.path.insert(0, '.')
from mvm.config import load_config, ip_pool_settings, ConfigError

cfg = load_config('/nonexistent.yaml')
assert ip_pool_settings(cfg) is None, 'no pool block should return None'

cfg['network']['ip_pool'] = {'start': '10.0.0.10', 'end': '10.0.0.20'}
pool = ip_pool_settings(cfg)
assert pool['start'] == '10.0.0.10' and pool['end'] == '10.0.0.20'
assert pool['cidr'] == 24

# end before start is rejected
cfg['network']['ip_pool'] = {'start': '10.0.0.20', 'end': '10.0.0.10'}
try:
    ip_pool_settings(cfg)
except ConfigError:
    pass
else:
    raise SystemExit('reversed pool range was accepted')

# half a range is rejected
cfg['network']['ip_pool'] = {'start': '10.0.0.10', 'end': ''}
try:
    ip_pool_settings(cfg)
except ConfigError:
    pass
else:
    raise SystemExit('half-configured pool was accepted')
print('ok')
" >/dev/null 2>&1; then ok "ip_pool_settings validates ranges"; else bad "ip_pool_settings"; fi

# -- allocator ------------------------------------------------------------
if python3 -c "
import os, sys, tempfile
sys.path.insert(0, '.')
from mvm.config import load_config
from mvm.db import Database
from mvm.provision import Provisioner

db = Database(os.path.join(tempfile.mkdtemp(), 't.db'))

# Empty pool: first allocation is the first address, as CIDR.
cfg = load_config('/nonexistent.yaml')
cfg['network']['ip_pool'] = {'start': '192.0.2.10', 'end': '192.0.2.12'}
p = Provisioner(cfg, db)
assert p.allocate_ip() == '192.0.2.10/24', p.allocate_ip()

report = p.ip_pool_report()
assert report['configured'] and report['total'] == 3 and report['free'] == 3

# A recorded address is skipped.
db.insert_instance(name='a', vmid=900, profile='p', template='t', gpu_id=None,
                   gpu_mode=None, state='running', node='n', ip='192.0.2.10')
assert p.allocate_ip() == '192.0.2.11/24'

# Exclusions are honoured.
cfg['network']['ip_pool'] = {'start': '192.0.2.10', 'end': '192.0.2.12',
                             'exclude': ['192.0.2.11']}
p2 = Provisioner(cfg, db)
assert p2.allocate_ip() == '192.0.2.12/24'

# An exhausted pool fails loudly instead of handing out a duplicate.
cfg['network']['ip_pool'] = {'start': '192.0.2.10', 'end': '192.0.2.10'}
p3 = Provisioner(cfg, db)
try:
    p3.allocate_ip()
except Exception:
    pass
else:
    raise SystemExit('exhausted pool did not raise')
print('ok')
" >/dev/null 2>&1; then ok "allocator skips used/excluded addresses and refuses exhaustion"; else bad "allocator"; fi

# -- _bare_ip -------------------------------------------------------------
if python3 -c "
import sys; sys.path.insert(0, '.')
from mvm.provision import _bare_ip
assert _bare_ip('192.0.2.5/24') == '192.0.2.5'
assert _bare_ip('dhcp') == ''
assert _bare_ip('manual') == ''
assert _bare_ip('') == ''
print('ok')
" >/dev/null 2>&1; then ok "_bare_ip normalises CIDR/dhcp/manual"; else bad "_bare_ip"; fi

# -- CLI surface ----------------------------------------------------------
python3 -m mvm ip pool --help >/dev/null 2>&1 \
  && ok "mvm ip pool --help" || bad "mvm ip pool --help"

if id -u | grep -qx 0; then
  python3 -m mvm ip pool >/dev/null 2>&1 \
    && ok "mvm ip pool runs" || bad "mvm ip pool runs"
else
  skip "not root: live CLI checks"
fi

# -- API ------------------------------------------------------------------
TOKEN_FILE=/etc/mvm/token
if [ -r "$TOKEN_FILE" ] && curl -s -o /dev/null --max-time 5 http://127.0.0.1:8787/v1/health; then
  TOKEN=$(cat "$TOKEN_FILE")
  code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
         --max-time 10 http://127.0.0.1:8787/v1/ip-pool)
  [ "$code" = "200" ] && ok "GET /v1/ip-pool returns 200" || bad "GET /v1/ip-pool returned $code"
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8787/v1/ip-pool)
  [ "$code" = "401" ] && ok "GET /v1/ip-pool needs a token" || bad "unauthenticated /v1/ip-pool returned $code"
else
  skip "mvm-api not reachable"
fi

printf '\npassed %d, failed %d, skipped %d\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ]

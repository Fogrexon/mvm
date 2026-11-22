#!/usr/bin/env bash
# Smoke test for the mvm panel (static UI + token-injecting API proxy).
#
#   tests/panel_smoke.sh                       # tests http://127.0.0.1:8790
#   MVM_PANEL_URL=http://127.0.0.1:8790 tests/panel_smoke.sh
#
# Requires: bash, curl, python3. Run as a user that can read the API token file
# (or with sudo) so the "token does not leak" check can run; otherwise that check
# is skipped. Exits non-zero if any check fails.
set -uo pipefail

BASE="${MVM_PANEL_URL:-http://127.0.0.1:8790}"
TOKEN_FILE="${MVM_PANEL_TOKEN_FILE:-/etc/mvm/token}"
PASS=0
FAIL=0
SKIP=0

pass() { PASS=$((PASS + 1)); printf '  ok   %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '       %s\n' "$2"; }
skip() { SKIP=$((SKIP + 1)); printf '  skip %s\n' "$1"; }

status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
content_type_of() { curl -s -o /dev/null -w '%{content_type}' "$@"; }

echo "mvm panel smoke test — ${BASE}"

echo
echo "[1] liveness"
body="$(curl -sS -m 5 "${BASE}/healthz" || true)"
if [ "$body" = "ok" ]; then
  pass "/healthz returns ok"
else
  fail "/healthz returns ok" "got: ${body:-<empty>}"
fi

echo
echo "[2] static shell"
code="$(status_of "${BASE}/")"
ctype="$(content_type_of "${BASE}/")"
html="$(curl -sS -m 10 "${BASE}/" || true)"
[ "$code" = "200" ] && pass "/ -> 200" || fail "/ -> 200" "got ${code}"
case "$ctype" in
  text/html*) pass "/ content-type is text/html" ;;
  *) fail "/ content-type is text/html" "got ${ctype}" ;;
esac
case "$html" in
  *"<title>mvm"*"js/app.js"*) pass "index.html references the local module bundle" ;;
  *) fail "index.html references the local module bundle" ;;
esac
case "$html" in
  *http://*|*https://*) fail "index.html has no external URLs" ;;
  *) pass "index.html has no external URLs" ;;
esac

echo
echo "[3] assets and content types"
for asset in css/base.css css/components.css css/views.css js/app.js js/api.js js/ui.js \
             js/views/overview.js js/views/instances.js js/views/volumes.js \
             js/views/create.js js/views/guests.js favicon.svg; do
  code="$(status_of "${BASE}/${asset}")"
  ctype="$(content_type_of "${BASE}/${asset}")"
  if [ "$code" != "200" ]; then
    fail "${asset} -> 200" "got ${code}"
    continue
  fi
  case "$asset" in
    *.css) case "$ctype" in text/css*) pass "${asset} served as text/css" ;; *) fail "${asset} served as text/css" "got ${ctype}" ;; esac ;;
    *.js) case "$ctype" in application/javascript*|text/javascript*) pass "${asset} served as javascript" ;; *) fail "${asset} served as javascript" "got ${ctype}" ;; esac ;;
    *.svg) case "$ctype" in image/svg+xml*) pass "${asset} served as image/svg+xml" ;; *) fail "${asset} served as image/svg+xml" "got ${ctype}" ;; esac ;;
  esac
done

echo
echo "[4] API proxy"
health="$(curl -sS -m 60 "${BASE}/api/health" || true)"
instances="$(curl -sS -m 60 "${BASE}/api/instances" || true)"
python3 - "$health" <<'PY' && pass "/api/health is JSON with a status field" || fail "/api/health is JSON with a status field"
import json, sys
data = json.loads(sys.argv[1])
assert isinstance(data, dict), type(data)
assert "status" in data, data
PY
python3 - "$instances" <<'PY' && pass "/api/instances is JSON with an instances array" || fail "/api/instances is JSON with an instances array"
import json, sys
data = json.loads(sys.argv[1])
assert isinstance(data.get("instances"), list), data
PY

echo
echo "[5] error handling"
code="$(status_of "${BASE}/api/does-not-exist")"
[ "$code" = "404" ] && pass "unknown API route -> 404" || fail "unknown API route -> 404" "got ${code}"
code="$(status_of "${BASE}/assets/nope.js")"
[ "$code" = "404" ] && pass "missing asset -> 404" || fail "missing asset -> 404" "got ${code}"
code="$(status_of --path-as-is "${BASE}/../mvm/api.py")"
[ "$code" = "404" ] && pass "path traversal -> 404" || fail "path traversal -> 404" "got ${code}"
code="$(status_of -X POST -d '{}' "${BASE}/api/instances")"
[ "$code" = "415" ] && pass "non-JSON write -> 415" || fail "non-JSON write -> 415" "got ${code}"
code="$(status_of -X POST -H 'Origin: https://evil.example' -H 'Content-Type: application/json' \
          -d '{"name":"x","profile":"standard","dry_run":true}' "${BASE}/api/instances")"
[ "$code" = "403" ] && pass "cross-origin write -> 403" || fail "cross-origin write -> 403" "got ${code}"

echo
echo "[6] headers"
headers="$(curl -sS -D - -o /dev/null -m 10 "${BASE}/" || true)"
case "$headers" in
  *"Content-Security-Policy:"*) pass "index.html sends a CSP" ;;
  *) fail "index.html sends a CSP" ;;
esac
api_headers="$(curl -sS -D - -o /dev/null -m 60 "${BASE}/api/health" || true)"
case "$api_headers" in
  *"Cache-Control: no-store"*) pass "/api responses are no-store" ;;
  *) fail "/api responses are no-store" ;;
esac

echo
echo "[7] token never leaves the server"
token=""
if [ -r "$TOKEN_FILE" ]; then
  token="$(tr -d '\r\n' < "$TOKEN_FILE")"
elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  token="$(sudo -n cat "$TOKEN_FILE" 2>/dev/null | tr -d '\r\n')"
fi
if [ -z "$token" ]; then
  skip "token leak check (token file not readable)"
else
  leaked=0
  for path in / /js/app.js /js/api.js /api/health /api/instances /healthz; do
    if curl -sS -m 60 "${BASE}${path}" | grep -qF "$token"; then
      leaked=1
      fail "token not present in ${path}" "THE BEARER TOKEN LEAKED"
    fi
  done
  [ "$leaked" -eq 0 ] && pass "token absent from HTML, JS and API responses"
fi

echo
echo "[8] optional endpoints"
code="$(status_of "${BASE}/api/providers")"
if [ "$code" = "200" ]; then
  pass "/api/providers is available (multi-provider UI)"
elif [ "$code" = "404" ]; then
  skip "/api/providers not deployed yet (UI falls back to one local chip)"
else
  fail "/api/providers -> 200 or 404" "got ${code}"
fi

echo
printf 'passed %d, failed %d, skipped %d\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ] || exit 1

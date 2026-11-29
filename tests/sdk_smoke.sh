#!/bin/sh
# SDK smoke: contract freshness + both SDKs against the real in-process API.
#
# mvm-dev-check already globs tests/*_smoke.sh, so adding this file is enough
# to hook it into the gate.  Node is optional: when it is missing (or older
# than 20), the Node half is skipped with an explicit message.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO/sdk/python/src:$REPO${PYTHONPATH:+:$PYTHONPATH}"

echo "==> contract"
python3 "$REPO/scripts/gen-contract.py" --check

echo "==> Python SDK conformance"
python3 "$REPO/sdk/python/tests/conformance.py" "$REPO"

if command -v node >/dev/null 2>&1; then
    major=$(node -v | sed 's/^v//; s/\..*//')
    if [ "$major" -ge 20 ] 2>/dev/null; then
        echo "==> Node SDK conformance"
        node "$REPO/sdk/node/test/conformance.mjs" "$REPO"
    else
        echo "==> Node SDK conformance skipped (Node $(node -v) < 20)"
    fi
else
    echo "==> Node SDK conformance skipped (node not installed)"
fi

#!/bin/sh
# SDK smoke: contract freshness + both SDKs against the real in-process API.
#
# The repository gate globs tests/*_smoke.sh, so adding this file is enough to
# hook it in.  Node is optional: when it is missing (or older than 20), the Node
# half is skipped with an explicit message.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO/sdk/python/src:$REPO${PYTHONPATH:+:$PYTHONPATH}"

echo "==> contract"
python3 "$REPO/scripts/gen-contract.py" --check

echo "==> Python SDK conformance"
python3 "$REPO/sdk/python/tests/conformance.py" "$REPO"

echo "==> Python SDK unit tests"
python3 -m unittest "$REPO/sdk/python/tests/test_resources.py"

if command -v node >/dev/null 2>&1; then
    major=$(node -v | sed 's/^v//; s/\..*//')
    if [ "$major" -ge 20 ] 2>/dev/null; then
        echo "==> Node SDK conformance"
        node "$REPO/sdk/node/test/conformance.mjs" "$REPO"
        echo "==> Node SDK unit tests"
        node "$REPO/sdk/node/test/unit.mjs"
    else
        echo "==> Node SDK conformance skipped (Node $(node -v) < 20)"
    fi
else
    echo "==> Node SDK conformance skipped (node not installed)"
fi

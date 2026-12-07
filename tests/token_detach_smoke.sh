#!/bin/sh
# Smoke test: when mvm re-mints a pod's token (recreated guest, or a fresh
# token after the old ones were revoked), the new token must not stay admin
# of the children the old token spawned.  An operator rotation (issue a new
# token while the old row stays in the family) still keeps ownership.
#
#   ./tests/token_detach_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sys
import tempfile

sys.path.insert(0, sys.argv[1])

from mvm import tokens  # noqa: E402
from mvm.db import Database  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok   {what}")


def add(db, name, vmid, creator=0):
    db.insert_instance(name=name, vmid=vmid, profile="small", template="t",
                       gpu_id=None, gpu_mode=None, state="running", node="n",
                       created_by_token=creator)


CFG = {}
ADMIN = "admin-secret"

with tempfile.TemporaryDirectory() as tmp:
    db = Database(os.path.join(tmp, "mvm.db"))
    add(db, "pod", 100)
    first, first_plain = tokens.issue(db, instance="pod", actions="inspect")
    add(db, "child", 101, creator=int(first["id"]))
    child = db.get_instance("child")

    p = tokens.resolve(db, CFG, first_plain, ADMIN)
    check(p is not None and p.owns(child), "the pod owns the child it spawned")

    # Operator rotation: old token revoked, new one issued, no detach.
    db.revoke_token(int(first["id"]))
    second, second_plain = tokens.issue(db, instance="pod", actions="inspect")
    p = tokens.resolve(db, CFG, second_plain, ADMIN)
    check(p.owns(child), "an operator-rotated token keeps the pod's children")

    # mvm re-mints the pod's token (what agent.provision() does).
    detached = db.detach_tokens("pod")
    check(set(detached) == {int(first["id"]), int(second["id"])},
          "every earlier token of the pod is detached")
    check(tokens.resolve(db, CFG, second_plain, ADMIN) is None,
          "a detached token no longer authenticates")
    third, third_plain = tokens.issue(db, instance="pod", actions="inspect")
    p = tokens.resolve(db, CFG, third_plain, ADMIN)
    check(p is not None and p.owns(db.get_instance("pod")),
          "the re-minted token still owns its own pod")
    check(not p.owns(child), "the re-minted token is not admin of old children")
    check(int(first["id"]) not in p.family and int(second["id"]) not in p.family,
          "detached tokens are left out of the family")
    check(int(db.get_instance("child")["created_by_token"]) == int(first["id"]),
          "the child keeps created_by_token for audit")
    check(db.detach_tokens("pod") == [int(third["id"])],
          "detaching again only touches tokens not yet detached")

    # Reopening applies the migration idempotently.
    Database(os.path.join(tmp, "mvm.db"))
    check(True, "the detached column migrates idempotently")

print(f"\n{CHECKS} checks passed")
PY

#!/bin/sh
# Smoke test for the internal prune used by `mvm reconcile --prune`:
# mvm-named guests that have no database row.
#
# Runs as a normal user with a throwaway database and a stubbed PVE layer.
#
#   ./tests/prune_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sys
import tempfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import provision as provision_mod  # noqa: E402
from mvm.config import load_config  # noqa: E402
from mvm.db import Database  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


tmp = tempfile.mkdtemp(prefix="mvm-prune-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["nodes"] = ["test-node"]
cfg["vmid_pool"] = {"start": 350, "end": 399}
cfg["instance_prefix"] = "mvm-"

db = Database.open(cfg["db_path"])
db.insert_instance(name="keep", vmid=352, profile="lightweight",
                   template="local:vztmpl/base.tar.zst", gpu_id="",
                   gpu_mode="", state="running", node="test-node")

GUESTS = [
    # owned -> never pruned
    {"vmid": 352, "name": "mvm-keep", "node": "test-node",
     "status": "running", "type": "lxc"},
    # orphan, stopped -> pruned
    {"vmid": 364, "name": "mvm-old-a", "node": "test-node",
     "status": "stopped", "type": "lxc"},
    # orphan, running -> needs --include-running
    {"vmid": 365, "name": "mvm-old-b", "node": "test-node",
     "status": "running", "type": "lxc"},
    # mvm-named but outside the pool (e.g. the base template) -> ignored
    {"vmid": 900, "name": "mvm-base", "node": "test-node",
     "status": "stopped", "type": "lxc"},
    # hand-made guest -> ignored
    {"vmid": 370, "name": "webserver", "node": "test-node",
     "status": "running", "type": "lxc"},
]


class StubPve:
    local_node = "test-node"
    destroyed = []
    stopped = []

    def __init__(self, *a, **kw):
        pass

    def is_local(self, node):
        return node == "test-node"

    def nodes(self):
        return [{"node": "test-node", "status": "online"}]

    def cluster_guests(self):
        return list(GUESTS)

    def status(self, node, vmid):
        for guest in GUESTS:
            if guest["vmid"] == int(vmid):
                return guest["status"]
        return "absent"

    def stop(self, node, vmid, force=False):
        StubPve.stopped.append(int(vmid))

    def destroy(self, node, vmid, force=False, purge=False):
        StubPve.destroyed.append(int(vmid))
        GUESTS[:] = [g for g in GUESTS if g["vmid"] != int(vmid)]


provision_mod.Pve = StubPve
prov = provision_mod.Provisioner(cfg, db, StubPve())

dry = prov.prune_orphans()
check([row["vmid"] for row in dry["orphans"]] == [364, 365],
      "only in-pool mvm-named leftovers are candidates")
check(dry["destroyed"] == [], "the default run destroys nothing")
check(StubPve.destroyed == [], "pct destroy was not called")
check([row["vmid"] for row in dry["skipped"]] == [365],
      "a running orphan is skipped without --include-running")

real = prov.prune_orphans(dry_run=False)
check(StubPve.destroyed == [364], "the stopped orphan is destroyed")
check([row["vmid"] for row in real["skipped"]] == [365],
      "the running orphan is still skipped")

rest = prov.prune_orphans(dry_run=False, include_running=True)
check(StubPve.stopped == [365], "a running orphan is stopped first")
check(StubPve.destroyed == [364, 365], "then destroyed")
check(db.get_instance("keep") is not None, "the owned instance is untouched")
check(any(g["vmid"] == 900 for g in GUESTS), "the base template is untouched")
check(any(g["vmid"] == 370 for g in GUESTS), "a hand-made guest is untouched")

ops = [row for row in db.list_operations(50) if row["action"] == "instance.prune"]
check(len(ops) == 2, "each prune is recorded in the operations log")

print(f"\nall {CHECKS} checks passed")
PY

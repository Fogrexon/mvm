#!/bin/sh
# Smoke test for GPU-lease drift: a running instance that holds no lease, and
# `start`/`restart` on a guest that is already running.
#
# Runs as a normal user with a throwaway SQLite database and a stubbed PVE
# layer, so no Proxmox and no root are involved.
#
#   ./tests/gpu_lease_smoke.sh
#
# Exit code 0 = every check passed.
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
from mvm.reconcile import Reconciler  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


tmp = tempfile.mkdtemp(prefix="mvm-lease-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["nodes"] = ["test-node"]
GPU = "test-node:amd-igpu0"

db = Database.open(cfg["db_path"])
db.insert_instance(name="pod", vmid=367, profile="gpu",
                   template="local:vztmpl/base.tar.zst", gpu_id=GPU,
                   gpu_mode="exclusive", state="running", node="test-node")


class StubPve:
    """Only what the lease paths touch; the guest is always up."""

    local_node = "test-node"
    starts = 0
    reboots = 0

    def __init__(self, *a, **kw):
        pass

    def is_local(self, node):
        return node == "test-node"

    def status(self, node, vmid):
        return "running"

    def start(self, node, vmid):
        StubPve.starts += 1
        raise provision_mod.PveError("CT 367 already running")

    def reboot(self, node, vmid):
        StubPve.reboots += 1

    def stop(self, node, vmid):
        pass

    def nodes(self):
        return [{"node": "test-node", "status": "online"}]

    def cluster_guests(self):
        return [
            {"vmid": 367, "name": "mvm-pod", "node": "test-node",
             "status": "running", "type": "lxc"},
            {"vmid": 368, "name": "mvm-rival", "node": "test-node",
             "status": "running", "type": "lxc"},
        ]


provision_mod.Pve = StubPve
prov = provision_mod.Provisioner(cfg, db, StubPve())
prov._provision_agent = lambda name: None


def leases():
    return {row["gpu_id"]: row["instance"] for row in db.list_leases()}


# -- the reported drift: running, GPU attached, no lease ---------------------
check(leases() == {}, "leaseless running instance starts out with no lease")

# `start` on an already running guest must not hand the GPU back.
result = prov.start("pod")
check(result.get("already_running") is True, "start on a running guest is a no-op")
check(StubPve.starts == 0, "it does not call pct start")
check(leases().get(GPU) == "pod", "it (re)acquires the missing lease")

db.release_lease(GPU)
prov.restart("pod")
check(StubPve.reboots == 1, "restart still reboots the guest")
check(leases().get(GPU) == "pod", "restart keeps/restores the lease")

# -- a start failure on a running guest must not unlease it ------------------
db.release_lease(GPU)
db.update_instance_state("pod", "stopped")
prov.start("pod")   # stub raises "already running" while status says running
check(leases().get(GPU) == "pod",
      "a failed pct start on a running guest keeps the lease")

# -- reconcile reports and repairs the drift ---------------------------------
db.release_lease(GPU)
rec = Reconciler(cfg, db, StubPve())
report = rec.run(fix=False)
names = [row["name"] for row in report["missing_gpu_leases"]]
check(names == ["pod"], "reconcile reports the running-but-unleased GPU")
check(report["counts"]["missing_gpu_leases"] == 1, "the count is in the summary")
check(leases() == {}, "a read-only reconcile changes nothing")

report = rec.run(fix=True)
check(leases().get(GPU) == "pod", "reconcile --fix re-acquires the lease")
check(any(row["action"] == "acquire_gpu_lease" for row in report["fixed"]),
      "the repair is listed under fixed")
check(rec.run(fix=False)["missing_gpu_leases"] == [], "the drift is gone")

# -- an exclusive lease is never stolen from another instance ----------------
db.release_lease(GPU)
# A real instance row (so its lease is not "stale") that holds this GPU.
db.insert_instance(name="rival", vmid=368, profile="gpu",
                   template="local:vztmpl/base.tar.zst", gpu_id="",
                   gpu_mode="", state="running", node="test-node")
db.acquire_lease(GPU, "rival", "exclusive")
report = rec.run(fix=True)
entries = report["missing_gpu_leases"]

check(entries and entries[0].get("leased_to") == "rival",
      "a conflicting holder is reported, not stolen")
check(entries[0]["action"] == "resolve conflict by hand",
      "the conflict is left for a human")
check(leases().get(GPU) == "rival", "the other instance keeps its lease")

print(f"\nall {CHECKS} checks passed")
PY

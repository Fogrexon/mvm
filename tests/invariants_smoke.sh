#!/bin/sh
# Invariant: every running instance with a gpu_id must hold a lease row.
# A conflicting lease must never be allowed to leave a running pod unleased.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sys
import tempfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm.config import load_config           # noqa: E402
from mvm.db import Database                  # noqa: E402
from mvm.provision import Provisioner, ProvisionError  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


tmp = tempfile.mkdtemp(prefix="mvm-invariant-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["api"] = dict(cfg["api"], auto_agent=False)
db = Database.open(cfg["db_path"])
for name, vmid, state in (("gpu1", 360, "stopped"), ("gpu2", 361, "running")):
    db.insert_instance(name=name, vmid=vmid, profile="standard",
                       template="local:vztmpl/base.tar.zst",
                       gpu_id="node1:amd-igpu0", gpu_mode="exclusive",
                       state=state, node="node1")

# gpu2 holds the only lease; starting (or re-starting) gpu1 must not leave
# gpu1 running without one.
db.acquire_lease("node1:amd-igpu0", "gpu2", "exclusive")


class StubPve:
    local_node = "node1"

    def status(self, node, vmid):
        return "running"

    def start(self, node, vmid):
        return "started"


prov = Provisioner(cfg, db, StubPve())
try:
    prov.start("gpu1")
except ProvisionError as exc:
    print(f"   start refused: {exc}")
else:
    print("   start returned success")

unleased = [
    row["name"] for row in db.list_instances()
    if row.get("state") == "running" and row.get("gpu_id")
    and not db.has_lease(row["gpu_id"], row["name"])
]
check(not unleased, f"running GPU pods without a lease: {unleased}")
print(f"\n{CHECKS} checks passed")
PY

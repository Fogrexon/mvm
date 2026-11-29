#!/bin/sh
# A failed pct start must fail the whole operation and roll the lease back,
# even when a later status probe still claims the guest is running.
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
from mvm.pve import PveError                 # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


tmp = tempfile.mkdtemp(prefix="mvm-startfail-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["api"] = dict(cfg["api"], auto_agent=False)
db = Database.open(cfg["db_path"])
db.insert_instance(name="gpu1", vmid=360, profile="standard",
                   template="local:vztmpl/base.tar.zst",
                   gpu_id="node1:amd-igpu0", gpu_mode="exclusive",
                   state="stopped", node="node1")


class StubPve:
    local_node = "node1"

    def status(self, node, vmid):
        # Deliberately misleading: a failed pct start still looks "running".
        return "running"

    def start(self, node, vmid):
        raise PveError("pct start failed")


prov = Provisioner(cfg, db, StubPve())
try:
    prov.start("gpu1")
except ProvisionError as exc:
    check("failed to start gpu1" in str(exc), f"operation failed: {exc}")
else:
    check(False, "start must fail when pct start fails")

leases = db.list_leases()
check(not leases, f"no lease left after the failed start: {leases}")
check(db.get_instance("gpu1")["state"] != "running",
      "state was not flipped to running")
print(f"\n{CHECKS} checks passed")
PY

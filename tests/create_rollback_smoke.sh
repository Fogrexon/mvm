#!/bin/sh
# If the database write fails after pct create, the container is destroyed and
# the failure reaches the caller.  No orphan is left behind.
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
from mvm.db import Database, DbError          # noqa: E402
from mvm.provision import Provisioner, ProvisionError  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


tmp = tempfile.mkdtemp(prefix="mvm-rollback-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["api"] = dict(cfg["api"], auto_agent=False)
db = Database.open(cfg["db_path"])


class StubPve:
    local_node = "node1"

    def __init__(self):
        self.created = []
        self.destroyed = []

    def is_local(self, node):
        return False

    def create(self, node, vmid, template, options):
        self.created.append(int(vmid))
        return "created"

    def destroy(self, node, vmid, *, force=False, purge=False):
        self.destroyed.append((int(vmid), force))
        return "destroyed"


pve = StubPve()
prov = Provisioner(cfg, db, pve)
plan = {
    "name": "newpod", "vmid": 360, "node": "node1",
    "profile": {"name": "lightweight"}, "template": "local:vztmpl/base.tar.zst",
    "gpu_id": None, "gpu_mode": None, "volumes": [], "tags": "", "ip": "",
    "start": False, "options": {}, "commands": [{"argv": ["pct", "create"]}],
}
prov.plan_create = lambda *args, **kwargs: dict(plan)  # type: ignore[method-assign]


def boom(**kwargs):
    raise DbError("database write failed")


db.insert_instance = boom  # type: ignore[method-assign]

try:
    prov.create("newpod", "lightweight")
except ProvisionError as exc:
    check("database write failed" in str(exc), f"failure reaches caller: {exc}")
else:
    check(False, "create must fail when the database write fails")

check(pve.created == [360], "pct create was attempted")
check(pve.destroyed == [(360, True)], f"container was rolled back: {pve.destroyed}")
check(db.get_instance("newpod") is None, "no database row was left behind")
print(f"\n{CHECKS} checks passed")
PY

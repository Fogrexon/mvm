#!/bin/sh
# Smoke test for shared GPU leases (no Proxmox, no root).
#
#   ./tests/gpu_shared_smoke.sh
#
# Exit code 0 = every check passed.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sqlite3
import sys
import tempfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import gpu as gpu_mod  # noqa: E402
from mvm.config import ConfigError, load_config  # noqa: E402
from mvm.db import Database, DbError  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


def refuses(fn, what):
    try:
        fn()
    except (DbError, ConfigError) as exc:
        check(True, f"{what} ({str(exc)[:48]})")
    else:
        check(False, what)


tmp = tempfile.mkdtemp(prefix="mvm-shared-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
GPU = "node1:amd-igpu0"

# -- a gpu_leases table with one key per GPU is rebuilt -----------------------
db_path = os.path.join(tmp, "old.db")
raw = sqlite3.connect(db_path)
raw.executescript("""
CREATE TABLE gpu_leases (
    gpu_id      TEXT PRIMARY KEY,
    instance    TEXT NOT NULL,
    mode        TEXT NOT NULL,
    acquired_at TEXT NOT NULL
);
INSERT INTO gpu_leases VALUES ('node1:amd-igpu0', 'existing-pod', 'exclusive', 'x');
""")
raw.commit()
raw.close()
old = Database.open(db_path)
check([row["instance"] for row in old.list_leases()] == ["existing-pod"],
      "an old database keeps its lease rows")
try:
    old.acquire_lease(GPU, "second-pod", "shared")
    check(False, "exclusive holder still blocks a shared request")
except DbError:
    check(True, "exclusive holder still blocks a shared request")
old.release_lease(GPU, "existing-pod")
old.acquire_lease(GPU, "a", "shared")
old.acquire_lease(GPU, "b", "shared")
check(sorted(row["instance"] for row in old.list_leases(GPU)) == ["a", "b"],
      "the rebuilt table holds several shared holders")
old.close()

# -- mode resolution ---------------------------------------------------------
check(gpu_mod.lease_mode(cfg) == "exclusive", "gpu.mode is the default")
check(gpu_mod.lease_mode(cfg, "shared") == "shared",
      "an explicit shared request overrides the default")
shared_cfg = dict(cfg, gpu=dict(cfg["gpu"], mode="shared"))
check(gpu_mod.lease_mode(shared_cfg) == "shared", "gpu.mode: shared becomes the default")
pinned = dict(cfg, gpu=dict(cfg["gpu"], allow_shared=False))
refuses(lambda: gpu_mod.lease_mode(pinned, "shared"),
        "gpu.allow_shared: false refuses a shared request")
refuses(lambda: gpu_mod.lease_mode(cfg, "maybe"), "an unknown mode is refused")

# -- the database rules ------------------------------------------------------
db = Database.open(cfg["db_path"])
db.acquire_lease(GPU, "pod-a", "shared")
db.acquire_lease(GPU, "pod-b", "shared")
check(len(db.list_leases(GPU)) == 2, "two pods share one GPU")
check(db.get_lease(GPU) is None, "no exclusive holder is reported")
check(db.has_lease(GPU, "pod-a") and not db.has_lease(GPU, "pod-c"),
      "has_lease is per instance")
refuses(lambda: db.acquire_lease(GPU, "pod-c", "exclusive"),
        "exclusive is refused while shared holders exist")
db.release_lease(GPU, "pod-a")
check([row["instance"] for row in db.list_leases(GPU)] == ["pod-b"],
      "releasing one holder keeps the other")
db.release_lease(GPU, "pod-b")
db.acquire_lease(GPU, "pod-c", "exclusive")
refuses(lambda: db.acquire_lease(GPU, "pod-d", "shared"),
        "an exclusive holder blocks new shared holders")
refuses(lambda: db.acquire_lease(GPU, "pod-e", "exclusive"),
        "an exclusive holder blocks a second exclusive holder")
db.release_leases_for_instance("pod-c")
db.acquire_lease(GPU, "pod-f", "shared")
check(db.has_lease(GPU, "pod-f"), "releasing the exclusive holder frees the GPU")
db.release_lease(GPU)
check(db.list_leases(GPU) == [], "release_lease(gpu) clears every holder")

# -- instance bookkeeping ----------------------------------------------------
db.insert_instance(name="pod-a", vmid=360, profile="gpu",
                   template="local:vztmpl/base.tar.zst", gpu_id=GPU,
                   gpu_mode="shared", state="running", node="node1")
db.acquire_lease(GPU, "pod-a", "shared")
lease = db.get_instance_lease(GPU, "pod-a")
check(lease and lease["mode"] == "shared", "the instance lease is found by name")
check(db.get_instance("pod-a")["gpu_mode"] == "shared", "gpu_mode is stored")

# -- what inventory reports to the CLI/panel ---------------------------------
class FakePve:
    local_node = "node1"

    def node_gpu_presence(self, node):
        return []


gpu = gpu_mod.GpuInventory(id="amd-igpu0", vendor="amd", model="AMD GPU",
                           devices=[], online=True, node="node1")
gpu_mod.inventory_all = lambda cfg, pve, unreachable=None: [gpu]
entries = gpu_mod.describe(cfg, FakePve(),
                           {GPU: [{"instance": "pod-a", "mode": "shared",
                                   "acquired_at": "now"},
                                  {"instance": "pod-b", "mode": "shared",
                                   "acquired_at": "now"}]})
entry = entries[0]
check([row["instance"] for row in entry["leases"]] == ["pod-a", "pod-b"],
      "describe() lists every holder")
check(entry["available"] is False,
      "with gpu.mode: exclusive a shared-occupied GPU is not offered")
entries = gpu_mod.describe(shared_cfg, FakePve(),
                           {GPU: [{"instance": "pod-a", "mode": "shared",
                                   "acquired_at": "now"}]})
check(entries[0]["available"] is True,
      "with gpu.mode: shared another pod may join")
entries = gpu_mod.describe(shared_cfg, FakePve(),
                           {GPU: [{"instance": "pod-a", "mode": "exclusive",
                                   "acquired_at": "now"}]})
check(entries[0]["available"] is False, "an exclusive holder is never available")

# -- gpu_mode survives the CLI -> API body -----------------------------------
from mvm.cli import build_create_body  # noqa: E402

body = build_create_body("pod-x", {"profile": "gpu", "gpu_id": GPU,
                                   "gpu_mode": "shared", "volumes": []})
check(body.get("gpu_mode") == "shared", "create --gpu-mode reaches the API body")
check(body.get("gpu") == GPU, "the GPU id is still forwarded")
body = build_create_body("pod-y", {"profile": "gpu", "gpu": "auto"})
check(body.get("gpu_mode") is None, "no flag means 'use gpu.mode from config'")

print(f"\nall {CHECKS} checks passed")
PY

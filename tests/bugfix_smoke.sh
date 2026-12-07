#!/bin/sh
# Regression checks for bugs found in the 3.1.0 review (no Proxmox, no root):
#
#   * token scope: exec_targets must not change another pod's GPU lease, a GPU
#     profile is a GPU request for a spawn token, reconcile --prune is
#     admin-only, POST /v1/tokens keeps exec_targets
#   * volumes: the volumes root itself (or an overlapping path) cannot be
#     adopted, and removing such a volume never deletes the root
#   * reconcile --fix never marks instances LOST when Proxmox listed nothing
#   * the IP pool does not treat 10.0.0.5 as taken by 10.0.0.50
#   * node-less shared GPU leases migrate per instance
#   * a failed exposure listener leaves no registration behind
#
#   ./tests/bugfix_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import socket
import sys
import tempfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import tokens  # noqa: E402
from mvm.api import Api  # noqa: E402,F401  (import check: api module loads)
from mvm.db import Database  # noqa: E402
from mvm.expose import ExposeError, Exposures  # noqa: E402
from mvm.pve import PveError  # noqa: E402
from mvm.provision import Provisioner  # noqa: E402
from mvm.reconcile import Reconciler  # noqa: E402
from mvm.volumes import VolumeError, Volumes  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok   {what}")


def raises(fn, errors, what):
    try:
        fn()
    except errors as exc:
        check(True, f"{what} ({str(exc)[:60]})")
        return
    check(False, what)


TMP = tempfile.mkdtemp(prefix="mvm-bugfix-")
db = Database.open(os.path.join(TMP, "mvm.db"))
for vmid, name in ((351, "agent"), (352, "other"), (353, "agent-kid")):
    db.insert_instance(name=name, vmid=vmid, profile="gpu", template="t",
                       gpu_id="node1:nvidia-gpu0", gpu_mode="shared",
                       state="running", node="node1")

# --- token scope -------------------------------------------------------
pod = tokens.Principal(admin=False, token={
    "id": 7, "instance": "agent", "actions": "inspect,exec,create",
    "exec_targets": "other", "max_children": 3})


def allowed(method, path, params, body=None):
    try:
        tokens.authorize(pod, method=method, path=path, params=params,
                         body=body or {}, db=db, cfg={})
    except tokens.TokenError:
        return False
    return True


check(allowed("GET", "/v1/instances/other", {"name": "other"}),
      "exec_targets still allows inspecting the other pod")
check(not allowed("POST", "/v1/instances/other/gpu-mem", {"name": "other"}),
      "exec_targets does not allow changing the other pod's VRAM reservation")
check(not allowed("POST", "/v1/instances/other/gpu-mode", {"name": "other"}),
      "exec_targets does not allow changing the other pod's lease mode")
check(allowed("POST", "/v1/instances/agent/gpu-mem", {"name": "agent"}),
      "a pod may still change its own reservation")
check(not allowed("POST", "/v1/reconcile", {}, {"prune": True}),
      "reconcile --prune (destroys guests) is admin-only")
check(allowed("POST", "/v1/reconcile", {}, {}),
      "a read-only reconcile stays open to any token")

spawn_cfg = {"api": {"spawn": {"allow_gpu": False}},
             "profiles": {"gpu": {"cores": 2, "memory_mb": 1024, "disk_gb": 8,
                                  "gpu": True},
                          "small": {"cores": 1, "memory_mb": 512, "disk_gb": 4}}}
raises(lambda: tokens.constrain_create(
           pod, {"name": "agent-x", "profile": "gpu"}, db=db, cfg=spawn_cfg),
       tokens.TokenError,
       "a spawn token cannot get a GPU through a GPU profile")
body = {"name": "agent-y", "profile": "small"}
tokens.constrain_create(pod, body, db=db, cfg=spawn_cfg)
check(True, "a CPU profile still spawns")

import inspect  # noqa: E402
from mvm import api as api_mod  # noqa: E402
check("exec_targets=body.get(\"exec_targets\")"
      in inspect.getsource(api_mod.Api.token_create),
      "POST /v1/tokens passes exec_targets through to the token")

# --- volumes ---------------------------------------------------------------
root = os.path.join(TMP, "volumes")
os.makedirs(os.path.join(root, "data", "inner"))
with open(os.path.join(root, "data", "keep.txt"), "w") as fh:
    fh.write("x")


class LocalPve:
    local_node = "node1"

    def is_local(self, node):
        return node == "node1"


vcfg = {"volumes_root": root, "volumes_extra_roots": []}
vols = Volumes(vcfg, db, LocalPve())
raises(lambda: vols.adopt(root, name="everything"), VolumeError,
       "the volumes root itself cannot be adopted")
raises(lambda: vols.adopt(".", name="dot"), VolumeError,
       "'.' (the root, relative) cannot be adopted either")
vols.adopt("data")
raises(lambda: vols.adopt("data/inner", name="inner"), VolumeError,
       "a path inside an existing volume cannot be adopted")
# An older release could register the root; removing it must not wipe it.
db.insert_volume(name="legacyroot", path=root, node="node1")
vols.remove("legacyroot", force=True)
check(os.path.isfile(os.path.join(root, "data", "keep.txt")),
      "removing a volume that is the root never deletes the root")

# --- reconcile -------------------------------------------------------------


class BlindPve:
    local_node = "node1"

    def cluster_guests(self):
        raise PveError("pvesh: connection refused")

    def nodes(self):
        return []


report = Reconciler({"vmid_pool": {"start": 350, "end": 399}}, db,
                    BlindPve()).run(fix=True)
check(report["fix"] is False and report["fix_refused"],
      "reconcile --fix refuses to repair when Proxmox cannot be listed")
check(all(r["state"] != "LOST" for r in db.list_instances()),
      "no instance was marked LOST from a failed listing")


class EmptyPve(BlindPve):
    def cluster_guests(self):
        return []


report = Reconciler({"vmid_pool": {"start": 350, "end": 399}}, db,
                    EmptyPve()).run(fix=True)
check(report["fix_refused"] and all(
          r["state"] != "LOST" for r in db.list_instances()),
      "an empty guest list does not mark every instance LOST")

# --- IP pool exact match ---------------------------------------------------


class NetPve:
    local_node = "node1"

    def cluster_guests(self):
        return [{"node": "node1", "vmid": 360}]

    def config(self, node, vmid):
        return {"net0": "name=eth0,bridge=vmbr0,ip=10.0.0.50/24,gw=10.0.0.1"}

    def run(self, argv, check=True, timeout=None):
        class Done:
            returncode = 1
        return Done()


prov = Provisioner.__new__(Provisioner)
prov.cfg, prov.db, prov.pve = {}, db, NetPve()
check(not prov._ip_in_use("10.0.0.5"),
      "10.0.0.5 is free even though 10.0.0.50 is configured")
check(prov._ip_in_use("10.0.0.50"), "10.0.0.50 itself is in use")

# --- node-less shared leases ----------------------------------------------
db.conn.execute("INSERT INTO gpu_leases(gpu_id, instance, mode, acquired_at)"
                " VALUES ('gpu0','agent','shared','t'),('gpu0','other','shared','t')")
db.conn.execute("INSERT INTO gpu_leases(gpu_id, instance, mode, acquired_at)"
                " VALUES ('node1:gpu0','agent','shared','t')")
db.conn.commit()
db.migrate_gpu_lease_ids("node1")
rows = sorted((r["gpu_id"], r["instance"]) for r in db.list_leases())
check(rows == [("node1:gpu0", "agent"), ("node1:gpu0", "other")],
      "shared node-less leases migrate per instance without a key clash")

# --- exposures -------------------------------------------------------------
blocker = socket.socket()
blocker.bind(("127.0.0.1", 0))
blocker.listen(1)
busy = blocker.getsockname()[1]
ex = Exposures({"api": {}}, db.path, LocalPve())
raises(lambda: ex.add("web", "agent", 80, bind="127.0.0.1", listen_port=busy),
       ExposeError, "an exposure whose port is taken fails")
check(db.get_exposure("web") is None,
      "the failed exposure left no registration behind")
blocker.close()
row = ex.add("web", "agent", 80, bind="127.0.0.1")
db.delete_exposures_for_instance("agent")
closed = ex.prune()
check(closed and not ex._live, "prune() closes listeners of removed exposures")
# A new listener (SO_REUSEADDR, like Exposure.start) can take the port again.
probe = socket.socket()
probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
probe.bind(("127.0.0.1", int(row["listen_port"])))
probe.listen(1)
probe.close()
check(True, "the pruned listener's port can be listened on again")

# --- spawn tokens and fixed addresses ---------------------------------------
for ip in ("10.0.0.1/24", "192.168.1.1/24"):
    raises(lambda ip=ip: tokens.constrain_create(
               pod, {"name": "agent-z", "profile": "small", "ip": ip},
               db=db, cfg=spawn_cfg),
           tokens.TokenError, f"a spawn token cannot take the fixed address {ip}")
for ip in ("pool", "dhcp", None):
    tokens.constrain_create(pod, {"name": "agent-z", "profile": "small", "ip": ip},
                            db=db, cfg=spawn_cfg)
check(True, "a spawn token may still use pool, dhcp or the default")

# --- address claims ----------------------------------------------------------
check(db.reserve_ip("10.0.0.70", "a"), "the first create claims 10.0.0.70")
check(not db.reserve_ip("10.0.0.70", "b"),
      "a concurrent create cannot claim the same address")
check(db.allocated_ips().get("10.0.0.70") == "a",
      "a claimed address counts as allocated (the pool skips it)")
db.conn.execute("UPDATE instances SET ip = '10.0.0.71' WHERE name = 'other'")
db.conn.commit()
check(not db.reserve_ip("10.0.0.71", "c"),
      "an address an instance already has cannot be claimed")
db.release_ip("10.0.0.70")
check(db.reserve_ip("10.0.0.70", "b"), "a released claim is free again")
db.conn.execute("UPDATE ip_reservations SET created_at = '2000-01-01T00:00:00+00:00'")
db.conn.execute("INSERT INTO vmid_reservations VALUES (399, 'crashed', "
                "'2000-01-01T00:00:00+00:00')")
db.conn.commit()
db.clear_stale_reservations()
check("10.0.0.70" not in db.allocated_ips() and 399 not in db.list_reserved_vmids(),
      "claims left by a crashed create expire")
import inspect as _inspect  # noqa: E402
from mvm import provision as _prov  # noqa: E402
check("clear_stale_reservations" in _inspect.getsource(_prov.Provisioner.used_vmids),
      "vmid allocation clears stale claims")

print(f"\n{CHECKS} checks passed")
PY

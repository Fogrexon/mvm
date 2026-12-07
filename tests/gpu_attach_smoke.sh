#!/bin/sh
# Smoke test for attaching/detaching a GPU on an existing instance (no
# Proxmox, no GPU, no root): only while the container is stopped, devN
# placement after existing entries, other passthrough devices left alone,
# the lease taken at start, and the agent-token rules for the routes.
#
#   ./tests/gpu_attach_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sys
import tempfile

sys.path.insert(0, sys.argv[1])
REPO = sys.argv[1]

from mvm import gpu as gpu_mod  # noqa: E402
from mvm import provision as provision_mod  # noqa: E402
from mvm import tokens  # noqa: E402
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


def refuses(fn, what, needle=""):
    try:
        fn()
    except (provision_mod.ProvisionError, gpu_mod.GpuError, tokens.TokenError) as exc:
        check(needle in str(exc), f"{what} ({str(exc)[:70]})")
    else:
        check(False, what)


# -- helpers -----------------------------------------------------------------
conf = {"dev0": "path=/dev/fuse,mode=0666", "dev3": "/dev/net/tun",
        "mp0": "/x,mp=/y", "net0": "name=eth0"}
check(gpu_mod.dev_entries(conf) == {0: "/dev/fuse", 3: "/dev/net/tun"},
      "dev_entries parses path= and bare-path devN values")
check(gpu_mod.next_dev_index(conf) == 4 and gpu_mod.next_dev_index({}) == 0,
      "next_dev_index goes past the highest devN in use")

tmp = tempfile.mkdtemp(prefix="mvm-gpuattach-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["nodes"] = ["node1"]
cfg["vmid_pool"] = {"start": 350, "end": 399}
cfg["template"] = "local:vztmpl/mvm-base.tar.zst"
cfg["volumes_root"] = os.path.join(tmp, "volumes")
cfg["api"] = dict(cfg["api"], auto_agent=False)
cfg["gpu"]["usage"] = False
cfg["gpu"]["vendors"]["nvidia"]["vram"] = "16G"
os.makedirs(cfg["volumes_root"], exist_ok=True)

check(gpu_mod.is_gpu_device_path(cfg, "/dev/nvidia0")
      and gpu_mod.is_gpu_device_path(cfg, "/dev/dri/renderD128")
      and not gpu_mod.is_gpu_device_path(cfg, "/dev/fuse"),
      "vendor patterns tell GPU device nodes from other passthrough devices")


class StubPve:
    local_node = "node1"

    def __init__(self, *a, **kw):
        self.created = []
        self.running = set()
        self.confs = {}

    def is_local(self, node):
        return node == "node1"

    def node_names(self):
        return ["node1"]

    def nodes(self):
        return [{"node": "node1", "status": "online", "maxcpu": 64,
                 "maxmem": 512 * 1024 ** 3, "mem": 4 * 1024 ** 3, "cpu": 0.05,
                 "guests": 3, "placement": True,
                 "rootfs_storage": {"avail": 5000 * 1024 ** 3}}]

    def cluster_guests(self):
        return []

    def node_storage(self, node):
        return [
            {"storage": "local-lvm", "type": "lvmthin", "content": "rootdir",
             "avail": 5000 * 1024 ** 3, "total": 9000 * 1024 ** 3},
            {"storage": "local", "type": "dir", "content": "vztmpl,iso",
             "avail": 100 * 1024 ** 3, "total": 200 * 1024 ** 3},
        ]

    def storage_for(self, node, storage_id):
        for row in self.node_storage(node):
            if row["storage"] == storage_id:
                return row
        return None

    def template_exists(self, volid, node=None):
        return True

    def status(self, node, vmid):
        return "running" if int(vmid) in self.running else "stopped"

    def guest(self, node, vmid):
        if int(vmid) in self.created:
            return {"vmid": int(vmid), "node": node,
                    "status": self.status(node, vmid),
                    "name": f"pod{int(vmid)}", "type": "lxc"}
        return None

    def create(self, node, vmid, template, options):
        self.created.append(int(vmid))
        self.confs[int(vmid)] = {k.lstrip("-"): v for k, v in options
                                 if k.startswith("--dev")}

    def set(self, node, vmid, options, delete=None):
        conf = self.confs.setdefault(int(vmid), {})
        for key, value in options:
            conf[key.lstrip("-")] = value
        for key in delete or []:
            conf.pop(key, None)

    def start(self, node, vmid):
        self.running.add(int(vmid))

    def stop(self, node, vmid, force=False):
        self.running.discard(int(vmid))

    def config(self, node, vmid):
        return dict(self.confs.get(int(vmid), {}))


dev = gpu_mod.Device(path="/dev/nvidia0", kind="c", major=195, minor=0,
                     host_mode=0o666, mode="0666")
ctl = gpu_mod.Device(path="/dev/nvidiactl", kind="c", major=195, minor=255,
                     host_mode=0o666, mode="0666")
FAKE_GPU = gpu_mod.GpuInventory(id="nvidia-gpu0", vendor="nvidia", model="Fake",
                                devices=[dev, ctl], node="node1")
gpu_mod.inventory_all = lambda cfg, pve, unreachable=None: [FAKE_GPU]
gpu_mod.inventory_for_node = lambda cfg, pve, node: [FAKE_GPU]
provision_mod.Pve = StubPve
db = Database.open(cfg["db_path"])
pve = StubPve()
prov = provision_mod.Provisioner(cfg, db, pve)
prov._provision_agent = lambda name: None
prov.sync_names = lambda *a, **kw: None
L = FAKE_GPU.lease_id

# -- attach ------------------------------------------------------------------
prov.create("box", "lightweight")
vmid = int(db.get_instance("box")["vmid"])
pve.confs[vmid]["dev0"] = "path=/dev/fuse,mode=0666"
refuses(lambda: prov.attach_gpu("box"), "attach is refused while running",
        "stop it first")
check(pve.config("node1", vmid).get("dev1") is None
      and db.get_instance("box")["gpu_id"] is None,
      "the refused attach changed nothing")
prov.stop("box")
refuses(lambda: prov.attach_gpu("box", mem="64G"),
        "attach refuses a reservation above the GPU's VRAM", "exceeds")
result = prov.attach_gpu("box", mode="shared", mem="6G")
conf_now = pve.config("node1", vmid)
check(result["gpu_id"] == L and result["dev_keys"] == ["dev1", "dev2"],
      "attach adds the GPU's devices after the existing devN")
check(conf_now["dev0"] == "path=/dev/fuse,mode=0666"
      and conf_now["dev1"].startswith("path=/dev/nvidia0"),
      "existing passthrough devices are kept")
row = db.get_instance("box")
check(row["gpu_id"] == L and row["gpu_mode"] == "shared"
      and row["gpu_mem_mb"] == 6144, "the instance row records GPU, mode and VRAM")
check(not db.has_lease(L, "box"), "a stopped instance takes no lease at attach")
refuses(lambda: prov.attach_gpu("box"), "a second attach is refused",
        "already has GPU")

prov.start("box")
check(db.get_instance_lease(L, "box")["mem_mb"] == 6144,
      "start takes the lease with the attached settings")

# -- detach ------------------------------------------------------------------
refuses(lambda: prov.detach_gpu("box"), "detach is refused while running",
        "stop it first")
check(db.get_instance("box")["gpu_id"] == L and "dev1" in pve.config("node1", vmid),
      "the refused detach changed nothing")
prov.stop("box")
result = prov.detach_gpu("box")
conf_now = pve.config("node1", vmid)
check(result["removed"] == ["dev1", "dev2"], "detach removes the GPU devN entries")
check(conf_now == {"dev0": "path=/dev/fuse,mode=0666"},
      "detach leaves other passthrough devices alone")
row = db.get_instance("box")
check(row["gpu_id"] is None and row["gpu_mode"] is None and row["gpu_mem_mb"] == 0,
      "detach clears GPU, mode and VRAM on the instance")
refuses(lambda: prov.detach_gpu("box"), "detaching with no GPU is refused",
        "no GPU attached")
prov.start("box")
check(not db.list_leases(L), "a detached instance starts without a lease")
prov.stop("box")

# A GPU created with the instance can be detached too.
prov.create("gbox", "gpu", start=False)
gvmid = int(db.get_instance("gbox")["vmid"])
check(any(k.startswith("dev") for k in pve.config("node1", gvmid)),
      "a GPU instance has devN entries from create")
prov.detach_gpu("gbox")
check(not any(k.startswith("dev") for k in pve.config("node1", gvmid)),
      "detach strips a create-time GPU")

# -- agent tokens --------------------------------------------------------------
parent_tok, _ = tokens.issue(db, instance="box", actions="create,inspect",
                             max_children=-1, spawn_gpu=True)
child_tok, _ = tokens.issue(db, instance="box", actions="create,inspect",
                            max_children=-1)
db.mark_created_by_token("gbox", int(parent_tok["id"]))
fam = {int(parent_tok["id"]), int(child_tok["id"])}
with_gpu = tokens.Principal(admin=False, token=parent_tok, family=fam)
no_gpu = tokens.Principal(admin=False, token=child_tok, family=fam)
cfg_api = dict(cfg)
cfg_api["api"] = dict(cfg["api"], spawn=dict((cfg["api"].get("spawn") or {}),
                                              allow_gpu=True))


def authz(principal, method, name, body=None, conf=cfg_api):
    tokens.authorize(principal, method=method, path=f"/v1/instances/{name}/gpu",
                     params={"name": name}, body=body or {}, db=db, cfg=conf)


check(tokens.classify("POST", "/v1/instances/x/gpu", {"name": "x"})
      == ("create", "x")
      and tokens.classify("DELETE", "/v1/instances/x/gpu", {"name": "x"})
      == ("create", "x"),
      "attach and detach are classified as create, not delete")
authz(with_gpu, "POST", "gbox")
check(True, "a spawn-gpu token may attach a GPU to its own child")
refuses(lambda: authz(no_gpu, "POST", "gbox"),
        "a token without --spawn-gpu cannot attach", "spawn-gpu")
refuses(lambda: authz(with_gpu, "POST", "gbox", conf=cfg),
        "attach needs api.spawn.allow_gpu", "allow_gpu")
authz(no_gpu, "DELETE", "gbox")
check(True, "detaching from its own child needs no GPU grant")
refuses(lambda: authz(with_gpu, "POST", "box"),
        "a token cannot attach a GPU to an instance it did not create",
        "did not create")
plain = tokens.Principal(admin=False, token={"id": 99, "instance": "box",
                                              "actions": "inspect"})
refuses(lambda: authz(plain, "DELETE", "gbox"),
        "a token without create cannot detach", "create")

print(f"\n{CHECKS} checks passed")
PY

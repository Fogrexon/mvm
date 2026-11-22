#!/bin/sh
# Smoke test for the create path: the code between `mvm create` and the database
# (vmid reservation, instance row, state, cleanup) with a stubbed Proxmox.
#
# This is the test that would have caught `AttributeError: 'Database' object has
# no attribute 'reserve_vmid'` - the CLI, the API and every profile were broken
# while dry-run, reconcile and the read endpoints still worked.
#
#   ./tests/create_smoke.sh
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
from mvm.pve import PveError  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


tmp = tempfile.mkdtemp(prefix="mvm-create-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["nodes"] = ["node1"]
cfg["vmid_pool"] = {"start": 350, "end": 399}
cfg["instance_prefix"] = "mvm-"
cfg["template"] = "local:vztmpl/mvm-base.tar.zst"
cfg["volumes_root"] = os.path.join(tmp, "volumes")
cfg["api"] = dict(cfg["api"], auto_agent=False)   # no pct exec in this test
os.makedirs(cfg["volumes_root"], exist_ok=True)


class StubPve:
    """Only the calls the create path makes; nothing touches Proxmox."""

    local_node = "node1"

    def __init__(self, *a, **kw):
        self.created = []
        self.started = []

    def is_local(self, node):
        return node == "node1"

    def nodes(self):
        return [{"node": "node1", "status": "online", "maxcpu": 16,
                 "maxmem": 64 * 1024 ** 3, "mem": 4 * 1024 ** 3, "cpu": 0.05,
                 "guests": 3, "gpus": [], "placement": True,
                 "rootfs_storage": {"avail": 500 * 1024 ** 3}}]

    def cluster_guests(self):
        return []

    def node_storage(self, node):
        return [
            {"storage": "local-lvm", "type": "lvmthin", "content": "rootdir",
             "avail": 500 * 1024 ** 3, "total": 900 * 1024 ** 3},
            {"storage": "local", "type": "dir", "content": "vztmpl,iso",
             "avail": 100 * 1024 ** 3, "total": 200 * 1024 ** 3},
            {"storage": "pve-backup", "type": "dir", "content": "backup",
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
        return "stopped" if int(vmid) in self.created else "absent"

    def guest(self, node, vmid):
        if int(vmid) in self.created:
            return {"vmid": int(vmid), "node": node, "status": "stopped",
                    "name": f"mvm-pod{int(vmid)}", "type": "lxc"}
        return None

    def create(self, node, vmid, template, options):
        self.created.append(int(vmid))
        return "created"

    def start(self, node, vmid):
        self.started.append(int(vmid))
        return "started"

    def config(self, node, vmid):
        return {"hostname": f"mvm-pod{int(vmid)}"}


provision_mod.Pve = StubPve
db = Database.open(cfg["db_path"])
pve = StubPve()
prov = provision_mod.Provisioner(cfg, db, pve)
prov._provision_agent = lambda name: None

# -- the reservation API the create path needs -------------------------------
check(db.reserve_vmid(360, "probe") is True, "reserve_vmid claims a free vmid")
check(db.reserve_vmid(360, "probe") is False, "reserve_vmid refuses a taken vmid")
check(360 in db.list_reserved_vmids(), "the reservation is listed")
db.release_vmid(360)
check(db.list_reserved_vmids() == set(), "release_vmid frees it")

# -- create writes the instance -----------------------------------------------
result = prov.create("pod1", "lightweight", gpu_id=None, template=None)
check(result["name"] == "pod1", "create returns the instance")
vmid = int(result["vmid"])
check(350 <= vmid <= 399, f"the vmid comes from the pool ({vmid})")
check(vmid in pve.created, "pct create was called")
check(vmid in pve.started, "the container was started")
row = db.get_instance("pod1")
check(row is not None, "the instance row exists")
check(int(row["vmid"]) == vmid, "the row carries the vmid")
check(str(row["state"]) == "running", "the row says running")
check(row["profile"] == "lightweight", "the row carries the profile")
check(vmid not in db.list_reserved_vmids(),
      "the reservation is released once the row exists")

# -- a second create gets a different vmid and both rows are listed ----------
second = prov.create("pod2", "lightweight", gpu_id=None, template=None)
check(int(second["vmid"]) != vmid, "the next create takes another vmid")
check(len(db.list_instances()) == 2, "both instances are listed")

# -- --no-start leaves it stopped and gives the GPU lease back ----------------
third = prov.create("pod3", "lightweight", gpu_id=None, template=None, start=False)
check(str(db.get_instance("pod3")["state"]) == "stopped",
      "--no-start leaves the instance stopped")
check(int(third["vmid"]) not in pve.started, "--no-start does not boot it")

# -- a failing pct create must not leak the reservation or the row -----------
class BrokenPve(StubPve):
    def create(self, node, vmid, template, options):
        raise PveError("simulated failure")


provision_mod.Pve = BrokenPve
broken = provision_mod.Provisioner(cfg, db, BrokenPve())
broken._provision_agent = lambda name: None
try:
    broken.create("pod4", "lightweight", gpu_id=None, template=None)
except provision_mod.ProvisionError:
    check(True, "a failing create raises ProvisionError")
else:
    check(False, "a failing create raises ProvisionError")
check(db.get_instance("pod4") is None, "no row is left behind")
check(db.list_reserved_vmids() == set(), "no vmid reservation is left behind")

# -- the guest CLI is version-stamped and refreshed when it lags ------------
from mvm import agent as agent_mod  # noqa: E402

check(agent_mod.VERSION_PATH == "/usr/local/lib/mvm/VERSION",
      "the installed CLI carries a version marker")


class CliPve(StubPve):
    """A guest whose /usr/local/lib/mvm/VERSION we control."""

    def __init__(self, version=""):
        super().__init__()
        self.version = version
        self.installed = 0

    def status(self, node, vmid):
        return "running"

    linked = True

    def run(self, argv, timeout=30, check=True, input_text=None, env=None):
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        out = R()
        script = argv[-1] if argv and isinstance(argv[-1], str) else ""
        if "VERSION" in script:
            if self.version:
                out.stdout = self.version + "\n"
            if self.linked:
                out.stdout += "LINKED\n"
            return out
        return out


from mvm import __version__ as PKG_VERSION  # noqa: E402

current = CliPve(PKG_VERSION)
check(agent_mod.ensure_cli(cfg, "pod1", db=db, pve=current) is None,
      "a guest on the same version is left alone")

stale = CliPve("0.5.0")
installs = []
real_install = agent_mod.install_cli


def fake_install(cfg_, instance, *, db=None, pve=None):
    installs.append(instance)
    return {"instance": instance, "cli": "/usr/local/bin/mvm",
            "config": "/etc/mvm/config.yaml", "api_url": "http://bridge:8787",
            "version": PKG_VERSION}


agent_mod.install_cli = fake_install
try:
    result = agent_mod.ensure_cli(cfg, "pod1", db=db, pve=stale)
finally:
    agent_mod.install_cli = real_install
check(result is not None and result.get("was") == "0.5.0",
      "an older guest CLI is reported as stale")
check(installs == ["pod1"], "and gets the new one")
check(result.get("version") == PKG_VERSION, "the result names the new version")

missing = CliPve("")
check(agent_mod.guest_cli_version(cfg, "pod1", db=db, pve=missing) == "",
      "a guest without a marker reads as unknown")

unlinked = CliPve(PKG_VERSION)
unlinked.linked = False
installs.clear()
agent_mod.install_cli = fake_install
try:
    result = agent_mod.ensure_cli(cfg, "pod1", db=db, pve=unlinked)
finally:
    agent_mod.install_cli = real_install
check(result is not None and installs == ["pod1"],
      "a guest whose CLI is not on PATH is refreshed even on the right version")

# -- the CLI/API layer reaches the same code ---------------------------------
from mvm import api as api_mod  # noqa: E402

api_cfg = dict(cfg, token_file=os.path.join(tmp, "token"),
               db_path=cfg["db_path"])
api = api_mod.Api(api_cfg)
check(hasattr(api, "instance_create"), "the API still routes instance creation")
for name in ("reserve_vmid", "release_vmid", "list_reserved_vmids",
             "clear_stale_reservations", "insert_instance", "get_instance"):
    check(hasattr(db, name), f"Database.{name} exists")

print(f"\nall {CHECKS} checks passed")
PY

#!/bin/sh
# Smoke test for VRAM reservations and per-instance VRAM usage (no Proxmox,
# no GPU, no root): sizes, the lease capacity check, the create/start/mem paths
# with a stubbed Proxmox, and the nvidia-smi / amdgpu fdinfo parsers against a
# fake /proc and /sys.
#
#   ./tests/gpu_mem_smoke.sh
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
from mvm import provision as provision_mod  # noqa: E402
from mvm.config import ConfigError, load_config  # noqa: E402
from mvm.db import Database  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


def refuses(fn, what, errors=(gpu_mod.GpuError, ConfigError,
                              provision_mod.ProvisionError)):
    try:
        fn()
    except errors as exc:
        check(True, f"{what} ({str(exc)[:60]})")
    else:
        check(False, what)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


tmp = tempfile.mkdtemp(prefix="mvm-gpumem-")

# -- sizes -------------------------------------------------------------------
check(gpu_mod.parse_mem("6G") == 6144, "6G is 6144 MiB")
check(gpu_mod.parse_mem("6GiB") == 6144, "6GiB is 6144 MiB")
check(gpu_mod.parse_mem("1536M") == 1536, "1536M is 1536 MiB")
check(gpu_mod.parse_mem("2048") == 2048, "a bare number is MiB")
check(gpu_mod.parse_mem(4096) == 4096, "an int is MiB")
check(gpu_mod.parse_mem("0.5g") == 512, "fractions and lowercase units work")
check(gpu_mod.parse_mem(None) == 0 and gpu_mod.parse_mem("0") == 0
      and gpu_mod.parse_mem("none") == 0, "None / 0 / none mean no reservation")
refuses(lambda: gpu_mod.parse_mem("lots"), "garbage is refused")
refuses(lambda: gpu_mod.parse_mem(-1), "a negative size is refused")
refuses(lambda: gpu_mod.parse_mem(True), "a boolean is refused")
check(gpu_mod.format_mem(6144) == "6G" and gpu_mod.format_mem(1536) == "1.5G"
      and gpu_mod.format_mem(512) == "512M" and gpu_mod.format_mem(None) == "-",
      "format_mem renders compactly")

# -- an older database gains the columns -------------------------------------
old_path = os.path.join(tmp, "old.db")
raw = sqlite3.connect(old_path)
raw.executescript("""
CREATE TABLE gpu_leases (gpu_id TEXT NOT NULL, instance TEXT NOT NULL,
    mode TEXT NOT NULL, acquired_at TEXT NOT NULL, PRIMARY KEY (gpu_id, instance));
INSERT INTO gpu_leases VALUES ('n:g', 'a', 'shared', 'x');
""")
raw.commit()
raw.close()
old = Database.open(old_path)
check(old.list_leases()[0]["mem_mb"] == 0, "old lease rows read as unreserved")
cols = {row["name"] for row in old.conn.execute("PRAGMA table_info(instances)")}
check("gpu_mem_mb" in cols, "instances gains gpu_mem_mb")
old.close()

# -- the capacity check ------------------------------------------------------
db = Database.open(os.path.join(tmp, "leases.db"))
G = "node1:nvidia-gpu0"


def fit(instance, mem, mode="shared", cap=16384, require=False):
    return lambda holders: gpu_mod.check_reservation(
        G, holders, instance, mode, mem, cap, require)


db.acquire_lease(G, "a", "shared", mem_mb=8192, validate=fit("a", 8192))
db.acquire_lease(G, "b", "shared", mem_mb=6144, validate=fit("b", 6144))
refuses(lambda: db.acquire_lease(G, "c", "shared", mem_mb=4096,
                                 validate=fit("c", 4096)),
        "a reservation that overcommits the GPU is refused")
check(not db.has_lease(G, "c"), "the refused lease left no row")
db.acquire_lease(G, "c", "shared", mem_mb=2048, validate=fit("c", 2048))
check(sum(r["mem_mb"] for r in db.list_leases(G)) == 16384,
      "reservations may fill the GPU exactly")
db.acquire_lease(G, "d", "shared", mem_mb=0, validate=fit("d", 0))
check(db.has_lease(G, "d"), "an unreserved shared lease is not counted")
refuses(lambda: db.acquire_lease(G, "e", "shared", mem_mb=0,
                                 validate=fit("e", 0, require=True)),
        "require_reservation refuses an unreserved shared lease")
db.acquire_lease(G, "a", "shared", mem_mb=4096, validate=fit("a", 4096))
check(db.get_instance_lease(G, "a")["mem_mb"] == 4096,
      "shrinking a holder's own reservation fits (it is not counted twice)")
db.set_lease_mode(G, "a", "shared")
check(db.get_instance_lease(G, "a")["mem_mb"] == 4096,
      "a mode refresh keeps the reservation")
db.acquire_lease(G, "z", "shared", mem_mb=99999,
                 validate=fit("z", 99999, cap=None))
check(db.has_lease(G, "z"), "an unknown capacity records without checking")
db.close()

# -- parsers -----------------------------------------------------------------
proc = os.path.join(tmp, "proc")
write(f"{proc}/101/cgroup", "0::/lxc/358/ns/system.slice/comfyui.service\n")
write(f"{proc}/102/cgroup", "0::/lxc.payload.360/init.scope\n")
write(f"{proc}/103/cgroup", "0::/system.slice/ollama.service\n")
write(f"{proc}/104/cgroup", "0::/lxc/999/ns/user.slice\n")
check(gpu_mod.vmid_of_pid(101, proc) == 358, "a PVE /lxc/<vmid>/ cgroup maps to the vmid")
check(gpu_mod.vmid_of_pid(102, proc) == 360, "an lxc.payload.<vmid> cgroup maps too")
check(gpu_mod.vmid_of_pid(103, proc) is None, "a host process has no vmid")
check(gpu_mod.vmid_of_pid(4242, proc) is None, "a vanished pid has no vmid")

write(f"{proc}/driver/nvidia/gpus/0000:63:00.0/information",
      "Model: \t\t NVIDIA X\nGPU UUID: \t GPU-aaa\nDevice Minor: \t 0\n")
write(f"{proc}/driver/nvidia/gpus/0000:64:00.0/information",
      "Model: \t\t NVIDIA Y\nGPU UUID: \t GPU-bbb\nDevice Minor: \t 1\n")
check(gpu_mod.nvidia_minor_uuids(proc) == {0: "GPU-aaa", 1: "GPU-bbb"},
      "device minors map to board UUIDs")

SMI_GPUS = "GPU-aaa, 16311, 5801, 7\nGPU-bbb, 8192, 100, 0\n"
SMI_APPS = ("101, GPU-aaa, 5658\n103, GPU-aaa, 128\n104, GPU-aaa, 15\n"
            "102, GPU-bbb, 90\n")


def runner(argv, timeout):
    return SMI_GPUS if any("query-gpu" in a for a in argv) else SMI_APPS


dev = gpu_mod.Device(path="/dev/nvidia0", kind="c", major=195, minor=0,
                     host_mode=0o666, mode="0666")
ctl = gpu_mod.Device(path="/dev/nvidiactl", kind="c", major=195, minor=255,
                     host_mode=0o666, mode="0666")
nv = gpu_mod.GpuInventory(id="nvidia-gpu0", vendor="nvidia", model="X",
                          devices=[dev, ctl], node="node1")
usage = gpu_mod._nvidia_usage(nv, {}, 5, runner, proc)
check(usage["total_mb"] == 16311 and usage["used_mb"] == 5801,
      "only the board behind /dev/nvidia0 counts (not GPU-bbb)")
check(sorted((p["pid"], p["vmid"], p["used_mb"]) for p in usage["processes"])
      == [(101, 358, 5658), (103, None, 128), (104, 999, 15)],
      "per-process memory carries the container vmid")

cfg = load_config(os.path.join(REPO, "config.example.yaml"))
owners = {("node1", 358): "image", ("node1", 357): "vidgen"}
holders = [
    {"gpu_id": G, "instance": "image", "mode": "shared", "mem_mb": 4096},
    {"gpu_id": G, "instance": "vidgen", "mode": "shared", "mem_mb": 8192},
    {"gpu_id": G, "instance": "audio", "mode": "shared", "mem_mb": 0},
]
real_usage = gpu_mod.usage
gpu_mod.usage = lambda cfg, gpu, **kw: dict(usage)
summary = gpu_mod.memory_summary(cfg, nv, holders, owners)
status = {row["instance"]: (row["status"], row["used_mb"]) for row in holders}
check(status["image"] == ("over", 5658), "an instance above its reservation is 'over'")
check(status["vidgen"] == ("ok", 0), "a measured instance with no process uses 0")
check(status["audio"] == ("unreserved", 0), "a shared lease without mem is 'unreserved'")
check(summary["capacity_mb"] == 16311 and summary["capacity_source"] == "detected",
      "capacity comes from the measurement")
check(summary["reserved_mb"] == 12288 and summary["reservable_mb"] == 16311 - 12288,
      "reserved / reservable add up")
check(summary["usage"]["host_mb"] == 128 and summary["usage"]["unmanaged_mb"] == 15,
      "host and non-mvm container use is reported separately")
excl = gpu_mod.memory_summary(
    cfg, nv, [{"gpu_id": G, "instance": "image", "mode": "exclusive", "mem_mb": 6144}],
    owners)
check(excl["reservable_mb"] == 0 and excl["reserved_mb"] == 0,
      "an exclusive lease leaves nothing to reserve")
cfg_vram = load_config(os.path.join(REPO, "config.example.yaml"))
cfg_vram["gpu"]["vendors"]["nvidia"]["vram"] = "12G"
check(gpu_mod.capacity(cfg_vram, nv, usage) == (12288, "config"),
      "gpu.vendors.<vendor>.vram overrides the measured size")
partial = dict(usage, per_process=False)
gpu_mod.usage = lambda cfg, gpu, **kw: dict(partial)
rows = [dict(row) for row in holders]
gpu_mod.memory_summary(cfg, nv, rows, owners)
check(all(row["used_mb"] is None for row in rows),
      "without readable per-process data used is unknown, not 0")
gpu_mod.usage = real_usage

text = ("pos:\t0\nflags:\t02100002\ndrm-driver:\tamdgpu\n"
        "drm-pdev:\t0000:c6:00.0\ndrm-client-id:\t42\n"
        "drm-memory-vram:\t102400 KiB\ndrm-memory-gtt:\t2048000 KiB\n")
info = gpu_mod.parse_drm_fdinfo(text)
check(info["pdev"] == "0000:c6:00.0" and info["client"] == 42
      and info["regions"] == {"vram": 100, "gtt": 2000},
      "amdgpu fdinfo parses pdev, client and regions")

# fake amdgpu: sysfs + two processes in one container sharing a DRM client
sysfs = os.path.join(tmp, "sys")
pci = f"{sysfs}/bus/pci/devices/0000:c6:00.0"
for key, value in (("mem_info_vram_total", 512 << 20), ("mem_info_vram_used", 160 << 20),
                   ("mem_info_gtt_total", 8 << 30), ("mem_info_gtt_used", 2 << 30),
                   ("gpu_busy_percent", 3)):
    write(f"{pci}/{key}", f"{value}\n")
os.makedirs(f"{sysfs}/class/drm/card2", exist_ok=True)
os.symlink(pci, f"{sysfs}/class/drm/card2/device")
amd_proc = os.path.join(tmp, "proc-amd")
for pid in ("201", "202"):
    write(f"{amd_proc}/{pid}/cgroup", "0::/lxc/362/ns/system.slice/audio.service\n")
    write(f"{amd_proc}/{pid}/fdinfo/5", text)
write(f"{amd_proc}/203/cgroup", "0::/lxc/362/ns/x\n")
write(f"{amd_proc}/203/fdinfo/3", text.replace("client-id:\t42", "client-id:\t43"))
card = gpu_mod.Device(path="/dev/dri/card2", kind="c", major=226, minor=2,
                      host_mode=0o666, mode="0666")
amd = gpu_mod.GpuInventory(id="amd-igpu0", vendor="amd", model="APU",
                           devices=[card], node="node1")
amd_usage = gpu_mod._amd_usage(amd, {"memory": "unified"}, amd_proc, sysfs)
check(amd_usage["total_mb"] == 512 + 8192 and amd_usage["used_mb"] == 160 + 2048,
      "unified memory counts VRAM + GTT")
check(sum(p["used_mb"] for p in amd_usage["processes"]) == 2 * 2100,
      "a DRM client shared by two processes is counted once")
check({p["vmid"] for p in amd_usage["processes"]} == {362},
      "amdgpu processes carry their container vmid")
vram_only = gpu_mod._amd_usage(amd, {"memory": "vram"}, amd_proc, sysfs)
check(vram_only["total_mb"] == 512 and
      sum(p["used_mb"] for p in vram_only["processes"]) == 200,
      "memory: vram counts the dedicated pool only")
check(gpu_mod.usage({"gpu": {"usage": False, "vendors": {"amd": {}}}}, amd) is None,
      "gpu.usage: false turns the probe off")

# -- provisioner: create / start / mem with a stubbed Proxmox -----------------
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


class StubPve:
    local_node = "node1"

    def __init__(self, *a, **kw):
        self.created = []
        self.running = set()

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
            return {"vmid": int(vmid), "node": node, "status": self.status(node, vmid),
                    "name": f"pod{int(vmid)}", "type": "lxc"}
        return None

    def create(self, node, vmid, template, options):
        self.created.append(int(vmid))

    def start(self, node, vmid):
        self.running.add(int(vmid))

    def stop(self, node, vmid, force=False):
        self.running.discard(int(vmid))

    def config(self, node, vmid):
        return {}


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

plan = prov.create("llm1", "gpu", gpu_mode="shared", gpu_mem="10G", dry_run=True)
check(plan["gpu_mem_mb"] == 10240 and plan["gpu_capacity_mb"] == 16384,
      "a dry run shows the reservation and the capacity")
prov.create("llm1", "gpu", gpu_mode="shared", gpu_mem="10G")
check(db.get_instance("llm1")["gpu_mem_mb"] == 10240, "the instance row keeps gpu_mem_mb")
check(db.get_instance_lease(L, "llm1")["mem_mb"] == 10240, "the lease carries mem_mb")
refuses(lambda: prov.create("llm2", "gpu", gpu_mode="shared", gpu_mem="8G"),
        "a create that overcommits the GPU is refused before pct runs")
check(db.get_instance("llm2") is None and len(pve.created) == 1,
      "the refused create left nothing behind")
plan = prov.create("cast1", "gpu", gpu_mode="shared", dry_run=True)
check(any("without a VRAM reservation" in w for w in plan["warnings"]),
      "an unreserved shared create warns")
refuses(lambda: prov.create("cpu1", "lightweight", gpu_mem="2G", dry_run=True),
        "--gpu-mem without a GPU is refused")

# --no-start on a shared GPU must not drop the other holders' leases
prov.create("idle1", "gpu", gpu_mode="shared", gpu_mem="2G", start=False)
check(db.has_lease(L, "llm1"), "--no-start releases only its own lease (llm1 kept)")
check(not db.has_lease(L, "idle1"), "the not-started instance holds no lease")
check(db.get_instance("idle1")["gpu_mem_mb"] == 2048,
      "the stopped instance remembers its reservation")

prov.create("llm2", "gpu", gpu_mode="shared", gpu_mem="5G")
refuses(lambda: prov.start("idle1"),
        "starting into a full GPU is refused (10G + 5G + 2G > 16G)")
check(not db.has_lease(L, "idle1"), "the refused start took no lease")
refuses(lambda: prov.set_gpu_mem("llm2", "7G"),
        "growing a running reservation past capacity is refused")
check(db.get_instance("llm2")["gpu_mem_mb"] == 5120, "the refused change kept 5G")
result = prov.set_gpu_mem("llm2", "4G")
check(result["leased"] and db.get_instance_lease(L, "llm2")["mem_mb"] == 4096,
      "shrinking a running reservation updates the lease")
prov.start("idle1")
check(db.get_instance_lease(L, "idle1")["mem_mb"] == 2048,
      "start re-takes the lease with the remembered reservation")
prov.stop("idle1")
result = prov.set_gpu_mem("idle1", "1G")
check(not result["leased"] and db.get_instance("idle1")["gpu_mem_mb"] == 1024,
      "a stopped instance's reservation applies at its next start")
refuses(lambda: prov.set_gpu_mem("llm1", "lots"), "a bad size is refused")

cfg["gpu"]["require_reservation"] = True
refuses(lambda: prov.create("cast2", "gpu", gpu_mode="shared", dry_run=True),
        "require_reservation refuses an unreserved shared create")
cfg["gpu"]["require_reservation"] = False

data = prov.gpus(measure=False)
entry = data["gpus"][0]
check(entry["capacity_mb"] == 16384 and entry["reserved_mb"] == 10240 + 4096,
      "gpus() reports capacity and the sum of live reservations")
check(entry["usage"] is None, "gpus(measure=False) skips the probe")

# A failed start must only roll back a lease that start itself took.
from mvm.pve import PveError  # noqa: E402

real_start = pve.start


def refuse_start(node, vmid):
    raise PveError("CT already running")


pve.start = refuse_start
refuses(lambda: prov.start("llm1"), "pct refusing a start is an error",
        errors=(provision_mod.ProvisionError,))
check(db.has_lease(L, "llm1"),
      "a failed start on a running instance keeps the lease it already held")
pve.reboot = lambda node, vmid: (_ for _ in ()).throw(PveError("reboot failed"))
refuses(lambda: prov.restart("idle1"), "a failed restart is an error",
        errors=(provision_mod.ProvisionError,))
check(not db.has_lease(L, "idle1"),
      "a failed restart of a stopped instance gives the lease back")
refuses(lambda: prov.create("late1", "gpu", gpu_mode="shared", gpu_mem="1G"),
        "a create whose start fails is an error",
        errors=(provision_mod.ProvisionError,))
check(db.get_instance("late1") is not None and not db.has_lease(L, "late1"),
      "a created-but-not-started instance does not keep the GPU lease")
pve.start = real_start

print(f"\n{CHECKS} checks passed")
PY

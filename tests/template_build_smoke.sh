#!/bin/sh
# Server-side template build: additive routes, strict names, no orphans on
# failure, and one build at a time.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import contextlib
import io
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm.api import Api, Router               # noqa: E402
from mvm.cli import build_parser             # noqa: E402
from mvm.templates import TemplateError, Templates  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


# --- additive routes and CLI surface --------------------------------------
api = Api.__new__(Api)
api.router = Router()
api._register_routes()
check(api.router.match("GET", "/v1/templates") is not None,
      "GET /v1/templates exists")
check(api.router.match("POST", "/v1/templates/build") is not None,
      "POST /v1/templates/build exists")
check(api.router.match("DELETE", "/v1/templates/build") is None,
      "there is no DELETE route")

parser = build_parser()
for argv in (["template", "ls"],
             ["template", "build", "--builtin", "desktop-light"]):
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            parser.parse_args(argv)
        except SystemExit:
            parsed = False
        else:
            parsed = True
    check(parsed, f"CLI accepts: mvm {' '.join(argv)}")


tmp = Path(tempfile.mkdtemp(prefix="mvm-template-"))
builtin = tmp / "builtin"
for name in ("desktop-light", "browser"):
    d = builtin / name
    d.mkdir(parents=True)
    (d / "provision.sh").write_text("#!/bin/sh\n")
    (d / "cleanup.sh").write_text("#!/bin/sh\n")
cfg = {"template": "local:vztmpl/mvm-base.tar.zst",
       "storage": {"rootfs": "local-lvm"},
       "network": {"bridge": "vmbr0"},
       "vmid_pool": {"start": 360, "end": 379},
       "template_cache_dir": str(tmp / "cache"),
       "builtin_templates_dir": str(builtin)}
(tmp / "cache").mkdir()


class StubDb:
    def __init__(self, instances=()):
        self.next_vmid = 360
        self.reserved = {}
        self.instances = set(int(v) for v in instances)

    def list_instances(self):
        return [{"vmid": v} for v in sorted(self.instances)]

    def list_reserved_vmids(self):
        return set(self.reserved)

    def reserve_vmid(self, vmid, name):
        if vmid in self.reserved:
            return False
        self.reserved[int(vmid)] = name
        return True

    def release_vmid(self, vmid):
        self.reserved.pop(int(vmid), None)


class StubPve:
    local_node = "node1"

    def __init__(self, *, fail_provision=False, delay=0.0, guests=()):
        self.guests = set(int(v) for v in guests)
        self.created = []
        self.destroyed = []
        self.calls = []
        self.fail_provision = fail_provision
        self.delay = delay
        self.live = set()
        self.running = set()
        self.active = 0
        self.max_active = 0

    def cluster_guests(self):
        return [{"vmid": v} for v in sorted(self.guests)]

    def create(self, node, vmid, template, options):
        self.created.append(int(vmid))
        self.live.add(int(vmid))
        return "created"

    def status(self, node, vmid):
        return "running" if int(vmid) in self.running else "stopped"

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        if len(argv) > 1 and argv[1] == "push":
            vmid = int(argv[2])
            if vmid not in self.running:
                raise RuntimeError(
                    f"can only push files to a running CT (vmid {vmid} is stopped)")
        if len(argv) > 1 and argv[1] == "clone":
            vmid = int(argv[3])
            self.live.add(vmid)
        if len(argv) > 1 and argv[1] == "pull":
            Path(argv[4]).write_bytes(b"archive")
        return type("P", (), {"stdout": ""})()

    def exec(self, node, vmid, command, **kwargs):
        self.calls.append(list(command))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if "getent hosts deb.debian.org" in " ".join(command):
                return {"success": True, "stdout": "", "stderr": "", "returncode": 0}
            if self.fail_provision and "provision.sh" in " ".join(command):
                raise RuntimeError("provision failed")
            return {"success": True, "stdout": "", "stderr": "", "returncode": 0}
        finally:
            self.active -= 1

    def start(self, node, vmid):
        self.running.add(int(vmid))
        return "started"

    def destroy(self, node, vmid, **kwargs):
        self.destroyed.append(int(vmid))
        self.live.discard(int(vmid))
        return "destroyed"


# --- (a) strict name -------------------------------------------------------
db, pve = StubDb(), StubPve()
mgr = Templates(cfg, db, pve)
try:
    mgr.build("../escape.tar.zst", "desktop-light")
except TemplateError as exc:
    check(exc.status == 400, f"invalid name refused: {exc}")
else:
    check(False, "traversal name must be refused")
check(not pve.created and not pve.calls, "no pct command ran for a bad name")

# --- (a2) the bake guest is started before anything is pushed --------
db, pve = StubDb(), StubPve()
Templates(cfg, db, pve).build("mvm-desktop-light.tar.zst", "desktop-light")
check(all(int(v) in pve.running for v in pve.created),
      f"every created guest was started: running={sorted(pve.running)}")
pushes = [c for c in pve.calls if len(c) > 1 and c[1] == "push"]
check(bool(pushes), "provision files were pushed after the start")

# --- (b) provision failure leaves no orphan -------------------------------
db, pve = StubDb(), StubPve(fail_provision=True)
try:
    Templates(cfg, db, pve).build("mvm-desktop-light.tar.zst", "desktop-light")
except RuntimeError as exc:
    check("provision failed" in str(exc), f"failure reaches caller: {exc}")
else:
    check(False, "failed provision must abort the build")
check(not pve.live, f"no container is left behind: {pve.live}")
check(bool(pve.destroyed), f"the bake container was destroyed: {pve.destroyed}")
check(not db.reserved, "reserved VMIDs were released")

# --- (c) concurrent builds are serialized ---------------------------------
db, pve = StubDb(), StubPve(delay=0.05)
errors = []


def run_build():
    try:
        Templates(cfg, db, pve).build("mvm-browser.tar.zst", "browser")
    except Exception as exc:  # noqa: BLE001 - reported below
        errors.append(exc)


threads = [threading.Thread(target=run_build) for _ in range(2)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
check(not errors, f"both builds completed: {errors}")
check(pve.max_active == 1, f"builds were serialized (max_active={pve.max_active})")
# --- (d) VMIDs used by instances or Proxmox guests are skipped -----------
db, pve = StubDb(instances=[360]), StubPve(guests=[361])
chosen = Templates(cfg, db, pve)._reserve("probe")
check(chosen == 362, f"_reserve skips a DB instance and a live guest: {chosen}")
db.release_vmid(chosen)

db, pve = StubDb(instances=[360]), StubPve(guests=[361])
result = Templates(cfg, db, pve).build("mvm-used.tar.zst", "desktop-light")
check((result["bake_vmid"], result["clone_vmid"]) == (362, 363),
      f"build allocates only free VMIDs: {result['bake_vmid']},"
      f" {result['clone_vmid']}")
check(not db.reserved, "build leaves no VMID reservation behind")

class FailCreatePve(StubPve):
    def create(self, node, vmid, template, options):
        raise RuntimeError("pct create failed")

db = StubDb(instances=[360])
try:
    Templates(cfg, db, FailCreatePve()).build("mvm-fail.tar.zst", "browser")
except RuntimeError as exc:
    check("pct create failed" in str(exc), f"create failure reaches caller: {exc}")
else:
    check(False, "create failure must abort the build")
check(not db.reserved, "a failed create releases its VMID reservation")

print(f"\n{CHECKS} checks passed")
PY

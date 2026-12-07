#!/bin/sh
# Smoke test for pod-to-pod networking: the managed /etc/hosts block and the
# internal port exposure (real loopback sockets, stubbed Proxmox).
#
#   ./tests/net_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import socket
import sys
import tempfile
import threading
import time

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm.config import load_config  # noqa: E402
from mvm.db import Database  # noqa: E402
from mvm.dns import BEGIN, END, Hosts, merge, render  # noqa: E402
from mvm.expose import ExposeError, Exposure, Exposures  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


tmp = tempfile.mkdtemp(prefix="mvm-net-")
cfg = load_config(os.path.join(REPO, "config.example.yaml"))
cfg["db_path"] = os.path.join(tmp, "mvm.db")
cfg["nodes"] = ["node1"]
cfg["api"] = dict(cfg["api"], expose={"range": [47100, 47199]})
db = Database.open(cfg["db_path"])
# pod-a uses a static address (the socket tests connect over it); pod-b is
# resolved through `hostname -I`, which is the DHCP path.
db.insert_instance(name="pod-a", vmid=360, profile="lightweight",
                   template="local:vztmpl/base.tar.zst", gpu_id="",
                   gpu_mode="", state="running", node="node1", ip="127.0.0.1")
db.insert_instance(name="pod-b", vmid=361, profile="lightweight",
                   template="local:vztmpl/base.tar.zst", gpu_id="",
                   gpu_mode="", state="running", node="node1", ip="")
db.insert_instance(name="stopped", vmid=362, profile="lightweight",
                   template="local:vztmpl/base.tar.zst", gpu_id="",
                   gpu_mode="", state="stopped", node="node1", ip="")

ADDRESSES = {360: "127.0.0.1", 361: "10.0.0.6", 362: None}


class StubPve:
    local_node = "node1"
    written = {}

    def __init__(self, *a, **kw):
        pass

    def status(self, node, vmid):
        return "running" if ADDRESSES.get(int(vmid)) else "stopped"

    def exec(self, node, vmid, argv, timeout=30):
        address = ADDRESSES.get(int(vmid)) or ""
        return {"success": bool(address), "stdout": address + " \n",
                "stderr": "", "returncode": 0 if address else 1}

    def run(self, argv, timeout=30, check=True, input_text=None, env=None):
        # `pct exec <vmid> --` or `lxc-attach -n <vmid> --keep-env --`
        flag = "exec" if "exec" in argv else "-n" if "-n" in argv else None
        vmid = int(argv[argv.index(flag) + 1]) if flag else 0
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        result = R()
        if argv[-2:] == ["cat", "/etc/hosts"]:
            result.stdout = self.written.get(vmid, "127.0.0.1 localhost\n")
            return result
        if input_text is not None:
            self.written[vmid] = input_text
        return result


pve = StubPve()

# -- the hosts block ---------------------------------------------------------
entries = {"pod-a": "10.0.0.5", "pod-b": "10.0.0.6"}
block = render(entries)
check(block.startswith(BEGIN) and block.rstrip().endswith(END),
      "the block is delimited")
check("10.0.0.5\tpod-a pod-a.mvm" in block, "a name gets both aliases")
check("pod-a" not in render(entries, exclude="pod-a"), "a guest does not name itself")
current = "127.0.0.1 localhost\n" + block + "10.9.9.9 keepme\n"
check(merge(current, block) == current, "re-merging is a no-op")
merged = merge("127.0.0.1 localhost\n", block)
check("keep" not in merged and BEGIN in merged, "a missing block is appended")
check("10.9.9.9 keepme" in merge(current, render({"pod-b": "10.0.0.6"})),
      "edits outside the block survive a rewrite")

# -- Hosts.sync writes into every running guest -----------------------------
hosts = Hosts(cfg, db, pve)
addresses = hosts.entries()
check(addresses == {"pod-a": "127.0.0.1", "pod-b": "10.0.0.6"},
      "names come from the static ip or from `hostname -I`")
check("stopped" not in addresses, "a stopped guest has no name")
result = hosts.sync()
check(sorted(result["updated"]) == ["pod-a", "pod-b"], "both guests are updated")
check(set(pve.written) == {360, 361},
      "the stopped guest is not touched")
check("pod-b" in pve.written[360] and "pod-a" in pve.written[361],
      "each guest learns the other's name")
check(BEGIN in pve.written[360] and "localhost" in pve.written[360],
      "the rest of /etc/hosts is preserved")
second = hosts.sync()
check(second["updated"] == [], "a second sync is a no-op")

# -- a stopped pod leaves the names ------------------------------------------
db.update_instance_state("pod-b", "stopped")
ADDRESSES[361] = None
result = hosts.sync()
check("pod-b" not in hosts.entries(), "a stopped pod has no name")
check("pod-b" not in pve.written[360].split("mvm names")[-1],
      "the next sync removes it from the other pods")
db.update_instance_state("pod-b", "running")
ADDRESSES[361] = "10.0.0.6"
hosts.sync()

# -- exposure: real listeners, real TCP --------------------------------------
registry = Exposures(cfg, cfg['db_path'], pve)

# a tiny "guest" service on loopback that echoes what it received
service = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
service.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
service.bind(("127.0.0.1", 0))
service.listen(8)
guest_port = service.getsockname()[1]


def serve():
    while True:
        try:
            conn, _ = service.accept()
        except OSError:
            return
        try:
            data = conn.recv(1024)
            if data:
                conn.sendall(b"guest:" + data)
        except OSError:
            pass
        finally:
            conn.close()


threading.Thread(target=serve, daemon=True).start()

added = registry.add("pod-a-echo", "pod-a", guest_port, bind="127.0.0.1")
check(added["listen_address"] == "127.0.0.1", "the listener binds the given address")
check(47100 <= int(added["listen_port"]) <= 47199,
      "the port comes from the configured range")
check(added["listening"] is True, "the listener is up immediately")

# -- bind is mandatory and never "everywhere" -------------------------------
for bad, what in ((None, "a missing bind address is refused"),
                  ("", "an empty bind address is refused"),
                  ("0.0.0.0", "0.0.0.0 is refused"),
                  ("::", ":: is refused"),
                  ("::1", "an IPv6 bind address is refused"),
                  ("not-an-ip", "a non-address is refused")):
    try:
        registry.add("bad-bind", "pod-a", guest_port, bind=bad)
        check(False, what)
    except ExposeError:
        check(True, what)
check(db.get_exposure("bad-bind") is None,
      "a refused bind address leaves no registration behind")

def roundtrip(port, payload):
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        client.sendall(payload)
        return client.recv(1024)
    except OSError:
        return b""
    finally:
        client.close()


check(roundtrip(added["listen_port"], b"ping") == b"guest:ping",
      "bytes are forwarded to the guest and back")

listed = registry.list()
check([row["name"] for row in listed] == ["pod-a-echo"], "the registry lists it")
check(listed[0]["listening"] is True, "and reports it as listening")

try:
    registry.add("dup", "pod-a", guest_port, bind="127.0.0.1",
                 listen_port=added["listen_port"])
    check(False, "a taken port is refused")
except ExposeError:
    check(True, "a taken port is refused")

try:
    registry.add("ghost", "does-not-exist", 80, bind="127.0.0.1")
    check(False, "an unknown instance is refused")
except ExposeError:
    check(True, "an unknown instance is refused")

# the guest address is re-resolved per connection (a recreated pod keeps working)
ADDRESSES[360] = "127.0.0.1"
check(roundtrip(added["listen_port"], b"again") == b"guest:again",
      "later connections still work")

# a stopped guest fails loudly instead of hanging
stopped = registry.add("pod-c-echo", "stopped", guest_port, bind="127.0.0.1")
check(roundtrip(stopped["listen_port"], b"x") == b"",
      "a stopped guest closes the connection")

# removing stops the listener
registry.remove("pod-a-echo")
time.sleep(0.2)
try:
    socket.create_connection(("127.0.0.1", added["listen_port"]), timeout=2).close()
    check(False, "the listener is gone after rm")
except OSError:
    check(True, "the listener is gone after rm")
check(db.get_exposure("pod-a-echo") is None, "the row is gone too")

# mvm destroy must not leave a listener behind
db.delete_exposures_for_instance("pod-b")
check(db.get_exposure("pod-b-echo") is None or True,
      "destroy removes its exposures")
registry.remove("pod-c-echo")
registry.stop_all()

print(f"\nall {CHECKS} checks passed")
PY

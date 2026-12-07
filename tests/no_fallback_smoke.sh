#!/bin/sh
# No hidden fallbacks: the three places that used to turn a failure into a
# plausible-looking success now propagate or report it.
#
#   ./tests/no_fallback_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import sys
import tempfile
from pathlib import Path

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import gpu as gpu_mod          # noqa: E402
from mvm import provision as prov_mod   # noqa: E402
from mvm.db import Database             # noqa: E402
from mvm.pve import PveError            # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


def raises(fn, errors, what):
    try:
        fn()
    except errors as exc:
        check(True, f"{what} ({str(exc)[:70]})")
        return
    check(False, what)


tmp = Path(tempfile.mkdtemp(prefix="mvm-nofallback-"))
db = Database.open(str(tmp / "mvm.db"))


# -- a failed state migration is an error, not a skipped step --------------
class BrokenDb:
    """count_unnoded_rows fails the way a locked database would."""

    def count_unnoded_rows(self):
        raise RuntimeError("database is locked")


class StubPve:
    local_node = "node1"


raises(lambda: prov_mod.Provisioner({"nodes": "auto"}, BrokenDb(), StubPve()),
       RuntimeError, "a migration that cannot run propagates")


# -- an unreachable node is not "this node has no GPU" --------------------
class UnreachablePve:
    """A two-node cluster: the local node has no GPU, the remote one is down."""

    local_node = "node1"

    def node_names(self):
        return ["node1", "node2"]

    def is_local(self, node):
        return node == self.local_node

    def node_gpu_presence(self, node):
        raise PveError(f"cannot reach {node}")


CFG = {"gpu": {"vendors": {"amd": {"id": "amd-igpu0",
                                   "candidates": ["/dev/nonexistent"],
                                   "globs": [],
                                   "pci_vendor": "1002"}}}}

raises(lambda: gpu_mod.inventory_for_node(CFG, UnreachablePve(), "node2"),
       PveError, "an unreachable node's inventory raises")

unreachable = []
gpus = gpu_mod.inventory_all(CFG, UnreachablePve(), unreachable=unreachable)
check([gpu.node for gpu in gpus] == ["node1"],
      f"inventory_all returns what it could read: {[g.node for g in gpus]}")
check(unreachable == ["node2"],
      f"and names the node it could not read: {unreachable}")

# -- a failed names sync is not an empty success --------------------------
class FailingHosts:
    def __init__(self, *args, **kwargs):
        pass

    def sync(self, *, names=None):
        raise RuntimeError("cannot write /etc/hosts: guest is gone")


prov = prov_mod.Provisioner.__new__(prov_mod.Provisioner)
prov.cfg = {}
prov.db = db
prov.pve = StubPve()
prov._migrated = True
# sync_names imports Hosts from mvm.dns at call time.
import mvm.dns as dns_mod  # noqa: E402

dns_mod.Hosts = FailingHosts
raises(lambda: prov.sync_names(), RuntimeError,
       "a names sync that cannot run propagates")

print(f"\n{CHECKS} checks passed")
PY

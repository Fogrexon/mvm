#!/bin/sh
# Storage aliases must come from Proxmox's own definition (path/content),
# never from matching usage numbers.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import sys

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm.pve import Pve  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


LIST = [
    {"storage": "backup-a", "type": "dir", "content": "backup",
     "active": 1, "enabled": 1, "shared": 0,
     "total": 100, "used": 40, "avail": 60, "used_fraction": 0.4},
    {"storage": "backup-b", "type": "dir", "content": "backup",
     "active": 1, "enabled": 1, "shared": 0,
     "total": 100, "used": 40, "avail": 60, "used_fraction": 0.4},
    {"storage": "other", "type": "dir", "content": "images",
     "active": 0, "enabled": 0, "shared": 0,
     "total": 0, "used": 0, "avail": 0, "used_fraction": 0.0},
]
CONFIG = {
    "backup-a": {"type": "dir", "path": "/mnt/ssd/backups", "content": "backup"},
    "backup-b": {"type": "dir", "path": "/mnt/ssd/backups", "content": "backup"},
    "other": {"type": "dir", "path": "/mnt/other", "content": "images"},
}


class StubPve(Pve):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []

    def pvesh_get(self, path):
        self.calls.append(path)
        if path == "/nodes/node1/storage":
            return LIST
        name = path.rsplit("/", 1)[-1]
        return CONFIG.get(name)


pve = StubPve(local_node="node1", use_sudo=False, cache_ttl=0)
rows = pve.node_storage("node1")
by_name = {row["storage"]: row for row in rows}

check(len(rows) == 2, f"same path+content collapses to one row: {len(rows)} rows")
check(by_name["backup-a"].get("aliases") == ["backup-b"],
      f"the folded alias is recorded: {by_name['backup-a'].get('aliases')}")
check("aliases" not in by_name["other"],
      "a different path/content stays a separate row")
check(by_name["other"]["active"] is False and by_name["other"]["total"] == 0,
      "inactive/zero storage is kept with its flags")
check(by_name["backup-a"]["total"] == 100 and by_name["backup-a"]["used"] == 40,
      "existing numeric fields are unchanged")
check(any(f"/nodes/node1/storage/{name}" in path for name in CONFIG
          for path in pve.calls),
      "the decision used Proxmox storage configuration, not usage numbers")

check(all("path" in row for row in rows),
      f"every storage row carries its path from Proxmox config: {rows[:1]}")
check(by_name["backup-a"]["path"] == "/mnt/ssd/backups"
      and by_name["other"]["path"] == "/mnt/other",
      "distinct paths stay distinct even with identical usage numbers")

# A config lookup that fails must not merge rows on equal numbers alone.
class NoConfigPve(StubPve):
    def pvesh_get(self, path):
        if path == "/nodes/node1/storage":
            return LIST
        return None


rows = NoConfigPve(local_node="node1", use_sudo=False, cache_ttl=0).node_storage("node1")
check(len(rows) == 3, "without config evidence nothing is folded")
print(f"\n{CHECKS} checks passed")
PY

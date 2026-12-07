#!/bin/sh
# Outward surface: no `guests` listing, exec/enter/logs only for mvm instances,
# and reconcile prints only the count of unowned containers.
#
#   ./tests/managed_scope_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import cli as cli_mod          # noqa: E402
from mvm import provision as prov_mod   # noqa: E402
from mvm.api import Api                 # noqa: E402
from mvm.db import Database             # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


tmp = Path(tempfile.mkdtemp(prefix="mvm-scope-"))
cfg = {"token_file": str(tmp / "token"), "db_path": str(tmp / "mvm.db"),
       "api": {"socket": ""}}
api = Api(cfg)
patterns = {pattern.pattern for method, pattern, _ in api.router.routes}
check("^/v1/guests$" not in patterns, "GET /v1/guests is gone from the router")

parser = cli_mod.build_parser()
with contextlib.redirect_stderr(io.StringIO()):
    try:
        parser.parse_args(["guests"])
    except SystemExit:
        rejected = True
    else:
        rejected = False
check(rejected, "mvm guests is gone from the CLI parser")


class StubPve:
    local_node = "node1"


db = Database.open(cfg["db_path"])
prov = prov_mod.Provisioner(cfg, db, StubPve())
prov.resolve_guest = lambda reference: {  # type: ignore[method-assign]
    "kind": "infra", "node": "node1", "vmid": 900,
    "name": "mvm-base", "instance": None, "state": "stopped",
}
for label, call in (
    ("exec", lambda: prov.exec("900", ["hostname"])),
    ("enter", lambda: prov.enter("900")),
    ("logs", lambda: prov.logs("900")),
):
    try:
        call()
    except prov_mod.ProvisionError as exc:
        check("not an mvm instance" in str(exc),
              f"{label} refuses an unmanaged VMID: {exc}")
    else:
        check(False, f"{label} must refuse an unmanaged VMID")


class StubBackend:
    def reconcile(self, **kwargs):
        return {
            "local_node": "node1", "nodes": 1, "fix": False, "counts": {},
            "ignored": [{"vmid": 900, "name": "mvm-base", "node": "node1",
                         "status": "stopped", "classification": "unmanaged"}],
        }


cli_mod.get_backend = lambda cfg: StubBackend()
out = io.StringIO()
args = cli_mod.build_parser().parse_args(["reconcile"])
with contextlib.redirect_stdout(out):
    cli_mod.cmd_reconcile(cfg, args)
text = out.getvalue()
check("Unowned containers ignored: 1" in text and "mvm-base" not in text,
      "default reconcile text shows the count but no container names")

out = io.StringIO()
args = cli_mod.build_parser().parse_args(["-o", "json", "reconcile"])
with contextlib.redirect_stdout(out):
    cli_mod.cmd_reconcile(cfg, args)
payload = json.loads(out.getvalue())
check(len(payload.get("ignored", [])) == 1,
      "reconcile -o json still carries the ignored array")

print(f"\n{CHECKS} checks passed")
PY

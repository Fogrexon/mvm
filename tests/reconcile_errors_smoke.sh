#!/bin/sh
# `reconcile --fix` must not swallow a failed follow-up action. Errors are
# reported in `errors`, `ok` becomes false, and the CLI exits non-zero.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import contextlib
import io
import sys

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import api as api_mod      # noqa: E402
from mvm import cli as cli_mod      # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


class StubReconciler:
    def __init__(self, *args, **kwargs):
        pass

    def run(self, *, fix=False):
        return {"ok": True, "fix": fix, "counts": {}, "fixed": []}


class StubProvisioner:
    def __init__(self, *args, **kwargs):
        pass

    def sync_names(self):
        raise RuntimeError("names sync failed: DNS unreachable")

    def refresh_guest_cli(self):
        return {"updated": ["pod"]}


api_mod.Reconciler = StubReconciler
api_mod.Provisioner = StubProvisioner
api_mod.reconcile_remotes = lambda cfg, fix=False: {}
handler = api_mod.Api.__new__(api_mod.Api)
handler.cfg = {"api": {}}
status, report = handler.reconcile(db=None, pve=None, body={"fix": True})

check(status == 200, "the route still answers 200 with a structured report")
check(report.get("ok") is False, f"ok=false after a failed action: {report.get('ok')!r}")
errors = report.get("errors") or []
check(any("names sync failed" in str(item) for item in errors),
      f"the failure is in errors: {errors}")


class StubBackend:
    def reconcile(self, **kwargs):
        return report


cli_mod.get_backend = lambda cfg: StubBackend()
args = cli_mod.build_parser().parse_args(["reconcile"])
out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    rc = cli_mod.cmd_reconcile({"api": {}}, args)
check(rc != 0, f"CLI exits non-zero when ok=false (rc={rc})")
check("names sync failed" in out.getvalue() or "names sync failed" in err.getvalue(),
      "CLI text output names the failed action")
print(f"\n{CHECKS} checks passed")
PY

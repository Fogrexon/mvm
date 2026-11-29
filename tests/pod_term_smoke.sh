#!/bin/sh
# No user-facing "pod" terminology: `mvm pods` is gone and every help page
# speaks of instances (or "instance name or VMID" for exec/enter/logs).
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO"
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - <<'PY'
import re
import subprocess
import sys

BASE = [sys.executable, "-m", "mvm"]
CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


def run(*args):
    return subprocess.run(BASE + list(args), capture_output=True, text=True)


r = run("pods")
check(r.returncode != 0 and "invalid choice" in (r.stdout + r.stderr),
      f"mvm pods is invalid choice (rc={r.returncode})")

help_text = run("--help").stdout + run("--help").stderr
commands = re.findall(r"^    ([a-z][a-z-]*)", help_text, re.M)
texts = [help_text]
for command in commands:
    page = run(command, "--help")
    texts.append(page.stdout + page.stderr)
    block = page.stdout.split("positional arguments:", 1)
    if len(block) > 1:
        actions = re.findall(r"^    ([a-z][a-z-]*)", block[1].split("\n\n", 1)[0], re.M)
        for action in actions:
            sub = run(command, action, "--help")
            texts.append(sub.stdout + sub.stderr)

combined = "\n".join(texts)
offenders = sorted({line.strip() for line in combined.splitlines()
                    if "pod" in line.lower()})
check(not offenders, f"no 'pod' in any help page: {offenders[:6]}")
print(f"\n{CHECKS} checks passed")
PY

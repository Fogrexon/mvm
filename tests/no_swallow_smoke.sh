#!/bin/sh
# Guard against growing the fallback surface: AST-based ceilings in mvm/*.py.
# Lowering a count is welcome; lower the matching ceiling in this file too.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import ast
import re
import sys
from pathlib import Path

REPO = Path(sys.argv[1])
files = sorted((REPO / "mvm").glob("*.py"))
except_exception = 0
except_pass_only = 0
check_false = 0
for path in files:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    text = path.read_text(encoding="utf-8")
    except_exception += len(re.findall(r"except Exception\b", text))
    check_false += len(re.findall(r"check=False\b", text))
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                except_pass_only += 1

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


check(except_exception <= 20,
      f"except Exception: {except_exception} <= 20")
check(except_pass_only <= 35,
      f"except handlers whose body is only pass: {except_pass_only} <= 35")
check(check_false <= 5, f"check=False call sites: {check_false} <= 5")

doc = REPO / "docs/design-principles.md"
check(doc.exists(), "docs/design-principles.md exists")
text = doc.read_text(encoding="utf-8") if doc.exists() else ""
check("fallback" in text and "reconcile" in text,
      "design principles cover fallbacks and reconcile")
print(f"\n{CHECKS} checks passed")
PY

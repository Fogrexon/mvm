#!/bin/sh
# Smoke test for P1: an agent token may only choose templates granted on the
# token *and* allowed in api.spawn.allowed_templates.  No Proxmox needed.
#
#   ./tests/spawn_template_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import sys

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import tokens  # noqa: E402
from mvm.config import template_volid  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok {CHECKS:02d} - {what}")


class FakeDb:
    def __init__(self):
        self.rows = {}
        self.next_id = 1

    def get_instance(self, name):
        return {"name": str(name), "vmid": 100} if str(name) == "pod" else None

    def get_volume(self, name):
        return {"name": str(name)}

    def count_children(self, token_id):
        return 0

    def insert_token(self, **kw):
        token_id = self.next_id
        self.next_id += 1
        row = dict(kw, id=token_id, revoked=0)
        self.rows[token_id] = row
        return token_id

    def get_token(self, token_id):
        return self.rows.get(int(token_id))

    def record_op(self, *args, **kw):
        pass


DB = FakeDb()
DESKTOP = "local:vztmpl/mvm-desktop-light.tar.zst"
BROWSER = "local:vztmpl/mvm-browser.tar.zst"
CFG = {
    "instance_prefix": "mvm-",
    "storage": {"templates": "local"},
    "api": {"spawn": {"allowed_templates": [DESKTOP]}},
}
NO_CONFIG = {
    "instance_prefix": "mvm-",
    "storage": {"templates": "local"},
    "api": {"spawn": {"allowed_templates": []}},
}


def principal(grants="create", templates="", actions=None):
    return tokens.Principal(admin=False, token={
        "id": 7, "instance": "pod",
        "actions": actions if actions is not None else grants,
        "spawn_templates": templates,
    })


def create_body(template):
    return {"name": "pod-t1", "profile": "lightweight", "template": template}


def refuse(p, body, cfg=CFG):
    try:
        tokens.constrain_create(p, body, db=DB, cfg=cfg)
    except tokens.TokenError as exc:
        return exc
    return None


# (a) empty token keeps the 0.7.x wording
err = refuse(principal(), create_body(DESKTOP))
check(err is not None and err.status == 403
      and str(err) == "a spawn token cannot choose a template",
      "empty spawn_templates keeps the old 403 wording")

# empty config also keeps the old wording, even with a token grant
err = refuse(principal(templates=DESKTOP), create_body(DESKTOP), NO_CONFIG)
check(err is not None and str(err) == "a spawn token cannot choose a template",
      "empty api.spawn.allowed_templates keeps the old 403 wording")

# (b) token grant + config entry, with the token using the bare filename
body = create_body("mvm-desktop-light.tar.zst")
err = refuse(principal(templates="mvm-desktop-light.tar.zst"), body)
check(err is None and body["template"] == DESKTOP
      and template_volid(CFG, body["template"]) == DESKTOP,
      "allowed token + config match: create passes with the resolved volid")

# (c) a template outside the intersection is refused with a usable reason
err = refuse(principal(templates="mvm-desktop-light.tar.zst"),
             create_body("mvm-browser.tar.zst"))
check(err is not None and err.status == 403 and "not allowed" in str(err)
      and DESKTOP in str(err),
      f"template outside the intersection: 403 with allowed list ({err})")

# a config-only grant is not enough
err = refuse(principal(templates=BROWSER), create_body(DESKTOP))
check(err is not None and err.status == 403,
      "a template allowed only by config is still refused")

# (d) delegation cannot widen the parent's grant
parent = principal("create,tokens", DESKTOP)
wide = {"actions": "create", "spawn_templates": [DESKTOP, BROWSER]}
try:
    tokens.constrain_token_issue(parent, wide, db=DB, cfg=CFG)
except tokens.TokenError as exc:
    check(exc.status == 403 and "cannot grant template" in str(exc),
          f"child with a wider spawn_templates is refused ({exc})")
else:
    check(False, "a wider child grant must be refused")

narrow = {"actions": "create", "spawn_templates": ["mvm-desktop-light.tar.zst"]}
try:
    tokens.constrain_token_issue(parent, narrow, db=DB, cfg=CFG)
except tokens.TokenError as exc:
    check(False, f"an equal/subset grant must pass: {exc}")
else:
    check(True, "an equal resolved template can be delegated")

# issue/storage/whoami surface
row, _ = tokens.issue(DB, instance="pod", actions="create", max_children=2,
                      spawn_templates=[DESKTOP, "mvm-browser.tar.zst"])
check(row["spawn_templates"] == f"{DESKTOP},mvm-browser.tar.zst",
      "issue() stores spawn_templates in the token row")
check(tokens.Principal(admin=False, token=row).as_dict()["spawn_templates"]
      == [DESKTOP, "mvm-browser.tar.zst"],
      "whoami reports spawn_templates")
row2, _ = tokens.issue(DB, instance="pod", actions="create", max_children=2,
                       spawn_templates=f"{DESKTOP},extra")
check(row2["spawn_templates"] == f"{DESKTOP},extra",
      "comma-separated --spawn-template is accepted")

print(f"\n{CHECKS} checks passed")
PY

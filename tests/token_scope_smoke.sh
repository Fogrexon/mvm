#!/bin/sh
# Smoke test for the two node-root actions an operator-trusted pod may carry:
# `templates` (OCI image -> LXC template) and `update` (install a release).
#
# Covers default deny for a plain pod token, that neither action implies the
# other, and that delegation cannot hand out either without holding it.
#
#   ./tests/token_scope_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import sys

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import tokens  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok   {what}")


class FakeDb:
    """authorize() only reads the database for routes that name an instance."""

    def get_instance(self, name):
        return None


def agent(*actions):
    return tokens.Principal(
        admin=False,
        token={"id": 7, "instance": "mvm-dev", "actions": ",".join(actions)},
    )


CFG = {"instance_prefix": "mvm-"}


def allowed(principal, method, path, body=None):
    try:
        tokens.authorize(principal, method=method, path=path, params={},
                         body=body or {}, db=FakeDb(), cfg=CFG)
    except tokens.TokenError:
        return False
    return True


def delegates(principal, actions):
    """Would constrain_token_issue let `principal` mint these actions?"""
    body = {"actions": actions}
    try:
        tokens.constrain_token_issue(principal, body, db=FakeDb(), cfg=CFG)
    except tokens.TokenError:
        return False
    return True


# --- the remaining node-root action with a route ------------------------
check("templates" in tokens.KNOWN_ACTIONS,
      "the templates grant remains after the Cua Spaces removal")
check("spaces" not in tokens.KNOWN_ACTIONS,
      "the removed spaces grant is gone")
check(tokens.classify("GET", "/v1/update", {}) == ("read", None),
      "GET /v1/update is a version check")
check(tokens.classify("POST", "/v1/update", {}) == ("update", None),
      "POST /v1/update needs 'update'")

# --- what the development container is issued --------------------------
dev = agent("inspect", "exec", "start", "stop", "restart", "logs", "create",
            "delete", "tokens", "templates", "update")
check(allowed(dev, "GET", "/v1/update"),
      "the dev token may check for a release")
check(allowed(dev, "POST", "/v1/update", {"no_restart": True}),
      "the dev token may install a release")

# --- default deny for a plain pod token --------------------------------
plain = agent(*tokens.DEFAULT_ACTIONS)
check(not allowed(plain, "POST", "/v1/update", {}),
      "a default token cannot install a release")
check(allowed(plain, "GET", "/v1/update"),
      "a default token can still check the version")

# --- neither grant implies the other -----------------------------------
templates = agent("inspect", "templates")
check(not allowed(templates, "POST", "/v1/update", {}),
      "'templates' does not carry 'update'")
updater = agent("inspect", "update")
check(not delegates(updater, "templates"),
      "'update' cannot delegate 'templates'")

# --- delegation never escalates ---------------------------------------
issuer = agent("inspect", "tokens", "templates")
check(delegates(issuer, "templates"),
      "a 'templates' token may delegate 'templates'")
check(not delegates(issuer, "update"),
      "a token without 'update' cannot delegate it")
check(delegates(dev, "update"), "the dev token may delegate 'update'")
check(not delegates(agent("inspect", "tokens"), "templates"),
      "a plain token cannot delegate 'templates'")

print(f"\n{CHECKS} checks passed")
PY

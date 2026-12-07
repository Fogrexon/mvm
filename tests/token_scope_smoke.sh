#!/bin/sh
# Smoke test for the remaining node-root action an operator-trusted pod may
# carry: `templates` (OCI image -> LXC template).
#
# Covers default deny for a plain pod token, that a retired action cannot be
# granted or delegated, and that the read-only route set matches the API.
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
        token={"id": 7, "instance": "agent", "actions": ",".join(actions)},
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
check("update" not in tokens.KNOWN_ACTIONS,
      "the removed self-update grant is gone")
check("expose" not in tokens.KNOWN_ACTIONS,
      "the expose grant is gone: publishing a port is operator-only")
try:
    tokens.normalise_actions("update")
    check(False, "a retired action cannot be issued")
except tokens.TokenError:
    check(True, "a retired action cannot be issued")
try:
    tokens.normalise_actions("expose")
    check(False, "expose cannot be issued to an agent token")
except tokens.TokenError:
    check(True, "expose cannot be issued to an agent token")
try:
    agent("inspect", "update")
    check(False, "a stored token with a retired action is refused")
except tokens.TokenError as exc:
    check("update" in str(exc), "a stored token with a retired action is refused")
try:
    agent("inspect", "expose")
    check(False, "a stored token carrying expose is refused")
except tokens.TokenError as exc:
    check("expose" in str(exc), "a stored token carrying expose is refused")

# --- the read-only route set matches the API ---------------------------
for path in ("/v1/nodes", "/v1/gpus", "/v1/profiles", "/v1/ip-pool",
             "/v1/operations", "/v1/templates"):
    check(tokens.classify("GET", path, {}) == ("read", None),
          f"GET {path} is a read")
for path in ("/v1/cpu", "/v1/providers", "/v1/update"):
    try:
        tokens.classify("GET", path, {})
        check(False, f"removed route GET {path} is not classified")
    except tokens.TokenError:
        check(True, f"removed route GET {path} is not classified")

# --- default deny for a plain pod token --------------------------------
plain = agent(*tokens.DEFAULT_ACTIONS)
check(allowed(plain, "GET", "/v1/nodes"),
      "a default token may read cluster-wide state")
check(not allowed(plain, "POST", "/v1/templates/build", {}),
      "a default token cannot build a template")

# --- exposures are operator-only ---------------------------------------
check(allowed(plain, "GET", "/v1/exposures"),
      "any token may read the published ports")
for method, path, body in (
        ("POST", "/v1/exposures",
         {"name": "web", "instance": "agent", "guest_port": 80,
          "bind": "127.0.0.1"}),
        ("DELETE", "/v1/exposures/web", {}),
):
    try:
        tokens.classify(method, path, {})
        check(False, f"{method} {path} is not classified for agent tokens")
    except tokens.TokenError as exc:
        check(exc.status == 403 and exc.code == "action_forbidden",
              f"{method} {path} is refused for agent tokens")
    check(not allowed(plain, method, path, body),
          f"a default token cannot {method} {path}")
wild = agent("*")
check(not allowed(wild, "POST", "/v1/exposures",
                  {"name": "web", "instance": "agent", "guest_port": 80,
                   "bind": "127.0.0.1"}),
      "not even a wildcard token can publish a port")

# --- delegation never escalates ---------------------------------------
issuer = agent("inspect", "tokens", "templates")
check(delegates(issuer, "templates"),
      "a 'templates' token may delegate 'templates'")
check(not delegates(issuer, "update"),
      "a token cannot delegate a retired action")
check(not delegates(agent("inspect", "tokens"), "templates"),
      "a plain token cannot delegate 'templates'")
check(not delegates(plain, "*"),
      "a plain token cannot delegate the wildcard")

print(f"\n{CHECKS} checks passed")
PY

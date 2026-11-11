"""Scoped API tokens for agents inside containers.

mvm has exactly one *admin* token (``token_file``, root-only).  That token can
do anything, so it must never be copied into a container: an agent that runs
untrusted code there could otherwise destroy every instance, lease GPUs and
delete volumes.

An **agent token** is issued for one instance and carries:

* a set of **actions** (``inspect``, ``exec``, ``start``, ``stop``,
  ``restart``, ``ports``; plus ``create`` when the token may spawn children,
  and ``delete`` for the children it created),
* the **instance** it belongs to,
* optionally a **spawn** allowance: which profiles it may create, how many
  children it may own, and the resource caps it must stay under,
* an expiry.

This mirrors how boat.dev scopes an in-sandbox key (actions x sandboxes,
default deny, ``delete-own``) instead of handing every sandbox the account key.

Authorisation is deliberately *default deny*: only the routes listed in
:func:`classify` are reachable with an agent token, and each names the action
and target it needs.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone
from typing import Any

# Actions an agent token may carry.
KNOWN_ACTIONS = (
    "inspect",
    "exec",
    "start",
    "stop",
    "restart",
    "logs",
    "ports",
    "create",
    "delete",
)

DEFAULT_ACTIONS = ("inspect", "exec", "start", "stop", "restart", "logs")


class TokenError(RuntimeError):
    """A token request that must be refused (mapped to a 4xx by the API)."""

    def __init__(self, message: str, *, status: int = 403, code: str = "forbidden"):
        super().__init__(message)
        self.status = status
        self.code = code


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_ttl(value: str | int | None) -> int:
    """``30d`` / ``12h`` / ``90m`` / ``3600`` -> seconds (0 = never expires)."""
    if value in (None, "", 0, "0"):
        return 0
    if isinstance(value, int):
        return max(0, value)
    text = str(value).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    if text.isdigit():
        return int(text)
    if text[-1:] in units and text[:-1].isdigit():
        return int(text[:-1]) * units[text[-1]]
    raise TokenError(f"invalid ttl {value!r} (use 30d, 12h, 3600)", status=400,
                     code="invalid_argument")


def normalise_actions(actions: Any) -> list[str]:
    if actions in (None, "", []):
        return list(DEFAULT_ACTIONS)
    if isinstance(actions, str):
        items = [part.strip() for part in actions.split(",")]
    else:
        items = [str(part).strip() for part in actions]
    out: list[str] = []
    for item in items:
        if not item:
            continue
        if item not in KNOWN_ACTIONS:
            raise TokenError(
                f"unknown action {item!r} (known: {', '.join(KNOWN_ACTIONS)})",
                status=400, code="invalid_argument",
            )
        if item not in out:
            out.append(item)
    if not out:
        raise TokenError("a token needs at least one action", status=400,
                         code="invalid_argument")
    return out


class Principal:
    """Who is calling. ``admin`` is the host token; otherwise an agent token."""

    def __init__(self, *, admin: bool, token: dict[str, Any] | None = None):
        self.admin = admin
        self.token = token or {}
        self.instance = str(self.token.get("instance") or "")
        self.token_id = int(self.token.get("id") or 0)
        self.actions = {
            part for part in str(self.token.get("actions") or "").split(",") if part
        }
        self.targets = {
            part for part in str(self.token.get("targets") or "").split(",") if part
        }
        self.spawn_profiles = [
            part for part in str(self.token.get("spawn_profiles") or "").split(",")
            if part
        ]
        self.max_children = int(self.token.get("max_children") or 0)

    def can(self, action: str) -> bool:
        return self.admin or action in self.actions

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": "admin" if self.admin else "agent",
            "instance": self.instance,
            "token_id": self.token_id,
            "actions": sorted(self.actions) if not self.admin else ["*"],
            "targets": sorted(self.targets),
            "spawn_profiles": self.spawn_profiles,
            "max_children": self.max_children,
            "expires_at": self.token.get("expires_at") or None,
        }

    # -- visibility ----------------------------------------------------
    def owns(self, row: dict[str, Any] | None) -> bool:
        """The instance itself, or a child this token created."""
        if not row or self.admin:
            return True
        name = str(row.get("name") or "")
        if name == self.instance or name in self.targets:
            return True
        return (
            self.token_id > 0
            and int(row.get("created_by_token") or 0) == self.token_id
        )


def resolve(db: Any, cfg: dict[str, Any], supplied: str, admin_token: str) -> Principal | None:
    """Admin token -> admin principal; a live agent token -> its principal."""
    if not supplied:
        return None
    if secrets.compare_digest(supplied, admin_token):
        return Principal(admin=True)
    row = db.get_token_by_hash(hash_token(supplied))
    if not row or int(row.get("revoked") or 0):
        return None
    expires = str(row.get("expires_at") or "")
    if expires:
        try:
            when = datetime.fromisoformat(expires)
        except ValueError:
            when = None
        if when and when <= utcnow():
            return None
    return Principal(admin=False, token=row)


def issue(
    db: Any,
    *,
    instance: str,
    actions: Any = None,
    ttl: Any = None,
    targets: Any = None,
    spawn_profiles: Any = None,
    max_children: int = 0,
    note: str = "",
) -> tuple[dict[str, Any], str]:
    """Create a token row; returns (row, plaintext). The plaintext is shown once."""
    if not db.get_instance(instance):
        raise TokenError(f"no such instance: {instance}", status=404,
                         code="not_found")
    action_list = normalise_actions(actions)
    if "create" in action_list:
        if max_children <= 0:
            raise TokenError(
                "create needs --max-children (how many instances the token may own)",
                status=400, code="invalid_argument",
            )
    if isinstance(targets, str):
        target_list = [t.strip() for t in targets.split(",") if t.strip()]
    else:
        target_list = [str(t) for t in (targets or []) if str(t)]
    unknown = [t for t in target_list if not db.get_instance(t)]
    if unknown:
        raise TokenError(
            f"no such instance: {', '.join(unknown)}", status=404,
            code="not_found",
        )
    if isinstance(spawn_profiles, str):
        profiles = [p.strip() for p in spawn_profiles.split(",") if p.strip()]
    else:
        profiles = [str(p) for p in (spawn_profiles or []) if str(p)]
    ttl_seconds = parse_ttl(ttl)
    expires_at = ""
    if ttl_seconds:
        expires_at = (utcnow().replace(microsecond=0)
                      + _seconds(ttl_seconds)).isoformat()
    plaintext = "mvm_" + secrets.token_urlsafe(32)
    token_id = db.insert_token(
        token_hash=hash_token(plaintext),
        instance=instance,
        actions=",".join(action_list),
        targets=",".join(target_list),
        spawn_profiles=",".join(profiles),
        max_children=int(max_children),
        expires_at=expires_at,
        note=note,
    )
    row = db.get_token(token_id)
    assert row is not None
    db.record_op("token.issue", instance, "ok",
                 f"token_id={token_id} actions={','.join(action_list)}"
                 f" targets={','.join(target_list) or '-'}"
                 f" expires={expires_at or 'never'}")
    return row, plaintext


def _seconds(count: int):
    from datetime import timedelta

    return timedelta(seconds=count)


# ---------------------------------------------------------------------------
# authorisation
# ---------------------------------------------------------------------------

_REF = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


def classify(method: str, path: str, params: dict[str, str]) -> tuple[str, str | None]:
    """Map a request to (action, target instance name or None).

    ``action`` is what the token must carry; ``target`` is the instance the
    request acts on (None for routes that name no instance).  Unknown routes
    raise ``action_forbidden`` so an agent token can never reach a route this
    function did not classify.
    """
    if method == "GET" and path == "/v1/health":
        return "read", None
    if method == "GET" and path == "/v1/auth/whoami":
        return "read", None
    if method == "GET" and path == "/v1/instances":
        return "inspect", None
    if method == "GET" and path.startswith("/v1/instances/"):
        return "inspect", params.get("name")
    if method == "POST" and path == "/v1/instances":
        return "create", None
    if method == "DELETE" and path.startswith("/v1/instances/"):
        return "delete", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/") and path.endswith("/exec"):
        return "exec", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/"):
        action = params.get("action") or ""
        if action in {"start", "stop", "restart"}:
            return action, params.get("name")
    if method == "POST" and path == "/v1/exec":
        return "exec", None
    if method == "POST" and path == "/v1/ports":
        return "ports", None
    if method == "GET" and path == "/v1/ports":
        return "ports", None
    if method == "DELETE" and path.startswith("/v1/ports"):
        return "ports", None
    raise TokenError(
        f"{method} {path} is not available to an agent token",
        status=403, code="action_forbidden",
    )


def _instance_for_guest(db: Any, cfg: dict[str, Any], guest: str) -> dict[str, Any] | None:
    """Resolve an exec target (name, vmid or PVE hostname) to an instance row."""
    ref = str(guest or "").strip()
    if not ref:
        return None
    if ref.isdigit():
        return db.get_instance_by_vmid(int(ref))
    row = db.get_instance(ref)
    if row:
        return row
    prefix = str(cfg.get("instance_prefix", "mvm-"))
    for candidate in db.list_instances():
        if f"{prefix}{candidate['name']}" == ref:
            return candidate
    return None


def authorize(
    principal: Principal | None,
    *,
    method: str,
    path: str,
    params: dict[str, str],
    body: dict[str, Any],
    db: Any,
    cfg: dict[str, Any],
) -> None:
    """Raise ``TokenError`` unless ``principal`` may make this request."""
    if principal is None:
        raise TokenError("missing or invalid bearer token", status=401,
                         code="unauthenticated")
    if principal.admin:
        return

    action, target = classify(method, path, params)
    if action != "read" and not principal.can(action):
        raise TokenError(
            f"token for {principal.instance} has no {action!r} action",
            status=403, code="action_forbidden",
        )

    if target is not None:
        row = db.get_instance(target)
        if row is None:
            raise TokenError(f"no such instance: {target}", status=404,
                             code="not_found")
        if action == "delete":
            # Deleting is narrower than operating: a token may delete only the
            # children it created itself. `targets` grants operate rights, not
            # ownership, and a token can never delete the instance it runs on.
            if target == principal.instance:
                raise TokenError(
                    "a token cannot delete its own instance",
                    status=403, code="target_forbidden",
                )
            if int(row.get("created_by_token") or 0) != principal.token_id:
                raise TokenError(
                    f"token for {principal.instance} did not create {target};"
                    " only its own children can be deleted",
                    status=403, code="target_forbidden",
                )
            return
        if not principal.owns(row):
            raise TokenError(
                f"token for {principal.instance} cannot touch {target}",
                status=403, code="target_forbidden",
            )
        return

    if action == "exec":
        guest = body.get("guest")
        if guest is None and path == "/v1/exec":
            raise TokenError("exec needs a guest", status=400,
                             code="invalid_argument")
        row = _instance_for_guest(db, cfg, str(guest)) if guest else None
        if guest and row is None:
            raise TokenError(f"no such instance: {guest}", status=404,
                             code="not_found")
        if row is not None and not principal.owns(row):
            raise TokenError(
                f"token for {principal.instance} cannot exec in {guest}",
                status=403, code="target_forbidden",
            )
        return

    if action == "ports":
        instance = str(body.get("instance") or "")
        if instance:
            row = db.get_instance(instance)
            if row is None:
                raise TokenError(f"no such instance: {instance}", status=404,
                                 code="not_found")
            if not principal.owns(row):
                raise TokenError(
                    f"token for {principal.instance} cannot publish {instance}",
                    status=403, code="target_forbidden",
                )
        return


def constrain_create(
    principal: Principal | None, body: dict[str, Any], *, db: Any, cfg: dict[str, Any]
) -> None:
    """Apply a spawn token's limits to ``POST /v1/instances``.

    The body is rewritten in place: the caller cannot ask for a GPU, extra
    volumes, another template, or a profile/name the operator did not allow.
    """
    if principal is None or principal.admin:
        return
    if not principal.can("create"):
        raise TokenError("this token cannot create instances", status=403,
                         code="action_forbidden")

    spawn_cfg = (cfg.get("api") or {}).get("spawn") or {}
    allowed_profiles = [str(p) for p in spawn_cfg.get("allowed_profiles") or []]
    max_children_cap = int(spawn_cfg.get("max_children_cap") or 0)
    max_cores = int(spawn_cfg.get("max_cores") or 0)
    max_memory = int(spawn_cfg.get("max_memory_mb") or 0)

    if principal.spawn_profiles:
        allowed_profiles = [p for p in allowed_profiles if p in principal.spawn_profiles]
    profile = str(body.get("profile") or "")
    if allowed_profiles and profile not in allowed_profiles:
        raise TokenError(
            f"profile {profile!r} is not allowed for this token"
            f" (allowed: {', '.join(allowed_profiles)})",
            status=403, code="action_forbidden",
        )

    children = db.count_children(principal.token_id)
    limit = principal.max_children
    if max_children_cap and limit > max_children_cap:
        limit = max_children_cap
    if limit and children >= limit:
        raise TokenError(
            f"this token already owns {children} instance(s) (limit {limit})",
            status=429, code="limit_exceeded",
        )

    if body.get("gpu") not in (None, False, "", "none"):
        raise TokenError("a spawn token cannot request a GPU", status=403,
                         code="action_forbidden")
    if body.get("volumes"):
        raise TokenError("a spawn token cannot attach volumes", status=403,
                         code="action_forbidden")
    if body.get("template"):
        raise TokenError("a spawn token cannot choose a template", status=403,
                         code="action_forbidden")
    if max_cores and body.get("cores") and int(body["cores"]) > max_cores:
        raise TokenError(f"cores above the spawn cap ({max_cores})", status=403,
                         code="limit_exceeded")
    if max_memory and body.get("memory") and int(body["memory"]) > max_memory:
        raise TokenError(f"memory above the spawn cap ({max_memory} MiB)",
                         status=403, code="limit_exceeded")

    prefix = f"{principal.instance}-"
    name = str(body.get("name") or "")
    if spawn_cfg.get("name_prefix", True) and not name.startswith(prefix):
        raise TokenError(
            f"a spawn token must name children {prefix!r} + suffix",
            status=400, code="invalid_argument",
        )

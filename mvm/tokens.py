"""Scoped API tokens for agents inside containers.

mvm has exactly one *admin* token (``token_file``, root-only).  That token can
do anything, so it must never be copied into a container: an agent that runs
untrusted code there could otherwise destroy every instance, lease GPUs and
delete volumes.

An **agent token** is issued for one instance and carries:

* a set of **actions** (``inspect``, ``exec``, ``start``, ``stop``,
  ``restart``; plus ``create`` when the token may spawn children,
  ``delete`` for the children it created, ``volumes`` for host volumes and
  ``templates`` to turn an OCI image into an LXC template - it acts as node
  root - and ``tokens`` to mint/revoke tokens for the instances it owns), or
  the wildcard ``*`` which grants every action, including ones added later,
* the **instance** it belongs to,
* optionally a **spawn** allowance: which profiles it may create, how many
  children it may own, and the resource caps it must stay under,
* optionally a **GPU** grant (``spawn_gpu``) and a set of **volumes** it may
  attach when spawning (``spawn_volumes``).  Both are still intersected with
  ``api.spawn`` in config.yaml (``allow_gpu`` / ``allowed_volumes``), so an
  agent can never grant itself hardware the operator did not enable there,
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

from .config import ConfigError, template_volid

# Actions an agent token may carry.
KNOWN_ACTIONS = (
    "inspect",
    "exec",
    "start",
    "stop",
    "restart",
    "logs",
    "create",
    "delete",
    # Host volumes (``mvm volume ...``): create/adopt/inspect/attach/detach/rm.
    "volumes",
    # Build an LXC template from an OCI image (``mvm template build``).
    # Needs node root: crane, the template cache and ``pct create --template``.
    "templates",
    # Mint/revoke tokens for instances this token owns (delegation).
    "tokens",
)

# Actions that older releases could store in api_tokens.  They no longer name a
# route, and a token that still carries one is refused instead of silently
# keeping (or losing) a grant nobody can revoke.
RETIRED_ACTIONS = frozenset({"update", "expose"})

# ``*`` grants every action, including actions added in a later release.  It is
# meant for a single operator-trusted sandbox, not for every guest.
WILDCARD = "*"

DEFAULT_ACTIONS = ("inspect", "exec", "start", "stop", "restart", "logs")


def allows(actions: Any, action: str) -> bool:
    """True when ``actions`` (list or comma string) carries ``action``."""
    if isinstance(actions, str):
        items = {part.strip() for part in actions.split(",")}
    else:
        items = {str(part).strip() for part in (actions or [])}
    return WILDCARD in items or action in items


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
        if item == WILDCARD:
            # The wildcard makes every other action redundant.
            return [WILDCARD]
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
    """Who is calling.

    ``admin`` is the operator: the admin token, or a local user authenticated
    by the kernel on the unix socket (``via="socket"``, with ``uid``/``user``).
    Otherwise it is an agent token.
    """

    def __init__(self, *, admin: bool, token: dict[str, Any] | None = None,
                 family: Any = None, via: str = "token", uid: int | None = None,
                 user: str = ""):
        self.admin = admin
        self.via = via
        self.uid = uid
        self.user = user
        self.token = token or {}
        #: Every token id that ever belonged to this sandbox (``instance``),
        #: revoked ones included.  A sandbox keeps ownership of the children it
        #: created even after its agent token is rotated by the operator, but
        #: not after mvm re-mints its token (``detached`` tokens are left out).
        self.family = {int(item) for item in (family or ())}
        self.instance = str(self.token.get("instance") or "")
        self.token_id = int(self.token.get("id") or 0)
        self.actions = {
            part for part in str(self.token.get("actions") or "").split(",") if part
        }
        retired = self.actions & RETIRED_ACTIONS
        if retired:
            raise TokenError(
                f"token #{self.token_id} carries the removed action(s)"
                f" {', '.join(sorted(retired))}; revoke it and issue a new token",
                status=403, code="action_forbidden",
            )
        self.targets = {
            part for part in str(self.token.get("targets") or "").split(",") if part
        }
        #: Instances whose files/commands this token may use, without gaining
        #: any power or lifecycle rights over them (files are read/written
        #: through ``exec``).
        self.exec_targets = {
            part for part in str(self.token.get("exec_targets") or "").split(",")
            if part
        }
        self.spawn_profiles = [
            part for part in str(self.token.get("spawn_profiles") or "").split(",")
            if part
        ]
        self.spawn_gpu = bool(int(self.token.get("spawn_gpu") or 0))
        self.spawn_volumes = [
            part for part in str(self.token.get("spawn_volumes") or "").split(",")
            if part
        ]
        self.spawn_templates = [
            part for part in str(self.token.get("spawn_templates") or "").split(",")
            if part
        ]
        self.max_children = int(self.token.get("max_children") or 0)
        self.parent_token = int(self.token.get("parent_token") or 0)

    @property
    def wildcard(self) -> bool:
        return WILDCARD in self.actions

    def can(self, action: str) -> bool:
        if self.admin or self.wildcard or action in self.actions:
            return True
        return False

    def actor(self) -> str:
        """Short audit label: who made the request."""
        if self.via == "socket":
            return f"uid={self.uid}({self.user or '?'}) via socket"
        if self.admin:
            return "admin token"
        return f"token #{self.token_id} ({self.instance})"

    def as_dict(self) -> dict[str, Any]:
        if self.via == "socket":
            return {"kind": "admin", "via": "socket", "uid": self.uid,
                    "user": self.user, "actions": ["*"]}
        return {
            "kind": "admin" if self.admin else "agent",
            "instance": self.instance,
            "token_id": self.token_id,
            "actions": sorted(self.actions) if not self.admin else ["*"],
            "targets": sorted(self.targets),
            "exec_targets": sorted(self.exec_targets),
            "spawn_profiles": self.spawn_profiles,
            "spawn_gpu": self.spawn_gpu,
            "spawn_volumes": self.spawn_volumes,
            "spawn_templates": self.spawn_templates,
            "max_children": self.max_children,
            "parent_token": self.parent_token,
            "expires_at": self.token.get("expires_at") or None,
        }

    # -- visibility ----------------------------------------------------
    def owns(self, row: dict[str, Any] | None) -> bool:
        """The instance itself, or a child this token created."""
        if not row or self.admin:
            return True
        name = str(row.get("name") or "")
        if WILDCARD in self.targets:
            return True
        if name == self.instance or name in self.targets:
            return True
        return self.created(row)

    def may_exec(self, row: dict[str, Any] | None) -> bool:
        """Files and commands only: ``exec_targets`` plus everything it owns.

        Reading/writing files inside a guest goes through ``exec``, so this is
        the "may work inside other instances" grant.  It deliberately says nothing
        about stop/restart/delete, which stay with :meth:`owns`.
        """
        if not row or self.admin:
            return True
        if WILDCARD in self.exec_targets:
            return True
        if str(row.get("name") or "") in self.exec_targets:
            return True
        return self.owns(row)

    def created(self, row: dict[str, Any] | None) -> bool:
        """True when a token of this sandbox created ``row``.

        Ownership follows the sandbox, not one credential: rotating the agent
        token (``mvm token issue --install``) must not orphan the instances the
        previous token spawned.
        """
        if not row:
            return False
        creator = int(row.get("created_by_token") or 0)
        if creator <= 0:
            return False
        return creator == self.token_id or creator in self.family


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
    family = {
        int(item["id"])
        for item in db.list_tokens(include_revoked=True)
        if str(item.get("instance") or "") == str(row.get("instance") or "")
        # A token mvm replaced on re-provisioning is no longer this pod's:
        # its children stay with the operator (see Database.detach_tokens).
        and not int(item.get("detached") or 0)
    }
    return Principal(admin=False, token=row, family=family)


def issue(
    db: Any,
    *,
    instance: str,
    actions: Any = None,
    ttl: Any = None,
    targets: Any = None,
    exec_targets: Any = None,
    spawn_profiles: Any = None,
    spawn_gpu: bool | int | str = False,
    spawn_volumes: Any = None,
    spawn_templates: Any = None,
    max_children: int = 0,
    note: str = "",
    parent_token: int = 0,
) -> tuple[dict[str, Any], str]:
    """Create a token row; returns (row, plaintext). The plaintext is shown once."""
    if not db.get_instance(instance):
        raise TokenError(f"no such instance: {instance}", status=404,
                         code="not_found")
    action_list = normalise_actions(actions)
    if allows(action_list, "create"):
        if max_children == 0:
            raise TokenError(
                "create needs --max-children (how many instances the token may own,"
                " or -1 for unlimited)",
                status=400, code="invalid_argument",
            )
        # A negative count means "no limit": store 0, which spawn-limit
        # enforcement reads as unlimited (see check_spawn()).
        if max_children < 0:
            max_children = 0
    if isinstance(targets, str):
        target_list = [t.strip() for t in targets.split(",") if t.strip()]
    else:
        target_list = [str(t) for t in (targets or []) if str(t)]
    # ``--target '*'`` means "every instance, now and later".
    unknown = [
        t for t in target_list if t != WILDCARD and not db.get_instance(t)
    ]
    if unknown:
        raise TokenError(
            f"no such instance: {', '.join(unknown)}", status=404,
            code="not_found",
        )
    if isinstance(exec_targets, str):
        exec_list = [t.strip() for t in exec_targets.split(",") if t.strip()]
    else:
        exec_list = [str(t) for t in (exec_targets or []) if str(t)]
    unknown_exec = [t for t in exec_list if t != WILDCARD and not db.get_instance(t)]
    if unknown_exec:
        raise TokenError(
            f"no such instance: {', '.join(unknown_exec)}", status=404,
            code="not_found",
        )
    if isinstance(spawn_profiles, str):
        profiles = [p.strip() for p in spawn_profiles.split(",") if p.strip()]
    else:
        profiles = [str(p) for p in (spawn_profiles or []) if str(p)]
    if isinstance(spawn_volumes, str):
        volume_list = [v.strip() for v in spawn_volumes.split(",") if v.strip()]
    else:
        volume_list = [str(v) for v in (spawn_volumes or []) if str(v)]
    unknown_volumes = [v for v in volume_list if not db.get_volume(v)]
    if unknown_volumes:
        raise TokenError(
            f"no such volume: {', '.join(unknown_volumes)}", status=404,
            code="not_found",
        )
    if isinstance(spawn_templates, str):
        template_list = [t.strip() for t in spawn_templates.split(",") if t.strip()]
    else:
        template_list = [str(t) for t in (spawn_templates or []) if str(t)]
    want_gpu = bool(spawn_gpu not in (None, False, 0, "", "0", "false", "no"))
    if (want_gpu or volume_list) and not allows(action_list, "create"):
        raise TokenError(
            "spawn_gpu / spawn_volumes only matter with the 'create' action",
            status=400, code="invalid_argument",
        )
    if template_list and not allows(action_list, "create"):
        raise TokenError(
            "spawn_templates only matter with the 'create' action",
            status=400, code="invalid_argument",
        )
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
        exec_targets=",".join(exec_list),
        spawn_profiles=",".join(profiles),
        spawn_gpu=1 if want_gpu else 0,
        spawn_volumes=",".join(volume_list),
        spawn_templates=",".join(template_list),
        max_children=int(max_children),
        expires_at=expires_at,
        note=note,
        parent_token=int(parent_token or 0),
    )
    row = db.get_token(token_id)
    assert row is not None
    db.record_op("token.issue", instance, "ok",
                 f"token_id={token_id} actions={','.join(action_list)}"
                 f" targets={','.join(target_list) or '-'}"
                 f" spawn_gpu={'1' if want_gpu else '0'}"
                 f" spawn_volumes={','.join(volume_list) or '-'}"
                 f" spawn_templates={','.join(template_list) or '-'}"
                 f" expires={expires_at or 'never'}"
                 f" parent_token={int(parent_token or 0) or '-'}")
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
    if method in ("POST", "DELETE") and path.startswith("/v1/instances/") and (
            path.endswith("/gpu")):
        # Before the instance DELETE rule: detaching is not deleting.
        # Attaching/detaching a GPU rewrites the container's device
        # passthrough: a lifecycle change, so it needs ``create`` (the grant
        # that can bring a GPU into existence) plus ownership; attach also
        # needs the spawn GPU grant (checked in authorize()).
        return "create", params.get("name")
    if path.startswith("/v1/instances/") and path.endswith("/guest-socket"):
        # Bind-mounts a host directory into the container: operator-only, and
        # it must not fall through to the instance DELETE rule below.
        raise TokenError(
            f"{method} {path} is not available to an agent token",
            status=403, code="action_forbidden",
        )
    if method == "DELETE" and path.startswith("/v1/instances/"):
        return "delete", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/") and path.endswith("/exec"):
        return "exec", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/") and (
            path.endswith("/fs") or path.endswith("/spawn")):
        # Native-tool attach (mvm/attach.py): the same files-and-commands
        # grant as exec, so ``exec_targets`` is what attaches a bot to a pod.
        return "exec", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/") and (
            path.endswith("/gpu-mode") or path.endswith("/gpu-mem")):
        # Changing the lease mode / VRAM reservation of an instance the token
        # owns (the reservation check still guards the other holders).
        return "inspect", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/") and path.endswith("/agent"):
        # (Re)install the in-guest CLI: a credential operation on an instance
        # the token must own.
        return "tokens", params.get("name")
    if method == "POST" and path.startswith("/v1/instances/"):
        action = params.get("action") or ""
        if action in {"start", "stop", "restart"}:
            return action, params.get("name")
    if method == "POST" and path == "/v1/exec":
        return "exec", None
    if method == "POST" and path == "/v1/logs":
        return "logs", None
    # ---- pod-to-pod names and published ports ------------------------
    if method == "GET" and path in {"/v1/names", "/v1/exposures"}:
        return "read", None
    if method == "POST" and path == "/v1/names/sync":
        return "read", None      # it only rewrites mvm's own /etc/hosts block
    if path == "/v1/exposures" or path.startswith("/v1/exposures/"):
        # An exposure opens a port on a host address the caller chooses, which
        # is a decision about the host's network reachability, not about the
        # instance.  Operator-only, and it must not fall through to any rule
        # below that would hand an agent token a way to open a port.
        raise TokenError(
            f"{method} {path} is not available to an agent token",
            status=403, code="action_forbidden",
        )

    # ---- read-only, cluster-wide introspection -----------------------
    # Nothing here mutates state, so any live token may look.
    if method == "GET" and path in {
        "/v1/nodes",
        "/v1/gpus",
        "/v1/profiles",
        "/v1/ip-pool",
        "/v1/operations",
        "/v1/templates",
    }:
        return "read", None
    # ---- agent tokens (delegation) ----------------------------------
    if path == "/v1/tokens" and method in ("GET", "POST"):
        return "tokens", None
    if method == "DELETE" and path.startswith("/v1/tokens/"):
        return "tokens", None
    # ---- host volumes ------------------------------------------------
    if path == "/v1/volumes" or path.startswith("/v1/volumes/"):
        if method in ("GET", "POST", "DELETE"):
            return "volumes", None
    # ---- built-in templates (node-root action) -----------------------
    if path == "/v1/templates/build" and method == "POST":
        return "templates", None
    # ---- reconcile (read-only; --fix is filtered in authorize) ---------
    if method == "POST" and path == "/v1/reconcile":
        return "read", None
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
    if method == "POST" and path == "/v1/reconcile":
        # A read-only reconcile is just a report; repairing the database from
        # live Proxmox state (``--fix``) stays with the operator.
        if body.get("fix") or body.get("prune"):
            raise TokenError(
                "reconcile --fix / --prune is admin-only", status=403,
                code="action_forbidden",
            )
        return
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
        if action == "create" and path.endswith("/gpu"):
            # Like spawning a GPU child: only on the token's own children, and
            # attaching needs the same GPU grant ``constrain_create`` asks for.
            if not principal.created(row):
                raise TokenError(
                    f"token for {principal.instance} did not create {target};"
                    " GPUs can only be attached to or detached from its own"
                    " children",
                    status=403, code="target_forbidden",
                )
            if method == "POST":
                spawn_cfg = (cfg.get("api") or {}).get("spawn") or {}
                if not (bool(spawn_cfg.get("allow_gpu", False)) and principal.spawn_gpu):
                    raise TokenError(
                        "a token cannot attach a GPU (api.spawn.allow_gpu and a"
                        " token issued with --spawn-gpu are both required)",
                        status=403, code="action_forbidden",
                    )
                requested_mode = str(body.get("mode") or "").strip().lower()
                if requested_mode == "shared" and not bool(
                        (cfg.get("gpu") or {}).get("allow_shared", True)):
                    raise TokenError(
                        "gpu.allow_shared is false: GPUs are only handed out"
                        " exclusively", status=403, code="action_forbidden",
                    )
            return
        if action == "delete":
            # Deleting is narrower than operating: a token may delete only the
            # children it created itself. `targets` grants operate rights, not
            # ownership, and a token can never delete the instance it runs on.
            if target == principal.instance:
                raise TokenError(
                    "a token cannot delete its own instance",
                    status=403, code="target_forbidden",
                )
            if not principal.created(row):
                raise TokenError(
                    f"token for {principal.instance} did not create {target};"
                    " only its own children can be deleted",
                    status=403, code="target_forbidden",
                )
            return
        if action in ("stop", "restart") and target == principal.instance:
            # An agent must not be able to take its own host away. A self-stop
            # leaves the instance down with nothing inside it left to start it
            # again, so only the operator (admin token) can do that.
            raise TokenError(
                "a token cannot stop or restart its own instance",
                status=403, code="target_forbidden",
            )
        # gpu-mode / gpu-mem are classified "inspect" but change the lease:
        # they need ownership, not just the file/command grant of exec_targets.
        changes_gpu = method == "POST" and path.endswith(("/gpu-mode", "/gpu-mem"))
        if action in ("exec", "inspect") and not changes_gpu and principal.may_exec(row):
            return
        if not principal.owns(row):
            raise TokenError(
                f"token for {principal.instance} cannot touch {target}",
                status=403, code="target_forbidden",
            )
        return

    if action in ("exec", "logs"):
        guest = body.get("guest")
        if guest is None and path in ("/v1/exec", "/v1/logs"):
            raise TokenError(f"{action} needs a guest", status=400,
                             code="invalid_argument")
        row = _instance_for_guest(db, cfg, str(guest)) if guest else None
        if guest and row is None:
            raise TokenError(f"no such instance: {guest}", status=404,
                             code="not_found")
        if row is not None and not principal.may_exec(row):
            raise TokenError(
                f"token for {principal.instance} cannot {action} {guest}",
                status=403, code="target_forbidden",
            )
        return

    if action == "volumes":
        _authorize_volume(principal, method=method, path=path, body=body, db=db)
        return

    if action == "tokens":
        _authorize_token_op(principal, method=method, path=path, body=body, db=db)
        return


def _authorize_token_op(
    principal: Principal, *, method: str, path: str, body: dict[str, Any], db: Any
) -> None:
    """A token may only mint or revoke tokens for instances it owns.

    Minting is further clamped to the issuer's own rights by
    :func:`constrain_token_issue`; this function only answers "whose token is
    it" so an agent can never hand out (or cut off) credentials for an instance that
    is not in its sandbox.
    """
    if method == "GET":
        return  # the API filters the listing per token
    if method == "DELETE":
        token_id = path.rstrip("/").split("/")[-1]
        row = db.get_token(int(token_id)) if str(token_id).isdigit() else None
        if row is None:
            raise TokenError(f"no such token: {token_id}", status=404,
                             code="not_found")
        owner = db.get_instance(str(row.get("instance") or ""))
        if owner is not None and not principal.owns(owner):
            raise TokenError(
                f"token for {principal.instance} cannot revoke the token of"
                f" {row.get('instance')}",
                status=403, code="target_forbidden",
            )
        return
    instance = str(body.get("instance") or "").strip()
    if not instance:
        return  # the endpoint reports the missing field itself
    row = db.get_instance(instance)
    if row is None:
        raise TokenError(f"no such instance: {instance}", status=404,
                         code="not_found")
    if not principal.owns(row):
        raise TokenError(
            f"token for {principal.instance} cannot issue a token for {instance}",
            status=403, code="target_forbidden",
        )


def _authorize_volume(
    principal: Principal, *, method: str, path: str, body: dict[str, Any], db: Any
) -> None:
    """Volumes are not instance rows, so ownership is checked indirectly.

    * ``attach``: the instance receiving the volume must be owned.
    * ``detach``: every attachment that would be removed must be owned.
    * ``DELETE``: a volume still attached to an instance the token does not own
      is refused, so an agent cannot yank data out from under another instance.

    Which *volume* may be used is not restricted here: the ``volumes`` action
    is the grant, exactly as ``exec`` is for running commands.
    """
    instance = str(body.get("instance") or "").strip()
    if path.endswith("/attach"):
        if not instance:
            return  # the endpoint reports the missing field itself
        row = db.get_instance(instance)
        if row is None:
            raise TokenError(f"no such instance: {instance}", status=404,
                             code="not_found")
        if not principal.owns(row):
            raise TokenError(
                f"token for {principal.instance} cannot attach a volume to {instance}",
                status=403, code="target_forbidden",
            )
        return
    name = path.split("/v1/volumes/", 1)[-1].split("/", 1)[0]
    if not name or name == "adopt" or not db.get_volume(name):
        return
    attachments = db.list_attachments_for_volume(name)
    if path.endswith("/detach"):
        targets = [instance] if instance else [a["instance"] for a in attachments]
    elif method == "DELETE":
        targets = [a["instance"] for a in attachments]
    else:
        return
    for target in targets:
        row = db.get_instance(target)
        if row is not None and not principal.owns(row):
            raise TokenError(
                f"token for {principal.instance} cannot touch volume {name}"
                f" (attached to {target})",
                status=403, code="target_forbidden",
            )


def _requested_volumes(body: dict[str, Any]) -> list[tuple[str, str]]:
    """Normalise a create body's ``volumes`` into (name, mount_path) pairs."""
    raw = body.get("volumes") or []
    if not isinstance(raw, list):
        raise TokenError("volumes must be a list", status=400,
                         code="invalid_argument")
    out: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            if ":" not in item:
                raise TokenError(
                    f"volume spec {item!r} must be name:/mount/path",
                    status=400, code="invalid_argument",
                )
            name, mount_path = item.split(":", 1)
        elif isinstance(item, dict):
            name = str(item.get("name") or "")
            mount_path = str(item.get("mount_path") or "")
        else:
            raise TokenError("volumes must be name:/path strings or objects",
                             status=400, code="invalid_argument")
        if not name or not mount_path:
            raise TokenError("a volume needs a name and a mount_path",
                             status=400, code="invalid_argument")
        out.append((name.strip(), mount_path.strip()))
    return out


def constrain_create(
    principal: Principal | None, body: dict[str, Any], *, db: Any, cfg: dict[str, Any]
) -> None:
    """Apply a spawn token's limits to ``POST /v1/instances``.

    The body is rewritten in place: the caller cannot ask for a GPU or a volume
    the operator did not allow, nor a profile/name/template the operator did not
    allow.  GPU and volume access is doubly gated: ``api.spawn`` must enable it
    *and* the token must carry the matching grant (``spawn_gpu`` /
    ``spawn_volumes``).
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
    if limit < 0:
        # A negative column value means "no limit" as well.
        limit = 0
    if max_children_cap and limit > max_children_cap:
        limit = max_children_cap
    if limit and children >= limit:
        raise TokenError(
            f"this token already owns {children} instance(s) (limit {limit})",
            status=429, code="limit_exceeded",
        )

    wants_gpu = body.get("gpu") not in (None, False, "", "none")
    if not wants_gpu and profile:
        # A profile with `gpu: true` attaches a GPU without any "gpu" field in
        # the body; it must pass the same gate.
        try:
            from .profiles import get_profile  # noqa: PLC0415 - avoids a cycle
            wants_gpu = bool(get_profile(cfg, profile).gpu)
        except ConfigError:
            wants_gpu = False   # an unknown profile is refused by create itself
    if wants_gpu:
        if not (bool(spawn_cfg.get("allow_gpu", False)) and principal.spawn_gpu):
            raise TokenError(
                "a spawn token cannot request a GPU (api.spawn.allow_gpu and a"
                " token issued with --spawn-gpu are both required)",
                status=403, code="action_forbidden",
            )
        # Sharing is a config-level decision: a spawn token may never widen the
        # operator's `gpu.mode` / `gpu.allow_shared` policy.
        gpu_cfg = cfg.get("gpu") or {}
        requested_mode = str(body.get("gpu_mode") or "").strip().lower()
        if requested_mode == "shared" and not bool(gpu_cfg.get("allow_shared", True)):
            raise TokenError(
                "gpu.allow_shared is false: this node only hands GPUs out"
                " exclusively", status=403, code="action_forbidden",
            )
        if requested_mode not in {"", "shared", "exclusive"}:
            raise TokenError(f"unknown gpu_mode {body.get('gpu_mode')!r}",
                             status=400, code="invalid_argument")
        if requested_mode == "exclusive" and str(gpu_cfg.get("mode")) == "shared":
            # Narrowing is allowed; the default stays whatever the operator set.
            pass
        body["gpu_mode"] = requested_mode or str(gpu_cfg.get("mode") or "exclusive")
    requested = _requested_volumes(body)
    if requested:
        config_volumes = [str(v) for v in spawn_cfg.get("allowed_volumes") or []]
        allowed_volumes = [v for v in config_volumes if v in principal.spawn_volumes]
        unknown = [name for name, _ in requested if not db.get_volume(name)]
        if unknown:
            raise TokenError(
                f"no such volume: {', '.join(unknown)}", status=404,
                code="not_found",
            )
        refused = [
            name for name, _ in requested if name not in allowed_volumes
        ]
        if refused:
            raise TokenError(
                f"volume {refused[0]!r} is not allowed for this token"
                f" (allowed: {', '.join(allowed_volumes) or 'none'})",
                status=403, code="action_forbidden",
            )
        body["volumes"] = [
            {"name": name, "mount_path": mount_path}
            for name, mount_path in requested
        ]
    if body.get("template"):
        requested_template = str(body["template"])
        config_templates = [str(t) for t in spawn_cfg.get("allowed_templates") or []]
        if not principal.spawn_templates or not config_templates:
            raise TokenError("a spawn token cannot choose a template", status=403,
                             code="action_forbidden")
        # Both sides are resolved the same way, so a bare filename and a
        # full volume ID name the same template.
        allowed = {template_volid(cfg, t) for t in config_templates}
        allowed &= {template_volid(cfg, t) for t in principal.spawn_templates}
        resolved = template_volid(cfg, requested_template)
        if resolved not in allowed:
            raise TokenError(
                f"template {requested_template!r} is not allowed for this token"
                f" (allowed: {', '.join(sorted(allowed)) or 'none'})",
                status=403, code="action_forbidden",
            )
        body["template"] = resolved
    if max_cores and body.get("cores") and int(body["cores"]) > max_cores:
        raise TokenError(f"cores above the spawn cap ({max_cores})", status=403,
                         code="limit_exceeded")
    if max_memory and body.get("memory") and int(body["memory"]) > max_memory:
        raise TokenError(f"memory above the spawn cap ({max_memory} MiB)",
                         status=403, code="limit_exceeded")

    requested_ip = str(body.get("ip") or "").strip().lower()
    if requested_ip and requested_ip not in {"pool", "dhcp"}:
        # A fixed address is the operator's call: a pod that may pick any IP
        # could take the gateway's or another host's address on the bridge.
        raise TokenError(
            f"a spawn token cannot choose a fixed address ({body.get('ip')!r});"
            " use 'pool' or 'dhcp', or leave ip unset",
            status=403, code="action_forbidden",
        )

    prefix = f"{principal.instance}-"
    name = str(body.get("name") or "")
    if spawn_cfg.get("name_prefix", True) and not name.startswith(prefix):
        raise TokenError(
            f"a spawn token must name children {prefix!r} + suffix",
            status=400, code="invalid_argument",
        )


def _split(value: Any) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def constrain_token_issue(
    principal: Principal | None, body: dict[str, Any], *, db: Any, cfg: dict[str, Any]
) -> None:
    """Clamp a delegated ``POST /v1/tokens`` to the issuer's own rights.

    An agent token with the ``tokens`` action may mint tokens for the instances
    it owns (itself, its ``targets`` and the children it created), but never
    more power than it already holds::

        actions         subset of the issuer's actions (or ``*`` for ``*``;
                        an action the issuer can perform counts)
        targets         instances the issuer owns; ``*`` only from a ``*`` token
        spawn_profiles  subset of the issuer's spawn profiles
        spawn_gpu       only if the issuer may take a GPU itself
        spawn_volumes   subset of the issuer's spawn volumes
        spawn_templates subset of the issuer's spawn templates (resolved volids)
        max_children    at most the issuer's own allowance (no -1 upgrade)
        ttl             capped at the issuer's remaining lifetime

    The result is delegation without escalation: whatever the child can do, the
    issuer could already do, so revoking the parent still ends up as one entry
    point to shut down.
    """
    if principal is None or principal.admin:
        return
    spawn_cfg = (cfg.get("api") or {}).get("spawn") or {}
    requested = normalise_actions(body.get("actions"))
    if not principal.can("tokens"):
        raise TokenError(
            f"token for {principal.instance} has no 'tokens' action",
            status=403, code="action_forbidden",
        )
    if not principal.wildcard:
        extra = [action for action in requested if not principal.can(action)]
        if extra:
            raise TokenError(
                f"cannot grant {', '.join(extra)}: your own token does not have it",
                status=403, code="action_forbidden",
            )

    targets = _split(body.get("targets"))
    for target in targets:
        if target == WILDCARD:
            if not (principal.wildcard and WILDCARD in principal.targets):
                raise TokenError(
                    "only a token with targets '*' can delegate '*'",
                    status=403, code="action_forbidden",
                )
            continue
        row = db.get_instance(target)
        if row is None:
            raise TokenError(f"no such instance: {target}", status=404,
                             code="not_found")
        if not principal.owns(row):
            raise TokenError(
                f"cannot delegate {target}: your token does not own it",
                status=403, code="target_forbidden",
            )

    exec_targets = _split(body.get("exec_targets"))
    for target in exec_targets:
        if target == WILDCARD:
            if WILDCARD not in principal.exec_targets:
                raise TokenError(
                    "only a token with exec targets '*' can delegate '*'",
                    status=403, code="action_forbidden",
                )
            continue
        row = db.get_instance(target)
        if row is None:
            raise TokenError(f"no such instance: {target}", status=404,
                             code="not_found")
        if not principal.may_exec(row):
            raise TokenError(
                f"cannot delegate file/command access to {target}:"
                " your token cannot exec there either",
                status=403, code="target_forbidden",
            )

    profiles = _split(body.get("spawn_profiles"))
    if profiles:
        if not allows(requested, "create"):
            raise TokenError("spawn profiles need the 'create' action", status=400,
                             code="invalid_argument")
        if not principal.wildcard:
            extra = [p for p in profiles if p not in principal.spawn_profiles]
            if extra:
                raise TokenError(
                    f"cannot grant profile(s) {', '.join(extra)}:"
                    " your own token cannot spawn them",
                    status=403, code="action_forbidden",
                )
        allowed_profiles = [str(p) for p in spawn_cfg.get("allowed_profiles") or []]
        refused = [p for p in profiles if allowed_profiles and p not in allowed_profiles]
        if refused:
            raise TokenError(
                f"profile {refused[0]!r} is not allowed on this host",
                status=403, code="action_forbidden",
            )

    if body.get("spawn_gpu") not in (None, False, 0, "", "0", "false", "no"):
        if not principal.spawn_gpu or not bool(spawn_cfg.get("allow_gpu", False)):
            raise TokenError(
                "cannot grant a GPU you do not hold yourself", status=403,
                code="action_forbidden",
            )

    volumes = _split(body.get("spawn_volumes"))
    if volumes:
        if not allows(requested, "create"):
            raise TokenError("spawn volumes need the 'create' action", status=400,
                             code="invalid_argument")
        if not principal.wildcard:
            extra = [v for v in volumes if v not in principal.spawn_volumes]
            if extra:
                raise TokenError(
                    f"cannot grant volume(s) {', '.join(extra)}:"
                    " your own token does not hold them",
                    status=403, code="action_forbidden",
                )

    templates = _split(body.get("spawn_templates"))
    if templates:
        if not allows(requested, "create"):
            raise TokenError("spawn templates need the 'create' action",
                             status=400, code="invalid_argument")
        if not principal.wildcard:
            parent = {template_volid(cfg, t) for t in principal.spawn_templates}
            extra = [t for t in templates if template_volid(cfg, t) not in parent]
            if extra:
                raise TokenError(
                    f"cannot grant template(s) {', '.join(extra)}:"
                    " your own token cannot spawn them",
                    status=403, code="action_forbidden",
                )

    want_children = int(body.get("max_children") or 0)
    if principal.max_children:
        # The issuer is itself on a budget: no unlimited (-1) or above-budget
        # request. 0 is left to issue() so "-1 only" stays a 400 there.
        if want_children < 0 or want_children > principal.max_children:
            raise TokenError(
                f"max children must be between 1 and {principal.max_children}"
                " (your own allowance)",
                status=403, code="limit_exceeded",
            )

    expires = str(principal.token.get("expires_at") or "")
    if expires:
        try:
            parent_when = datetime.fromisoformat(expires)
        except ValueError:
            parent_when = None
        if parent_when is not None:
            remaining = int((parent_when - utcnow()).total_seconds())
            if remaining <= 0:
                raise TokenError("this token has expired", status=403,
                                 code="action_forbidden")
            ttl = parse_ttl(body.get("ttl"))
            if ttl == 0 or ttl > remaining:
                # A child token must never outlive the one that minted it.
                body["ttl"] = str(remaining)

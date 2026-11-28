"""REST API for mvm.

Standard library only: ``http.server``.  The same handlers are served on two
transports:

* **TCP** (``api.host:api.port``, plus ``api.agent_host`` for guests): every
  request needs ``Authorization: Bearer <token>`` - the admin token from
  ``token_file`` (default /etc/mvm/token, mode 0600) or a scoped agent token.
* **Unix socket** (``api.socket``, default /run/mvm/mvm.sock, root:mvm 0660):
  no secret at all.  The kernel reports the caller's uid (``SO_PEERCRED``);
  root and every user in ``api.socket_operators_file`` (or ``api.socket_groups``)
  are the operator, re-checked per request - so granting takes effect at once,
  without a re-login.  This is how a local admin runs ``mvm`` without sudo, and
  it is also the only transport for the interactive console (``mvm enter``),
  whose terminal file descriptors are handed to the daemon with ``SCM_RIGHTS``.

Responses are JSON; errors are JSON objects with an ``error`` key and a
non-200 status.

The API is cluster-aware: ``/v1/nodes`` reports every node, instances carry the
node they were placed on, and ``/v1/exec`` accepts any guest reference (mvm
instance name, PVE hostname, or VMID).

Pod-to-pod networking: ``/v1/names`` (name -> address, the managed
``/etc/hosts`` block), ``/v1/names/sync`` and ``/v1/exposures`` (a listener on
the bridge address that forwards into one pod).  Both are cluster-internal; the
API never publishes anything to the outside world.

Federation: ``GET /v1/providers`` reports the local provider plus every
configured remote one (with per-provider timeouts - an unreachable remote is
reported, never raised), and ``GET /v1/instances?provider=<name>`` reads one
provider (``all`` aggregates, with per-provider errors).  This API never proxies
mutations to another provider: a remote provider must not be able to make the
local node act, so mutations always run on this host only.
"""

from __future__ import annotations

import base64
import fcntl
import grp
import json
import os
import pwd
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import threading
import logging
import re
import select
import shlex
import shutil
import sys
import termios
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import __version__, agent as agent_mod, cpu as cpu_mod, gpu as gpu_mod
from . import tokens as tokens_mod
from .config import (
    ConfigError,
    LOCAL_PROVIDER_NAME,
    ensure_token_file,
    read_operators,
    read_token_file,
    socket_settings,
    write_operators,
)
from .db import Database, DbError
from .expose import ExposeError, Exposures
from . import session as session_mod
from . import update as update_mod
from .images import ImageError, Images
from .provision import ProvisionError, Provisioner
from .providers import (
    ProviderConfigError,
    ProviderError,
    ProviderRegistry,
    RemoteClient,
    local_status,
    probe_all,
    reconcile_remotes,
)
from .pve import PCT, Pve, PveError
from .reconcile import Reconciler
from .spaces import SpaceError, SpaceNotFound, Spaces
from .volumes import VolumeError, Volumes

LOG = logging.getLogger("mvm.api")

_REF = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


def _query_provider(query: dict[str, list[str]]) -> str:
    """``?provider=<name>`` from a parsed query string ('' when absent)."""
    values = query.get("provider") or []
    if not values:
        return ""
    return str(values[0]).strip()


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, re.Pattern[str], Callable[..., Any]]] = []

    def add(self, method: str, pattern: str, func: Callable[..., Any]) -> None:
        self.routes.append((method, re.compile(f"^{pattern}$"), func))

    def match(self, method: str, path: str) -> tuple[Callable[..., Any], dict[str, str]] | None:
        for route_method, pattern, func in self.routes:
            if route_method != method:
                continue
            match = pattern.match(path)
            if match:
                return func, match.groupdict()
        return None


class Api:
    """Request handlers.  One instance is shared; DB connections are per request."""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.token_path = str(cfg["token_file"])
        self.token = ensure_token_file(self.token_path)
        self.socket = socket_settings(cfg)
        # Internal port listeners live in this process (see mvm/expose.py).
        self._exposures: Exposures | None = None
        # Sessions live in their own processes; this is where they register.
        self.session_dir = str(
            (cfg.get("api") or {}).get("session_dir") or session_mod.DEFAULT_DIR
        )
        self.router = Router()
        self._register_routes()

    # -- routing -------------------------------------------------------
    def _register_routes(self) -> None:
        routes = self.router
        routes.add("GET", r"/v1/health", self.health)
        # Scoped agent tokens (see mvm/tokens.py). Token administration itself
        # is admin-only: an agent token can never mint or revoke tokens.
        routes.add("GET", r"/v1/auth/whoami", self.whoami)
        routes.add("GET", r"/v1/tokens", self.tokens_list)
        routes.add("POST", r"/v1/tokens", self.token_create)
        routes.add("DELETE", r"/v1/tokens/(?P<token_id>\d+)", self.token_revoke)
        routes.add("GET", r"/v1/providers", self.providers)
        routes.add("GET", r"/v1/nodes", self.nodes)
        routes.add("GET", r"/v1/cpu", self.cpu)
        routes.add("GET", r"/v1/gpus", self.gpus)
        routes.add("GET", r"/v1/ip-pool", self.ip_pool)
        routes.add("GET", r"/v1/profiles", self.profiles)
        routes.add("GET", r"/v1/guests", self.guests)
        routes.add("POST", r"/v1/exec", self.exec_guest)
        routes.add("POST", r"/v1/logs", self.guest_logs)
        # Served by the unix-socket handler (it needs the caller's terminal);
        # over TCP it only explains why it is unavailable.
        routes.add("POST", r"/v1/console", self.console_unavailable)
        routes.add(
            "POST",
            r"/v1/providers/(?P<provider>[a-z0-9][a-z0-9_-]{0,31})/forward",
            self.provider_forward,
        )
        routes.add("POST", r"/v1/instances", self.instance_create)
        routes.add("GET", r"/v1/instances", self.instances_list)
        routes.add("GET", rf"/v1/instances/(?P<name>{_REF})", self.instance_get)
        routes.add("DELETE", rf"/v1/instances/(?P<name>{_REF})", self.instance_delete)
        routes.add(
            "POST",
            rf"/v1/instances/(?P<name>{_REF})/(?P<action>start|stop|restart)",
            self.instance_power,
        )
        routes.add(
            "POST",
            rf"/v1/instances/(?P<name>{_REF})/exec",
            self.instance_exec,
        )
        routes.add(
            "POST",
            rf"/v1/instances/(?P<name>{_REF})/agent",
            self.instance_agent,
        )
        routes.add(
            "POST",
            rf"/v1/instances/(?P<name>{_REF})/gpu-mode",
            self.instance_gpu_mode,
        )
        routes.add("POST", r"/v1/volumes", self.volume_create)
        routes.add("POST", r"/v1/volumes/adopt", self.volume_adopt)
        routes.add("GET", r"/v1/volumes", self.volumes_list)
        routes.add("GET", rf"/v1/volumes/(?P<name>{_REF})", self.volume_get)
        routes.add("DELETE", rf"/v1/volumes/(?P<name>{_REF})", self.volume_delete)
        routes.add(
            "POST",
            rf"/v1/volumes/(?P<name>{_REF})/attach",
            self.volume_attach,
        )
        routes.add(
            "POST",
            rf"/v1/volumes/(?P<name>{_REF})/detach",
            self.volume_detach,
        )
        # Cua Spaces: one Space == one Proxmox LXC (see mvm/spaces.py).
        # The image routes are registered before /v1/spaces/{name} so "images"
        # is never parsed as a space name.
        routes.add("GET", r"/v1/spaces", self.spaces_list)
        routes.add("POST", r"/v1/spaces", self.space_create)
        routes.add("GET", r"/v1/spaces/images", self.spaces_images)
        routes.add("POST", r"/v1/spaces/images", self.space_image_build)
        routes.add("POST", r"/v1/spaces/autogrow", self.spaces_autogrow)
        routes.add(
            "POST",
            rf"/v1/spaces/(?P<name>{_REF})/volumes/(?P<action>attach|detach)",
            self.space_volume,
        )
        routes.add(
            "POST",
            rf"/v1/spaces/(?P<name>{_REF})/resize",
            self.space_resize,
        )
        routes.add("GET", rf"/v1/spaces/(?P<name>{_REF})", self.space_get)
        routes.add("DELETE", rf"/v1/spaces/(?P<name>{_REF})", self.space_delete)
        routes.add(
            "POST",
            rf"/v1/spaces/(?P<name>{_REF})/(?P<action>start|stop)",
            self.space_power,
        )
        routes.add("POST", rf"/v1/spaces/(?P<name>{_REF})/exec", self.space_exec)
        routes.add(
            "POST",
            rf"/v1/spaces/(?P<name>{_REF})/(?P<action>publish|unpublish)",
            self.space_publish,
        )
        routes.add(
            "GET", rf"/v1/spaces/(?P<name>{_REF})/endpoints", self.space_endpoints
        )
        routes.add("GET", r"/v1/update", self.update_check)
        routes.add("POST", r"/v1/update", self.update_apply)
        routes.add("GET", r"/v1/sessions", self.sessions_list)
        routes.add("POST", r"/v1/sessions", self.session_create)
        routes.add("DELETE", rf"/v1/sessions/(?P<session>{_REF})", self.session_delete)
        routes.add("POST", rf"/v1/sessions/(?P<session>{_REF})/attach",
                   self.session_attach)
        routes.add("GET", r"/v1/names", self.names_list)
        routes.add("POST", r"/v1/names/sync", self.names_sync)
        routes.add("GET", r"/v1/exposures", self.exposures_list)
        routes.add("POST", r"/v1/exposures", self.exposure_create)
        routes.add("DELETE", rf"/v1/exposures/(?P<name>{_REF})", self.exposure_delete)
        routes.add("POST", r"/v1/reconcile", self.reconcile)
        routes.add("POST", r"/v1/prune", self.prune)
        routes.add("GET", r"/v1/operations", self.operations)
        # Who may use the operator socket (operator-only; agent tokens have no
        # route for it, so `tokens.classify` never lets them in).
        routes.add("GET", r"/v1/operators", self.operators_list)
        routes.add("POST", r"/v1/operators", self.operator_add)
        routes.add("DELETE", r"/v1/operators/(?P<user>[A-Za-z0-9_.@-]{1,64}|\d+)",
                   self.operator_remove)

    # -- authentication ------------------------------------------------
    def is_operator(self, uid: int, user: str) -> bool:
        """May this local uid use the operator socket?

        Yes for root, for a user listed in the operators file (name or uid), and
        for a member of one of ``api.socket_groups``.  Both lists are read on
        every request, so adding or removing an operator takes effect at once -
        no re-login, no group to join.
        """
        if uid == 0:
            return True
        operators = self.socket.get("operators") or ""
        for entry in read_operators(operators):
            if entry == user or entry == str(uid):
                return True
        for group in self.socket.get("groups") or []:
            try:
                gid = grp.getgrnam(str(group)).gr_gid
            except KeyError:
                continue
            try:
                groups = set(os.getgrouplist(user, pwd.getpwnam(user).pw_gid))
            except KeyError:
                return False
            if gid in groups:
                return True
        return False

    def operator_reason(self, uid: int, user: str) -> str:
        operators = self.socket.get("operators") or "/etc/mvm/operators"
        groups = ", ".join(self.socket.get("groups") or []) or "(none)"
        return (f"uid {uid}({user}) is not an mvm operator on this host: add it"
                f" with `sudo mvm operator add {user}` (writes {operators})"
                f" or add the user to one of the groups {groups}")

    def peer_principal(self, peer: tuple[int, int, int] | None) -> Any:
        """Operator principal for a unix-socket peer, or None.

        ``peer`` is ``(pid, uid, gid)`` from ``SO_PEERCRED`` - filled in by the
        kernel, so a client cannot claim another user.
        """
        if not peer:
            return None
        uid = int(peer[1])
        try:
            account = pwd.getpwuid(uid)
        except KeyError:
            return None
        if not self.is_operator(uid, account.pw_name):
            return None
        return tokens_mod.Principal(admin=True, via="socket", uid=uid,
                                    user=account.pw_name)

    def handle(
        self, method: str, path: str, query: dict[str, list[str]],
        body: dict[str, Any], bearer: str = "",
        peer: tuple[int, int, int] | None = None,
    ) -> tuple[int, Any]:
        matched = self.router.match(method, path)
        if not matched:
            raise ApiError(404, f"no route for {method} {path}")
        func, params = matched
        self._guard_provider_scope(method, path, query)
        with Database.open(str(self.cfg["db_path"])) as db:
            principal = self.peer_principal(peer)
            if principal is None:
                admin_token = read_token_file(self.token_path) or self.token
                principal = tokens_mod.resolve(db, self.cfg, bearer, admin_token)
            if principal is None and peer is not None and not bearer:
                raise tokens_mod.TokenError(
                    self.operator_reason(int(peer[1]), _account_name(int(peer[1]))),
                    status=403, code="unauthenticated",
                )
            # Default deny: the admin token passes, an agent token must carry the
            # action for this route and own the instance it names.
            tokens_mod.authorize(
                principal, method=method, path=path, params=params, body=body,
                db=db, cfg=self.cfg,
            )
            if method == "POST" and path == "/v1/instances":
                tokens_mod.constrain_create(principal, body, db=db, cfg=self.cfg)
            if method == "POST" and path == "/v1/tokens":
                # A delegated token may mint tokens for its own sandbox only,
                # never with more power than it already holds.
                tokens_mod.constrain_token_issue(principal, body, db=db, cfg=self.cfg)
            pve = Pve(timeout=180)
            provisioner = Provisioner(self.cfg, db, pve)
            volumes = Volumes(self.cfg, db, pve)
            result = func(
                db=db,
                pve=pve,
                provisioner=provisioner,
                volumes=volumes,
                params=params,
                query=query,
                body=body,
                principal=principal,
            )
            if method != "GET" and principal is not None:
                # Audit trail: who changed what (the journal of mvm-api).
                LOG.info("%s %s by %s", method, path, principal.actor())
            if (
                method == "POST"
                and path == "/v1/instances"
                and principal is not None
                and not principal.admin
                and isinstance(result, tuple)
                and isinstance(result[1], dict)
            ):
                created = result[1].get("name")
                if created:
                    db.mark_created_by_token(str(created), principal.token_id)
                    db.record_op("instance.spawn", str(created), "ok",
                                 f"token_id={principal.token_id}"
                                 f" parent={principal.instance}")
            return result

    def _guard_provider_scope(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> None:
        """Keep remote providers read-only through this API.

        ``provider=`` is accepted for reads (``GET /v1/instances``) only.  A
        mutation that names another provider is rejected instead of being
        silently executed against the local node - a remote provider must never
        be able to make the local node act, and this API does not proxy
        mutations on someone else's behalf.
        """
        provider = _query_provider(query)
        if not provider or provider == LOCAL_PROVIDER_NAME:
            return
        if method == "GET" and path == "/v1/instances":
            return
        raise ApiError(
            400,
            f"provider={provider!r} is only supported for GET /v1/instances;"
            " mutations are never proxied through this API. Call the provider"
            " directly (mvm --provider NAME ...) instead.",
        )

    # -- helpers -------------------------------------------------------
    def _stdin_limit(self) -> int:
        """Cap on the *decoded* stdin payload, not on the base64 body text."""
        value = (self.cfg.get("api") or {}).get("max_stdin_bytes",
                                               8 * 1024 * 1024)
        return int(value)

    def _stdin_bytes(self, body: dict[str, Any]) -> bytes | None:
        """Decode the additive ``stdin_b64`` field; absent means 0.7.1 behaviour."""
        value = body.get("stdin_b64")
        if value is None:
            return None
        if not isinstance(value, str):
            raise ApiError(400, "stdin_b64 must be a base64 string")
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise ApiError(400, "stdin_b64 is not valid base64") from exc
        limit = self._stdin_limit()
        if len(raw) > limit:
            raise ApiError(413, f"stdin payload too large (limit {limit})")
        return raw

    @staticmethod
    def _require(body: dict[str, Any], key: str) -> Any:
        if key not in body or body[key] in (None, ""):
            raise ApiError(400, f"missing required field: {key}")
        return body[key]

    @staticmethod
    def _bool(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).lower() in {"1", "true", "yes", "on"}

    # -- endpoints -----------------------------------------------------
    def whoami(self, *, principal: Any = None, **_kwargs: Any) -> tuple[int, Any]:
        return 200, (principal.as_dict() if principal is not None
                     else {"kind": "anonymous"})

    def tokens_list(
        self, *, db: Database, principal: Any = None, **_kwargs: Any
    ) -> tuple[int, Any]:
        rows = []
        for row in db.list_tokens(include_revoked=True):
            if principal is not None and not principal.admin:
                owner = db.get_instance(str(row.get("instance") or ""))
                if owner is None or not principal.owns(owner):
                    continue
            view = dict(row)
            view.pop("token_hash", None)
            rows.append(view)
        return 200, {"tokens": rows}

    def token_create(
        self,
        *,
        db: Database,
        body: dict[str, Any],
        principal: Any = None,
        pve: Pve | None = None,
        **_kwargs: Any,
    ) -> tuple[int, Any]:
        instance = str(self._require(body, "instance"))
        row, plaintext = tokens_mod.issue(
            db,
            instance=instance,
            actions=body.get("actions"),
            targets=body.get("targets"),
            ttl=body.get("ttl"),
            spawn_profiles=body.get("spawn_profiles"),
            spawn_gpu=body.get("spawn_gpu") or False,
            spawn_volumes=body.get("spawn_volumes"),
            max_children=int(body.get("max_children") or 0),
            note=str(body.get("note") or ""),
            parent_token=int(getattr(principal, "token_id", 0) or 0),
        )
        view = dict(row)
        view.pop("token_hash", None)
        view["token"] = plaintext
        if self._bool(body.get("install"), False):
            try:
                view["installed"] = self._install_token(
                    db, pve or Pve(timeout=180), instance, plaintext)
            except Exception:
                # Never leave a live credential behind that nobody received.
                db.revoke_token(int(row["id"]))
                raise
        return 200, view

    def token_revoke(
        self, *, db: Database, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, Any]:
        token_id = int(params["token_id"])
        if not db.revoke_token(token_id):
            raise ApiError(404, f"no live token with id {token_id}")
        db.record_op("token.revoke", str(token_id), "ok")
        return 200, {"id": token_id, "revoked": True}

    def health(self, *, db: Database, pve: Pve, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        nodes = []
        pve_error = None
        pve_ok = True
        try:
            nodes = pve.nodes()
        except PveError as exc:
            pve_ok = False
            pve_error = str(exc)
        return 200, {
            "status": "ok" if pve_ok else "degraded",
            "service": "mvm-api",
            "version": __version__,
            "local_node": pve.local_node,
            "nodes": [
                {"node": row["node"], "status": row["status"]} for row in nodes
            ],
            "mode": str(self.cfg.get("nodes", "auto")),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "db": {"path": str(self.cfg["db_path"]), "counts": db.counts()},
            "pve": {
                "ok": pve_ok,
                "version": pve.pve_version(),
                "nodes": len(nodes),
                "error": pve_error,
            },
        }

    # -- providers -----------------------------------------------------
    def providers(
        self, *, db: Database, pve: Pve, **_kwargs: Any
    ) -> tuple[int, list[dict[str, Any]]]:
        """Configured providers with a live probe.

        The payload is a JSON array (not an object) because the web panel reads
        it as a list::

            [{"name": "local", "kind": "local", "reachable": true,
              "version": "0.3.0", "nodes": 1, "guests": 5, "error": null}, ...]

        Remote entries also carry ``url``.  Probing is bounded per provider, so
        an unreachable remote becomes ``reachable: false`` with a short error
        instead of blocking or raising.
        """

        def local_probe() -> dict[str, Any]:
            return local_status(self.cfg, db=db, pve=pve)

        return 200, probe_all(self.cfg, local_probe=local_probe)

    def nodes(self, *, provisioner: Provisioner, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, provisioner.nodes_overview()

    def gpus(self, *, provisioner: Provisioner, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, provisioner.gpus()

    def cpu(
        self, *, pve: Pve, query: dict[str, list[str]], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        """Per-core utilisation of the local node, sampled once a second.

        Proxmox has no per-core endpoint, so these numbers come from this
        host's own ``/proc/stat`` (see ``mvm/cpu.py``).  ``?node=`` naming a
        remote node is refused rather than answered from the local host, and
        ``?history=0`` drops the rolling series for clients that already hold a
        copy and only need the newest sample.
        """
        node = ((query.get("node") or [""])[0] or "").strip() or pve.local_node
        if node != pve.local_node:
            raise ApiError(
                400,
                "per-core CPU sampling is only available on the local node"
                f" ({pve.local_node}); {node} is remote",
            )
        if not cpu_mod.available():
            raise ApiError(503, "per-core CPU sampling needs /proc/stat on the API host")
        history = (query.get("history") or ["1"])[0].strip().lower() not in {
            "0", "false", "no", "off",
        }
        payload = cpu_mod.snapshot(history=history)
        payload["node"] = pve.local_node
        return 200, payload

    def profiles(self, *, provisioner: Provisioner, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {"profiles": provisioner.profiles()}

    def guests(self, *, provisioner: Provisioner, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, provisioner.infra_guests()

    def exec_guest(
        self, *, provisioner: Provisioner, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        reference = str(self._require(body, "guest"))
        command = body.get("command") or body.get("cmd")
        if isinstance(command, str):
            argv = shlex.split(command)
        elif isinstance(command, list) and command:
            argv = [str(part) for part in command]
        else:
            raise ApiError(400, "body must contain 'command' as a list or string")
        stdin = self._stdin_bytes(body)
        if stdin is None:
            return 200, provisioner.exec(
                reference, argv, timeout=int(body.get("timeout", 120))
            )
        return 200, provisioner.exec(
            reference, argv, timeout=int(body.get("timeout", 120)), stdin=stdin
        )

    def guest_logs(
        self, *, provisioner: Provisioner, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        """``pve-container@<vmid>`` journal of any guest (``mvm logs``)."""
        reference = str(self._require(body, "guest"))
        try:
            lines = int(body.get("lines", 100))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "lines must be an integer") from exc
        lines = max(1, min(lines, 10000))
        return 200, provisioner.logs(reference, lines=lines)

    def operators_list(self, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        rows = []
        for entry in read_operators(self.socket.get("operators") or ""):
            row: dict[str, Any] = {"entry": entry, "uid": None, "user": None}
            try:
                account = pwd.getpwuid(int(entry)) if entry.isdigit() else \
                    pwd.getpwnam(entry)
            except (KeyError, ValueError):
                row["note"] = "unknown user (kept as written)"
            else:
                row.update(uid=account.pw_uid, user=account.pw_name)
            rows.append(row)
        return 200, {
            "file": self.socket.get("operators") or "",
            "groups": self.socket.get("groups") or [],
            "operators": rows,
        }

    def operator_add(
        self, *, body: dict[str, Any], principal: Any = None, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        if principal is None or not principal.admin:
            raise ApiError(403, "only an operator can manage operators")
        entry = str(self._require(body, "user")).strip()
        try:
            account = pwd.getpwuid(int(entry)) if entry.isdigit() else \
                pwd.getpwnam(entry)
        except (KeyError, ValueError) as exc:
            raise ApiError(400, f"no such local user: {entry}") from exc
        path = self.socket.get("operators") or ""
        if not path:
            raise ApiError(
                400, "api.socket_operators_file is empty; set it (or use"
                     " api.socket_groups) to manage operators")
        entries = read_operators(path)
        if account.pw_name not in entries and str(account.pw_uid) not in entries:
            entries.append(account.pw_name)
            write_operators(path, entries)
            LOG.info("operator %s added by %s", account.pw_name,
                     principal.actor() if principal else "?")
        return 200, {"file": path, "user": account.pw_name,
                     "uid": account.pw_uid, "operators": entries}

    def operator_remove(
        self, *, params: dict[str, str], principal: Any = None, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        if principal is None or not principal.admin:
            raise ApiError(403, "only an operator can manage operators")
        entry = params["user"]
        path = self.socket.get("operators") or ""
        entries = read_operators(path)
        names = {entry}
        try:
            names.add(pwd.getpwuid(int(entry)).pw_name if entry.isdigit()
                      else pwd.getpwnam(entry).pw_name)
        except (KeyError, ValueError):
            pass
        kept = [item for item in entries if item not in names]
        if len(kept) == len(entries):
            raise ApiError(404, f"{entry} is not in {path}")
        write_operators(path, kept)
        LOG.info("operator %s removed by %s", entry,
                 principal.actor() if principal else "?")
        return 200, {"file": path, "removed": entry, "operators": kept}

    def console_unavailable(self, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        raise ApiError(
            400,
            "the interactive console is only served on the local unix socket"
            f" ({self.socket.get('path') or 'disabled'}): it needs the caller's"
            " terminal. Use POST /v1/exec for non-interactive commands.",
        )

    def console_open(
        self, peer: tuple[int, int, int] | None, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Authorize and resolve an interactive console request.

        Operator only: agent tokens never get a console.  Returns what the handler
        needs to start ``pct enter`` on the caller's terminal.
        """
        principal = self.peer_principal(peer)
        if principal is None:
            uid = int(peer[1]) if peer else -1
            raise tokens_mod.TokenError(
                "the console is for mvm operators only: "
                + self.operator_reason(uid, _account_name(uid)),
                status=403, code="action_forbidden",
            )
        reference = str(self._require(body, "guest"))
        term = str(body.get("term") or "")
        if not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", term):
            term = "xterm"
        with Database.open(str(self.cfg["db_path"])) as db:
            pve = Pve(timeout=60)
            guest = Provisioner(self.cfg, db, pve).resolve_guest(reference)
            node = str(guest["node"])
            if not pve.is_local(node):
                raise ApiError(
                    400,
                    f"guest {reference!r} is on node {node!r}; the console only"
                    f" reaches guests on this node ({pve.local_node}). Run mvm on"
                    f" {node}, or use `mvm exec` for single commands.",
                )
            info = {
                "guest": reference,
                "kind": guest["kind"],
                "name": guest["name"],
                "vmid": int(guest["vmid"]),
                "node": node,
                "term": term,
                "argv": [PCT, "enter", str(int(guest["vmid"]))],
                "dry_run": self._bool(body.get("dry_run"), False),
            }
            if not info["dry_run"]:
                label = f"{guest['name'] or guest['vmid']}@{node}"
                db.record_op("guest.enter", label, "ok",
                             f"kind={guest['kind']} vmid={guest['vmid']}"
                             f" by {principal.actor()}")
                LOG.info("console %s by %s", label, principal.actor())
        return info

    def provider_forward(
        self,
        *,
        params: dict[str, str],
        body: dict[str, Any],
        principal: Any = None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        """Relay one request to a remote provider with that provider's token.

        Lets a local operator drive remote providers without being able to
        read their token files (they stay root-only).  Operator only: agent
        tokens cannot reach this route (``tokens.classify`` does not list it).
        Nothing here acts on the local node.
        """
        if principal is None or not principal.admin:
            raise ApiError(403, "forwarding to a provider is operator-only")
        provider = ProviderRegistry.from_config(self.cfg).get(params["provider"])
        if provider.is_local:
            raise ApiError(400, "the local provider is not forwarded; call it directly")
        method = str(body.get("method") or "GET").upper()
        if method not in {"GET", "POST", "DELETE"}:
            raise ApiError(400, f"unsupported method {method!r}")
        path = str(self._require(body, "path"))
        if not re.fullmatch(r"/v1/[A-Za-z0-9_./?=&%,:-]*", path) or ".." in path:
            raise ApiError(400, f"invalid provider path {path!r}")
        timeout = body.get("timeout")
        payload = RemoteClient(provider).request(
            method, path, body.get("body"),
            timeout=float(timeout) if timeout not in (None, "") else None,
        )
        return 200, {"provider": provider.name, "payload": payload}

    def instance_gpu_mode(
        self, *, provisioner: Provisioner, params: dict[str, str],
        body: dict[str, Any], **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        """Switch an instance's GPU lease between shared and exclusive."""
        mode = str(self._require(body, "mode"))
        return 200, provisioner.set_gpu_mode(params["name"], mode)

    def instance_agent(
        self, *, db: Database, pve: Pve, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        """(Re)install the mvm CLI and its config inside a running instance."""
        try:
            return 200, agent_mod.install_cli(self.cfg, params["name"], db=db, pve=pve)
        except agent_mod.AgentError as exc:
            raise ApiError(400, str(exc)) from exc

    def _install_token(
        self, db: Database, pve: Pve, instance: str, token: str
    ) -> dict[str, Any]:
        """Write a freshly issued token + the CLI into a running local guest."""
        if not db.get_instance(instance):
            raise ApiError(404, f"no such instance: {instance}")
        try:
            return agent_mod.install_token(self.cfg, instance, token, db=db, pve=pve)
        except agent_mod.AgentError as exc:
            raise ApiError(400, str(exc)) from exc

    def instance_create(
        self,
        *,
        provisioner: Provisioner,
        body: dict[str, Any],
        principal: Any = None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        name = str(self._require(body, "name"))
        profile = str(self._require(body, "profile"))
        volumes: list[tuple[str, str]] = []
        raw_volumes = body.get("volumes") or []
        if not isinstance(raw_volumes, list):
            raise ApiError(400, "volumes must be a list")
        for item in raw_volumes:
            if isinstance(item, str):
                if ":" not in item:
                    raise ApiError(400, f"volume spec {item!r} must be name:/mount/path")
                volume_name, mount_path = item.split(":", 1)
                volumes.append((volume_name, mount_path))
            elif isinstance(item, dict):
                volumes.append(
                    (
                        str(self._require(item, "name")),
                        str(self._require(item, "mount_path")),
                    )
                )
            else:
                raise ApiError(400, "volume entries must be strings or objects")
        gpu_arg: str | None = None
        raw_gpu = body.get("gpu")
        want_gpu = False
        if isinstance(raw_gpu, bool):
            want_gpu = raw_gpu
        elif isinstance(raw_gpu, str):
            value = raw_gpu.strip()
            lowered = value.lower()
            if value and lowered not in {"none", "false", "0", "auto"}:
                gpu_arg = value
                want_gpu = True
            elif lowered == "auto":
                want_gpu = True
        if want_gpu and not gpu_arg:
            gpu_arg = "auto"
        result = provisioner.create(
            name,
            profile,
            template=body.get("template") or None,
            volumes=volumes,
            gpu_id=gpu_arg if want_gpu else None,
            cores=body.get("cores"),
            memory=body.get("memory"),
            ip=body.get("ip"),
            onboot=body.get("onboot"),
            tags=body.get("tags"),
            start=self._bool(body.get("start"), True),
            dry_run=self._bool(body.get("dry_run"), False),
            created_by_token=int(getattr(principal, "token_id", 0) or 0),
            gpu_mode=body.get("gpu_mode"),
        )
        return 200, result

    def instances_list(
        self,
        *,
        provisioner: Provisioner,
        query: dict[str, list[str]],
        principal: Any = None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        provider_name = _query_provider(query)
        scoped = principal is not None and not principal.admin

        def visible(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not scoped:
                return rows
            return [row for row in rows if principal.owns(row)]

        if not provider_name:
            # Unchanged local-only behaviour, filtered for agent tokens.
            return 200, {"instances": visible(provisioner.list_instances())}
        registry = ProviderRegistry.from_config(self.cfg)
        if provider_name == "all":
            instances: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            for provider in registry.all():
                try:
                    rows = (
                        provisioner.list_instances()
                        if provider.is_local
                        else RemoteClient(provider).list_instances()
                    )
                except (ProviderError, PveError) as exc:
                    errors.append({"provider": provider.name, "error": str(exc)})
                    continue
                for row in visible(rows):
                    entry = dict(row)
                    entry["provider"] = provider.name
                    instances.append(entry)
            return 200, {"instances": instances, "errors": errors}
        provider = registry.get(provider_name)
        rows = (
            provisioner.list_instances()
            if provider.is_local
            else RemoteClient(provider).list_instances()
        )
        return 200, {
            "instances": [dict(row, provider=provider.name) for row in visible(rows)]
        }

    def instance_get(
        self, *, provisioner: Provisioner, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        return 200, provisioner.inspect(params["name"])

    def instance_delete(
        self,
        *,
        provisioner: Provisioner,
        params: dict[str, str],
        query: dict[str, list[str]],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        dry_run = self._bool((query.get("dry_run") or ["false"])[0], False)
        force = self._bool((query.get("force") or ["false"])[0], False)
        return 200, provisioner.destroy(params["name"], dry_run=dry_run, force=force)

    def instance_power(
        self,
        *,
        provisioner: Provisioner,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        action = params["action"]
        if action == "start":
            return 200, provisioner.start(params["name"])
        if action == "stop":
            return 200, provisioner.stop(params["name"])
        return 200, provisioner.restart(params["name"])

    def instance_exec(
        self,
        *,
        provisioner: Provisioner,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        command = body.get("command") or body.get("cmd")
        if isinstance(command, str):
            argv = shlex.split(command)
        elif isinstance(command, list) and command:
            argv = [str(part) for part in command]
        else:
            raise ApiError(400, "body must contain 'command' as a list or string")
        stdin = self._stdin_bytes(body)
        if stdin is None:
            return 200, provisioner.exec(
                params["name"], argv, timeout=int(body.get("timeout", 120))
            )
        return 200, provisioner.exec(
            params["name"], argv, timeout=int(body.get("timeout", 120)),
            stdin=stdin,
        )

    def volume_create(
        self, *, volumes: Volumes, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        name = str(self._require(body, "name"))
        return 200, volumes.create(name)

    def volume_adopt(
        self, *, volumes: Volumes, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        source = str(self._require(body, "source"))
        return 200, volumes.adopt(
            source,
            name=str(body.get("name") or ""),
        )

    def volumes_list(self, *, volumes: Volumes, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {"volumes": volumes.list()}

    def volume_get(
        self, *, volumes: Volumes, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        return 200, volumes.inspect(params["name"])

    def volume_delete(
        self,
        *,
        volumes: Volumes,
        params: dict[str, str],
        query: dict[str, list[str]],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        force = self._bool((query.get("force") or ["false"])[0], False)
        keep = self._bool((query.get("keep_directory") or ["false"])[0], False)
        return 200, volumes.remove(params["name"], force=force, keep_directory=keep)

    def ip_pool(self, *, provisioner: Provisioner, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, provisioner.ip_pool_report()

    def volume_attach(
        self,
        *,
        volumes: Volumes,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        return 200, volumes.attach(
            params["name"],
            str(self._require(body, "instance")),
            body.get("mount_path") or None,
            no_restart=self._bool(body.get("no_restart"), False),
            shared=self._bool(body.get("shared"), False),
        )

    def volume_detach(
        self,
        *,
        volumes: Volumes,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        instance = body.get("instance")
        return 200, volumes.detach(
            params["name"],
            str(instance) if instance else None,
            no_restart=self._bool(body.get("no_restart"), False),
        )

    # -- Cua Spaces ----------------------------------------------------
    def spaces_list(
        self, *, db: Database, pve: Pve, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        return 200, {"spaces": spaces.list()}

    def space_get(
        self, *, db: Database, pve: Pve, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        return 200, spaces.get(params["name"])

    def space_create(
        self, *, db: Database, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        env = body.get("env") or {}
        if not isinstance(env, dict):
            raise ApiError(400, "env must be an object")
        ports = body.get("ports")
        if ports is not None and not isinstance(ports, list):
            raise ApiError(400, "ports must be a list of integers")
        raw_volumes = body.get("volumes") or []
        if not isinstance(raw_volumes, list):
            raise ApiError(400, "volumes must be a list")
        volumes: list[tuple[str, str]] = []
        for item in raw_volumes:
            if isinstance(item, str):
                name_part, _, mount = item.partition(":")
                volumes.append((name_part, mount or "/workspace"))
            elif isinstance(item, dict):
                volumes.append((str(self._require(item, "name")),
                                str(item.get("mount_path") or "/workspace")))
            else:
                raise ApiError(400, "volume entries must be strings or objects")
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        result = spaces.create(
            str(self._require(body, "name")),
            image=body.get("image") or None,
            cpus=body.get("cpus"),
            memory_mb=body.get("memory_mb"),
            disk_gb=body.get("disk_size_gb") or body.get("disk_gb"),
            env={str(key): str(value) for key, value in env.items()},
            volumes=volumes or None,
            ports=[int(port) for port in ports] if ports else None,
            ready_timeout_secs=body.get("ready_timeout_secs"),
            dry_run=self._bool(body.get("dry_run"), False),
        )
        return 200, result

    def space_power(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        if params["action"] == "start":
            return 200, spaces.start(params["name"])
        return 200, spaces.stop(params["name"])

    def space_delete(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        query: dict[str, list[str]],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        force = self._bool((query.get("force") or ["true"])[0], True)
        return 200, spaces.delete(params["name"], force=force)

    def space_endpoints(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        return 200, spaces.endpoint(params["name"])

    def space_exec(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        command = body.get("argv") or body.get("command") or body.get("cmd")
        if isinstance(command, str):
            argv = shlex.split(command)
        elif isinstance(command, list) and command:
            argv = [str(part) for part in command]
        else:
            raise ApiError(400, "body must contain 'argv' as a list or string")
        env = body.get("env") or {}
        if not isinstance(env, dict):
            raise ApiError(400, "env must be an object")
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        result = spaces.exec(
            params["name"],
            argv,
            env={str(key): str(value) for key, value in env.items()} or None,
            timeout=int(body.get("timeout", 120)),
            user=body.get("user") or None,
        )
        return 200, {
            "exit_code": int(result.get("returncode", 1)),
            "stdout_b64": base64.b64encode(
                (result.get("stdout") or "").encode("utf-8")
            ).decode("ascii"),
            "stderr_b64": base64.b64encode(
                (result.get("stderr") or "").encode("utf-8")
            ).decode("ascii"),
        }

    def space_publish(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        if params["action"] == "publish":
            return 200, spaces.publish(params["name"])
        return 200, spaces.unpublish(params["name"])

    def space_volume(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        volume = str(self._require(body, "volume"))
        if params["action"] == "attach":
            return 200, spaces.attach_volume(
                params["name"], volume,
                body.get("mount_path") or None,
                read_only=self._bool(body.get("read_only"), False),
                no_restart=self._bool(body.get("no_restart"), False),
            )
        return 200, spaces.detach_volume(
            params["name"], volume,
            no_restart=self._bool(body.get("no_restart"), False),
        )

    def spaces_autogrow(
        self, *, db: Database, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        return 200, spaces.autogrow(dry_run=self._bool(body.get("dry_run"), False))

    def space_resize(
        self,
        *,
        db: Database,
        pve: Pve,
        params: dict[str, str],
        body: dict[str, Any],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        spaces = Spaces(self.cfg, db, pve, log=LOG.warning)
        return 200, spaces.resize(
            params["name"],
            disk_gb=body.get("disk_gb"),
            grow_gb=body.get("grow_gb"),
            dry_run=self._bool(body.get("dry_run"), False),
        )

    def spaces_images(
        self, *, db: Database, pve: Pve, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        images = Images(self.cfg, db, pve, log=LOG.warning)
        from .config import spaces_settings

        settings = spaces_settings(self.cfg)
        return 200, {
            "images": images.list(),
            "offered": settings["images"],
            "default": settings["default_image"],
        }

    def space_image_build(
        self, *, db: Database, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        images = Images(self.cfg, db, pve, log=LOG.warning)
        reference = str(self._require(body, "reference"))
        return 200, images.build(
            reference, force=self._bool(body.get("force"), False)
        )

    # -- updates -------------------------------------------------------
    def update_check(self, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        repo = str((self.cfg.get("update") or {}).get("repo")
                   or update_mod.REPO_DEFAULT)
        try:
            prepared = update_mod.plan(repo=repo)
        except update_mod.UpdateError as exc:
            raise ApiError(400, str(exc)) from exc
        prepared.pop("release", None)
        return 200, prepared

    def update_apply(
        self, *, body: dict[str, Any], principal: Any = None, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        if principal is None or not principal.admin:
            raise ApiError(403, "only an operator can update the control plane")
        repo = str((self.cfg.get("update") or {}).get("repo")
                   or update_mod.REPO_DEFAULT)
        try:
            if self._bool(body.get("rollback"), False):
                result = update_mod.rollback(restart=True)
            else:
                result = update_mod.apply(
                    repo=repo, version=body.get("version") or None,
                    restart=not self._bool(body.get("no_restart"), False),
                )
        except update_mod.UpdateError as exc:
            raise ApiError(400, str(exc)) from exc
        LOG.info("update %s by %s", result, principal.actor())
        return 200, result

    # -- persistent sessions -------------------------------------------
    def sessions_list(self, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {"sessions": session_mod.list_sessions(self.session_dir)}

    def session_create(
        self, *, db: Database, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        """Start a shell (or one command) that outlives this request."""
        instance = str(self._require(body, "instance"))
        row = db.get_instance(instance)
        if row is None:
            raise ApiError(404, f"no such instance: {instance}")
        node = str(row.get("node") or Pve().local_node)
        if not Pve().is_local(node):
            raise ApiError(
                400, f"{instance} runs on {node}; sessions need the node it runs on")
        if Pve().status(node, int(row["vmid"])) != "running":
            raise ApiError(409, f"{instance} is not running; start it first")
        command = str(body.get("command") or "")
        try:
            rows = int(body.get("rows") or 24)
            cols = int(body.get("cols") or 80)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "rows/cols must be integers") from exc
        session_id = session_mod.new_id()
        try:
            state = session_mod.spawn(
                self.cfg, session_id=session_id, vmid=int(row["vmid"]),
                node=node, instance=instance, command=command,
                directory=self.session_dir, rows=rows, cols=cols,
            )
        except session_mod.SessionError as exc:
            raise ApiError(400, str(exc)) from exc
        db.record_op("session.create", instance, "ok",
                     f"id={session_id} command={command or 'shell'}")
        return 200, state

    def session_delete(
        self, *, db: Database, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        try:
            state = session_mod.kill_session(params["session"], self.session_dir)
        except session_mod.SessionError as exc:
            raise ApiError(404, str(exc)) from exc
        db.record_op("session.kill", str(state.get("instance") or ""), "ok",
                     f"id={state.get('id')}")
        return 200, state

    def session_attach_target(self, name: str) -> dict[str, Any]:
        try:
            return session_mod.find_session(name, self.session_dir)
        except session_mod.SessionError as exc:
            raise ApiError(404, str(exc)) from exc

    def session_attach(
        self, *, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        state = self.session_attach_target(params["session"])
        # The handler takes over from here (see the unix-socket path).
        return 200, {"attach": True, **state}

    # -- pod-to-pod names and internal ports ---------------------------
    def names_list(
        self, *, provisioner: Provisioner, **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        entries = provisioner.guest_names()
        return 200, {
            "entries": entries,
            "suffix": "mvm",
            "fqdn": {name: f"{name}.mvm" for name in entries},
        }

    def names_sync(
        self, *, provisioner: Provisioner, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        name = str(body.get("name") or "").strip() or None
        return 200, provisioner.sync_names(name)

    def exposures(self, *, pve: Pve) -> Exposures:
        if self._exposures is None:
            # No shared sqlite handle: the registry opens its own connection per
            # operation, because request handlers run on different threads.
            self._exposures = Exposures(self.cfg, str(self.cfg["db_path"]), pve)
        return self._exposures

    def exposures_list(self, *, pve: Pve, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        return 200, {"exposures": self.exposures(pve=pve).list()}

    def exposure_create(
        self, *, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        registry = self.exposures(pve=pve)
        name = str(self._require(body, "name"))
        instance = str(self._require(body, "instance"))
        try:
            guest_port = int(self._require(body, "guest_port"))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "guest_port must be an integer") from exc
        listen = body.get("listen_port")
        try:
            listen_port = int(listen) if listen not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "listen_port must be an integer") from exc
        if not (1 <= guest_port <= 65535):
            raise ApiError(400, "guest_port must be 1-65535")
        if listen_port is not None and not (1 <= listen_port <= 65535):
            raise ApiError(400, "listen_port must be 1-65535")
        return 200, registry.add(name, instance, guest_port,
                                 listen_port=listen_port)

    def exposure_delete(
        self, *, pve: Pve, params: dict[str, str], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        return 200, self.exposures(pve=pve).remove(params["name"])

    def reconcile(
        self, *, db: Database, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        reconciler = Reconciler(self.cfg, db, pve)
        fix = self._bool(body.get("fix"), False)
        report = reconciler.run(fix=fix)
        if fix:
            provisioner = Provisioner(self.cfg, db, pve)
            # Names are a convenience layer that must follow instance changes.
            try:
                report["names"] = provisioner.sync_names()
            except Exception as exc:  # noqa: BLE001 - never break reconcile
                report["names"] = {"error": str(exc)}
            # Pods carry their own copy of the CLI: keep it on this version.
            try:
                report["guest_cli"] = provisioner.refresh_guest_cli()
            except Exception as exc:  # noqa: BLE001
                report["guest_cli"] = {"error": str(exc)}
        # Remote providers are ignored unless explicitly opted in, so the local
        # reconcile keeps reporting exactly its own node by default.
        if self._bool(body.get("include_remote"), False):
            report["remote"] = reconcile_remotes(
                self.cfg, fix=self._bool(body.get("fix"), False)
            )
        return 200, report

    def prune(
        self, *, provisioner: Provisioner, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        """Destroy mvm-named guests with no database row (operator only)."""
        return 200, provisioner.prune_orphans(
            dry_run=self._bool(body.get("dry_run"), True),
            force=self._bool(body.get("force"), False),
            include_running=self._bool(body.get("include_running"), False),
        )

    def operations(
        self, *, db: Database, query: dict[str, list[str]], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        try:
            limit = int((query.get("limit") or ["100"])[0])
        except ValueError as exc:
            raise ApiError(400, "limit must be an integer") from exc
        limit = max(1, min(limit, 1000))
        return 200, {"operations": db.list_operations(limit)}


ERROR_STATUS = {
    ValueError: 400,
    TypeError: 400,
    # Specific first: ProviderConfigError is a ProviderError subclass.
    ProviderConfigError: 400,
    SpaceNotFound: 404,
    SpaceError: 400,
    ImageError: 400,
    ExposeError: 400,
    session_mod.SessionError: 400,
    update_mod.UpdateError: 400,
    ProvisionError: 400,
    VolumeError: 400,
    gpu_mod.GpuError: 400,
    ConfigError: 400,
    DbError: 500,
    PveError: 502,
    ProviderError: 502,
}


def make_handler(api: Api) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"mvm-api/{__version__}"
        protocol_version = "HTTP/1.1"
        max_body = int((api.cfg.get("api") or {}).get("max_body_bytes", 1048576))

        # -- plumbing --------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            LOG.info("%s - %s", self.address_string(), fmt % args)

        def _peer(self) -> tuple[int, int, int] | None:
            """Kernel-reported (pid, uid, gid) of the caller; None over TCP."""
            return None

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if status == 413:
                self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

        def _bearer(self) -> str:
            """The supplied bearer token ('' when the header is absent/malformed).

            Validation happens in ``Api.handle`` so the same code path resolves
            admin and agent tokens from the database.
            """
            header = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not header.startswith(prefix):
                return ""
            return header[len(prefix):].strip()

        def _read_body(self, limit: int | None = None) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise ApiError(400, "invalid Content-Length") from exc
            cap = self.max_body if limit is None else max(self.max_body, limit)
            if length > cap:
                # Drain the body before replying.  Closing the socket while the
                # client is still writing turns our 413 into a bare Broken pipe.
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                raise ApiError(413, f"request body too large (limit {cap})")
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApiError(400, f"invalid JSON body: {exc}") from exc
            if body is None:
                return {}
            if not isinstance(body, dict):
                raise ApiError(400, "JSON body must be an object")
            return body

        def _dispatch(self, method: str) -> None:
            started = time.time()
            try:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                query = parse_qs(parsed.query)
                body_cap = None
                if method == "POST" and (path == "/v1/exec" or
                                         re.fullmatch(r"/v1/instances/[^/]+/exec", path)):
                    # max_stdin_bytes counts decoded bytes; base64 expands them
                    # by 4/3, plus a small margin for the JSON envelope.  The
                    # handler still checks the decoded length itself.
                    payload_limit = api._stdin_limit()
                    body_cap = ((payload_limit + 2) // 3) * 4 + 4096
                body = (self._read_body(body_cap)
                        if method in {"POST", "PUT", "PATCH"} else {})
                peer = self._peer()
                if method == "POST" and path == "/v1/console" and peer is not None:
                    self._console(peer, body)
                    return
                match = re.fullmatch(r"/v1/sessions/(?P<name>[^/]+)/attach", path)
                if method == "POST" and match:
                    self._session_attach(peer, match.group("name"))
                    return
                status, payload = api.handle(method, path, query, body,
                                             bearer=self._bearer(), peer=peer)
                self._send(status, payload)
            except tokens_mod.TokenError as exc:
                self._send(exc.status, {"error": str(exc), "code": exc.code})
            except ApiError as exc:
                self._send(exc.status, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001 - API must never 500 silently
                mapped = None
                for exc_type, status in ERROR_STATUS.items():
                    if isinstance(exc, exc_type):
                        mapped = status
                        break
                if mapped:
                    self._send(mapped, {"error": str(exc)})
                else:
                    LOG.error("unhandled error on %s %s: %s", method, self.path,
                              traceback.format_exc().strip().splitlines()[-1])
                    LOG.debug("%s", traceback.format_exc())
                    self._send(500, {"error": f"internal error: {exc}"})
            finally:
                LOG.info(
                    "%s %s -> %.0fms",
                    method,
                    self.path,
                    (time.time() - started) * 1000,
                )

        # -- persistent sessions (unix socket only) ----------------------
        def _session_attach(self, peer: tuple[int, int, int] | None,
                            name: str) -> None:
            """Hijack the connection: raw framed bytes to/from the holder.

            Like `docker exec -it`: after a normal 200 + JSON header, the
            connection stops being HTTP and carries the terminal stream.
            """
            if peer is None or api.peer_principal(peer) is None:
                raise tokens_mod.TokenError(
                    "attaching to a session needs the local operator socket",
                    status=403, code="action_forbidden",
                )
            state = api.session_attach_target(name)
            sock_path = os.path.join(api.session_dir, f"{state['id']}.sock")
            try:
                holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                holder.connect(sock_path)
            except OSError as exc:
                raise ApiError(404, f"session {state['id']} is gone: {exc}") from exc
            self.close_connection = True
            self._send(200, {"attach": True, **state})
            try:
                _relay(self.connection, holder)
            finally:
                try:
                    holder.close()
                except OSError:
                    pass

        # -- interactive console (unix socket only) ----------------------
        def _console(self, peer: tuple[int, int, int], body: dict[str, Any]) -> None:
            """``mvm enter``: run ``pct enter`` on the caller's own terminal.

            Protocol (after the normal JSON request/response):

            1. the client sends one byte with its stdin/stdout/stderr attached
               as ``SCM_RIGHTS`` ancillary data;
            2. the daemon starts ``pct enter <vmid>`` on those descriptors in a
               new session, and closes its copies;
            3. the client may send ``winch\n`` lines (terminal resized); the
               daemon forwards SIGWINCH to the console's process group;
            4. when the console exits the daemon sends ``exit <code>\n``.  If the
               client disconnects first, the console is hung up and killed.

            Nothing is proxied: bytes flow between the terminal and the
            container directly, so there is no extra latency and no buffering.
            """
            info = api.console_open(peer, body)
            self.close_connection = True
            self._send(200, {k: v for k, v in info.items() if k != "argv"})
            if info.get("dry_run"):
                return
            conn = self.connection
            conn.settimeout(30)
            try:
                data, fds, _flags, _addr = socket.recv_fds(conn, 64, 3)
            except (OSError, socket.timeout) as exc:
                LOG.warning("console: no terminal received from the client: %s", exc)
                return
            if len(fds) != 3 or not data:
                for fd in fds:
                    os.close(fd)
                LOG.warning("console: client sent %d descriptors, expected 3", len(fds))
                return
            pending = data[1:]
            env = {
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "TERM": str(info.get("term") or "xterm"),
                "LANG": "C.UTF-8",
            }
            try:
                session = ConsoleSession.start(info["argv"], env, fds)
            except OSError as exc:
                try:
                    os.write(fds[2], f"mvm: cannot start the console: {exc}\n".encode())
                except OSError:
                    pass
                for fd in fds:
                    os.close(fd)
                self._console_exit(conn, 127)
                return
            try:
                code = session.run(conn, pending)
            finally:
                session.close()
            self._console_exit(conn, code)

        @staticmethod
        def _console_exit(conn: socket.socket, code: int) -> None:
            try:
                conn.sendall(f"exit {int(code)}\n".encode())
            except OSError:
                pass

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


class ConsoleSession:
    """One ``pct enter`` running for a client whose stdio we received.

    ``lxc-attach`` (what ``pct enter`` runs) relays the guest's terminal to its
    *controlling terminal* (``/dev/tty``), not to stdin/stdout.  The daemon has
    none, and it must not steal the caller's (that would detach the caller's
    own shell from it).  So when the caller has a terminal, the console gets a
    fresh pty as its controlling terminal, and the daemon relays bytes between
    that pty and the caller's terminal (which the client has put in raw mode),
    copying the window size on start and on every ``winch``.  Without a
    terminal (piped input) the descriptors are handed over as they are.
    """

    def __init__(self, proc: subprocess.Popen, fds: list[int], master: int | None):
        self.proc = proc
        self.fds = fds
        self.master = master

    @classmethod
    def start(cls, argv: list[str], env: dict[str, str], fds: list[int]) -> "ConsoleSession":
        if not os.isatty(fds[0]):
            proc = subprocess.Popen(argv, stdin=fds[0], stdout=fds[1], stderr=fds[2],
                                    env=env, start_new_session=True, close_fds=True)
            return cls(proc, fds, None)
        master, slave = os.openpty()
        try:
            _copy_winsize(fds[0], slave)
            # setsid(1) --ctty: new session with the pty as controlling terminal
            # (no preexec_fn: this daemon is multi-threaded).
            setsid = shutil.which("setsid") or "/usr/bin/setsid"
            proc = subprocess.Popen([setsid, "--ctty", *argv], stdin=slave, stdout=slave,
                                    stderr=slave, env=env, close_fds=True)
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        return cls(proc, fds, master)

    def close(self) -> None:
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None

    def _exit_code(self) -> int:
        code = self.proc.wait()
        return 128 - code if code < 0 else code

    def _hangup(self) -> int:
        """The client is gone: hang the console up, then make sure it is gone."""
        for sig, grace in ((signal.SIGHUP, 3.0), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(self.proc.pid, sig)
            except OSError:
                pass
            try:
                self.proc.wait(timeout=grace)
                return self._exit_code()
            except subprocess.TimeoutExpired:
                continue
        return 137

    def _winch(self) -> None:
        if self.master is not None:
            _copy_winsize(self.fds[0], self.master)  # the kernel signals the console
            return
        try:
            os.killpg(self.proc.pid, signal.SIGWINCH)
        except OSError:
            pass

    def run(self, conn: socket.socket, pending: bytes) -> int:
        """Relay until the console exits; returns its exit code."""
        control = pending
        tty_in = self.fds[0] if self.master is not None else None
        out = self.fds[1]
        master = self.master
        while True:
            while b"\n" in control:
                line, control = control.split(b"\n", 1)
                if line.strip() == b"winch":
                    self._winch()
            if master is None and self.proc.poll() is not None:
                return self._exit_code()
            watch = [conn] + [fd for fd in (master, tty_in) if fd is not None]
            try:
                ready, _, _ = select.select(watch, [], [], 0.25)
            except InterruptedError:
                continue
            if master is not None and master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:  # EIO: every holder of the pty slave is gone
                    data = b""
                if not data:
                    master = None
                    tty_in = None
                    continue
                try:
                    _write_all(out, data)
                except OSError:
                    return self._hangup()
            if tty_in is not None and tty_in in ready:
                try:
                    data = os.read(tty_in, 65536)
                except OSError:
                    data = b""
                if not data:
                    tty_in = None  # caller's terminal closed; conn EOF follows
                elif master is not None:
                    try:
                        _write_all(master, data)
                    except OSError:
                        pass
            if conn in ready:
                try:
                    chunk = conn.recv(256)
                except OSError:
                    chunk = b""
                if not chunk:
                    return self._hangup()
                control += chunk


def _relay(client: socket.socket, holder: socket.socket) -> None:
    """Pump bytes between the hijacked connection and a session holder."""
    client.setblocking(False)
    holder.setblocking(False)
    open_ends = {client, holder}
    while open_ends:
        try:
            ready, _, _ = select.select(list(open_ends), [], [], 0.5)
        except InterruptedError:
            continue
        if not ready:
            continue
        for src in ready:
            dst = holder if src is client else client
            try:
                chunk = src.recv(65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                chunk = b""
            if not chunk:
                open_ends.discard(src)
                continue
            try:
                dst.sendall(chunk)
            except OSError:
                open_ends.discard(dst)


def _account_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return "?"


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _copy_winsize(src: int, dst: int) -> None:
    try:
        size = fcntl.ioctl(src, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(dst, termios.TIOCSWINSZ, size)
    except OSError:
        pass


def make_unix_handler(api: Api) -> type[BaseHTTPRequestHandler]:
    base = make_handler(api)

    class UnixHandler(base):  # type: ignore[valid-type,misc]
        _peer_cred: tuple[int, int, int] | None = None

        def _peer(self) -> tuple[int, int, int] | None:
            if self._peer_cred is None:
                try:
                    raw = self.connection.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    self._peer_cred = struct.unpack("3i", raw)
                except OSError:
                    return None
            return self._peer_cred

        def address_string(self) -> str:
            peer = self._peer()
            return f"unix:uid={peer[1]}" if peer else "unix"

    return UnixHandler


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


def bind_unix_socket(
    path: str, handler: type[BaseHTTPRequestHandler], *, group: str, mode: int
) -> UnixHTTPServer:
    """Create the operator socket: ``root:<group>`` with ``mode`` (0660).

    The socket is created under a restrictive umask and only then opened up to
    the group, so there is no window in which other users can connect.  A
    stale socket from a crashed daemon is replaced; a live one is not.
    """
    parent = os.path.dirname(path) or "/"
    os.makedirs(parent, mode=0o755, exist_ok=True)
    parent_info = os.stat(parent)
    if parent_info.st_mode & 0o022 and not parent_info.st_mode & stat.S_ISVTX:
        # Someone else could swap the socket for something of theirs between
        # bind() and chmod().  /run/mvm (systemd RuntimeDirectory) is 0755.
        raise OSError(f"{parent} is writable by other users; put api.socket in a"
                      " directory only root can write (default /run/mvm)")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISSOCK(info.st_mode):
            raise OSError(f"{path} exists and is not a socket; refusing to replace it")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            probe.connect(path)
            in_use = True
        except OSError:
            in_use = False
        finally:
            probe.close()
        if in_use:
            raise OSError(f"{path} is in use (another mvm-api is running)")
        os.unlink(path)
    old_umask = os.umask(0o177)
    try:
        server = UnixHTTPServer(path, handler)
    finally:
        os.umask(old_umask)
    gid = -1
    if group:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            LOG.warning("api.socket_groups: %r does not exist; ignoring it", group)
    try:
        os.chown(path, -1, gid)
        os.chmod(path, mode)
    except OSError:
        server.server_close()
        os.unlink(path)
        raise
    return server


def serve(cfg: dict[str, Any], *, host: str | None = None, port: int | None = None) -> None:
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    api_cfg = cfg.get("api") or {}
    host = host or str(api_cfg.get("host", "127.0.0.1"))
    port = int(port or api_cfg.get("port", 8787))
    api = Api(cfg)
    handler = make_handler(api)
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    LOG.info(
        "mvm-api %s listening on http://%s:%d (nodes=%s local=%s token=%s)",
        __version__,
        host,
        port,
        cfg.get("nodes", "auto"),
        Pve().local_node,
        api.token_path,
    )
    extra_servers: list[Any] = []

    # Internal port listeners belong to this process: restore them now.
    try:
        registry = Exposures(cfg, str(cfg["db_path"]), Pve(timeout=60))
        restored = registry.start_all()
        api._exposures = registry
        if restored["started"]:
            LOG.info("exposures listening: %s", ", ".join(restored["started"]))
        for item in restored["failed"]:
            LOG.error("exposure %s failed: %s", item["name"], item["error"])
    except Exception as exc:  # noqa: BLE001 - the API must still serve
        LOG.error("cannot restore exposures: %s", exc)

    def background(srv: Any) -> None:
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5},
                         daemon=True).start()
        extra_servers.append(srv)

    # The operator socket: local admins authenticate by uid, no token needed.
    sock = api.socket
    if sock["path"]:
        try:
            unix = bind_unix_socket(sock["path"], make_unix_handler(api),
                                    group=(sock["groups"] or [""])[0],
                                    mode=sock["mode"])
        except OSError as exc:
            LOG.error("cannot bind the operator socket %s: %s", sock["path"], exc)
        else:
            background(unix)
            LOG.info("mvm-api also listening on unix:%s (mode %04o, operators=%s,"
                     " groups=%s)", sock["path"],
                     stat.S_IMODE(os.stat(sock["path"]).st_mode),
                     sock["operators"] or "-", ",".join(sock["groups"]) or "-")
    # A second listener on the bridge address, so containers can reach the API.
    # Without it only the host itself can talk to mvm.
    agent_host = str((cfg.get("api") or {}).get("agent_host") or "").strip()
    if agent_host and agent_host != host:
        try:
            extra = ThreadingHTTPServer((agent_host, port), handler)
        except OSError as exc:
            LOG.error("cannot bind the agent listener on %s:%d: %s",
                      agent_host, port, exc)
        else:
            extra.daemon_threads = True
            background(extra)
            LOG.info("mvm-api also listening on http://%s:%d for agent tokens",
                     agent_host, port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        LOG.info("mvm-api interrupted")
    finally:
        for extra in extra_servers:
            extra.shutdown()
            extra.server_close()
        if sock["path"]:
            try:
                if stat.S_ISSOCK(os.lstat(sock["path"]).st_mode):
                    os.unlink(sock["path"])
            except OSError:
                pass
        if api._exposures is not None:
            api._exposures.stop_all()
        server.server_close()
        LOG.info("mvm-api stopped")

"""REST API for mvm.

Standard library only: ``http.server.ThreadingHTTPServer``.  Every endpoint
requires ``Authorization: Bearer <token>`` where the token is read from
``token_file`` (default /etc/mvm/token, mode 0600).  Responses are JSON; errors
are JSON objects with an ``error`` key and a non-200 status.

The API is cluster-aware: ``/v1/nodes`` reports every node, instances carry the
node they were placed on, and ``/v1/exec`` accepts any guest reference (mvm
instance name, PVE hostname, or VMID).

Federation: ``GET /v1/providers`` reports the local provider plus every
configured remote one (with per-provider timeouts - an unreachable remote is
reported, never raised), and ``GET /v1/instances?provider=<name>`` reads one
provider (``all`` aggregates, with per-provider errors).  This API never proxies
mutations to another provider: a remote provider must not be able to make the
local node act, so mutations always run on this host only.
"""

from __future__ import annotations

import base64
import hmac
import json
import threading
import logging
import re
import shlex
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import __version__, cpu as cpu_mod, gpu as gpu_mod, tokens as tokens_mod
from .config import ConfigError, LOCAL_PROVIDER_NAME, ensure_token_file, read_token_file
from .db import Database, DbError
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
from .pve import Pve, PveError
from .reconcile import Reconciler
from .spaces import SpaceError, SpaceNotFound, Spaces
from .volumes import VolumeError, Volumes
from .ports import PortError, PortMapper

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
        routes.add("GET", r"/v1/ports", self.ports_list)
        routes.add("POST", r"/v1/ports", self.port_map)
        routes.add("POST", r"/v1/ports/sync", self.ports_sync)
        routes.add("GET", r"/v1/ports/(?P<mapping_id>\d+)", self.port_get)
        routes.add("DELETE", r"/v1/ports/(?P<mapping_id>\d+)", self.port_unmap)
        routes.add("DELETE", r"/v1/ports", self.port_unmap_by_instance)
        routes.add("GET", r"/v1/guests", self.guests)
        routes.add("POST", r"/v1/exec", self.exec_guest)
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
        routes.add("POST", r"/v1/reconcile", self.reconcile)
        routes.add("GET", r"/v1/operations", self.operations)

    def handle(
        self, method: str, path: str, query: dict[str, list[str]],
        body: dict[str, Any], bearer: str = "",
    ) -> tuple[int, Any]:
        matched = self.router.match(method, path)
        if not matched:
            raise ApiError(404, f"no route for {method} {path}")
        func, params = matched
        self._guard_provider_scope(method, path, query)
        with Database.open(str(self.cfg["db_path"])) as db:
            admin_token = read_token_file(self.token_path) or self.token
            principal = tokens_mod.resolve(db, self.cfg, bearer, admin_token)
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
            ports = PortMapper(self.cfg, db, pve)
            result = func(
                db=db,
                pve=pve,
                provisioner=provisioner,
                volumes=volumes,
                ports=ports,
                params=params,
                query=query,
                body=body,
                principal=principal,
            )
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
        return 200, provisioner.exec(
            reference, argv, timeout=int(body.get("timeout", 120))
        )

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
        return 200, provisioner.exec(
            params["name"], argv, timeout=int(body.get("timeout", 120))
        )

    def volume_create(
        self, *, volumes: Volumes, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        name = str(self._require(body, "name"))
        return 200, volumes.create(name, str(body.get("size_hint") or ""))

    def volume_adopt(
        self, *, volumes: Volumes, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        source = str(self._require(body, "source"))
        return 200, volumes.adopt(
            source,
            name=str(body.get("name") or ""),
            size_hint=str(body.get("size_hint") or ""),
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

    # -- published ports -----------------------------------------------
    def ports_list(
        self,
        *,
        ports: PortMapper,
        query: dict[str, list[str]],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        verify = self._bool((query.get("verify") or [""])[0], False)
        rows = ports.list(verify=verify)
        return 200, {"ports": rows, "count": len(rows)}

    def port_map(
        self, *, ports: PortMapper, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        return 200, ports.map(
            str(self._require(body, "instance")),
            self._require(body, "guest_port"),
            tailnet_port=body.get("tailnet_port"),
            mode=body.get("mode") or None,
            path=body.get("path") or "/",
        )

    def port_get(
        self,
        *,
        ports: PortMapper,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        return 200, ports.inspect(int(params["mapping_id"]))

    def port_unmap(
        self,
        *,
        ports: PortMapper,
        params: dict[str, str],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        return 200, ports.unmap(int(params["mapping_id"]))

    def port_unmap_by_instance(
        self,
        *,
        ports: PortMapper,
        query: dict[str, list[str]],
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        instance = (query.get("instance") or [""])[0]
        if not instance:
            raise ApiError(400, "DELETE /v1/ports needs ?instance=NAME (or an id)")
        guest_port = (query.get("guest_port") or [""])[0]
        return 200, ports.unmap(
            None, instance=instance, guest_port=guest_port or None
        )

    def ports_sync(
        self, *, ports: PortMapper, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        if self._bool(body.get("fix"), False):
            return 200, ports.repair()
        return 200, ports.drift()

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

    def reconcile(
        self, *, db: Database, pve: Pve, body: dict[str, Any], **_kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        reconciler = Reconciler(self.cfg, db, pve)
        report = reconciler.run(fix=self._bool(body.get("fix"), False))
        # Remote providers are ignored unless explicitly opted in, so the local
        # reconcile keeps reporting exactly its own node by default.
        if self._bool(body.get("include_remote"), False):
            report["remote"] = reconcile_remotes(
                self.cfg, fix=self._bool(body.get("fix"), False)
            )
        return 200, report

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
    ProvisionError: 400,
    VolumeError: 400,
    PortError: 400,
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

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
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

        def _read_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise ApiError(400, "invalid Content-Length") from exc
            if length > self.max_body:
                raise ApiError(413, f"request body too large (limit {self.max_body})")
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
                body = self._read_body() if method in {"POST", "PUT", "PATCH"} else {}
                status, payload = api.handle(method, path, query, body,
                                             bearer=self._bearer())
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

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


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
    # A second listener on the bridge address, so containers can reach the API.
    # Without it only the host (and the tailnet proxy) can talk to mvm.
    agent_host = str((cfg.get("api") or {}).get("agent_host") or "").strip()
    extra_servers = []
    if agent_host and agent_host != host:
        try:
            extra = ThreadingHTTPServer((agent_host, port), handler)
        except OSError as exc:
            LOG.error("cannot bind the agent listener on %s:%d: %s",
                      agent_host, port, exc)
        else:
            extra.daemon_threads = True
            threading.Thread(target=extra.serve_forever, kwargs={"poll_interval": 0.5},
                             daemon=True).start()
            extra_servers.append(extra)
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
        server.server_close()
        LOG.info("mvm-api stopped")

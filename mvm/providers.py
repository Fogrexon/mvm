"""Multi-provider support: the local node plus remote mvm control planes.

An installation of mvm is one *provider*:

* ``kind: local``  - the Proxmox node this mvm runs on.  It keeps using the
  existing local path (the direct backend or the local REST API); nothing about
  it is proxied.
* ``kind: remote`` - another mvm control plane, always reached over its REST
  API (HTTP(S), bearer token).  The mvm token of the local host is *never*
  reused: every remote has its own 0600 token file.

The registry is built from the ``providers:`` block of the configuration (see
:func:`mvm.config.providers_settings`).  The local provider is implicit and
always present.

Security model
--------------
* Provider names are resolved strictly.  An unknown ``--provider`` is an error,
  never a silent fallback to the local node, so a remote request can never make
  the local Proxmox node act.
* Every remote has its own token file, mode 0600.  A token file with any group
  or other permission bits is refused (``chmod 600``) instead of being used.
* Tokens never appear in errors, logs or API responses: messages name the
  provider and its URL only, and token material is redacted defensively.
* TLS verification is on by default; ``verify_tls: false`` is the explicit
  opt-out for a self-signed certificate.

Nothing here imports :mod:`mvm.cli` or :mod:`mvm.api`: this module is the shared
bottom layer for both.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import __version__
from .config import ConfigError, providers_settings
from .db import Database, DbError
from .pve import Pve, PveError

LOCAL_PROVIDER_NAME = "local"
DEFAULT_TIMEOUT = 10
MAX_TIMEOUT = 120
#: Hard ceiling for a single provider probe (seconds beyond the socket timeout).
PROBE_GRACE = 5
#: Local probes are cheap; never let a stuck pvesh hold /v1/providers.
LOCAL_PROBE_TIMEOUT = 15
_SHORT_ERROR_LIMIT = 240


class ProviderError(RuntimeError):
    """A provider is unreachable, refused the token, or answered with an error."""


class ProviderConfigError(ProviderError):
    """The provider configuration (or the provider name) is invalid."""


@dataclass(frozen=True)
class Provider:
    """One entry of the ``providers:`` configuration block."""

    name: str
    kind: str = "remote"
    url: str = ""
    token_file: str = ""
    verify_tls: bool = True
    timeout: int = DEFAULT_TIMEOUT

    @property
    def is_local(self) -> bool:
        return self.kind == "local"

    def label(self) -> str:
        """Human label used in error messages (never contains a token)."""
        if self.is_local:
            return f"provider {self.name!r} (local node)"
        return f"provider {self.name!r} at {self.url}"


def _short(text: Any, limit: int = _SHORT_ERROR_LIMIT) -> str:
    """One-line, length-bounded error text for API payloads."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


class ProviderRegistry:
    """The configured providers, resolved by name."""

    def __init__(self, providers: Iterable[Provider]):
        self._providers = list(providers)
        self._by_name: dict[str, Provider] = {}
        for provider in self._providers:
            if provider.name in self._by_name:
                raise ProviderConfigError(
                    f"duplicate provider name {provider.name!r} in the config"
                )
            self._by_name[provider.name] = provider

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "ProviderRegistry":
        try:
            entries = providers_settings(cfg)
        except ConfigError as exc:
            raise ProviderConfigError(str(exc)) from exc
        return cls(Provider(**entry) for entry in entries)

    # -- inventory -----------------------------------------------------
    def all(self) -> list[Provider]:
        return list(self._providers)

    def names(self) -> list[str]:
        return [provider.name for provider in self._providers]

    def local(self) -> Provider | None:
        for provider in self._providers:
            if provider.is_local:
                return provider
        return None

    def remotes(self) -> list[Provider]:
        return [provider for provider in self._providers if not provider.is_local]

    # -- resolution ----------------------------------------------------
    def get(self, name: str | None = None) -> Provider:
        """Resolve a provider name strictly.

        ``None`` or an empty string means the local provider, which keeps the
        default (single-node) behaviour of every command.  Any other unknown
        name is an error - it never falls back to the local node.
        """
        key = str(name or "").strip() or LOCAL_PROVIDER_NAME
        provider = self._by_name.get(key)
        if provider is None:
            known = ", ".join(self.names()) or "(none)"
            raise ProviderConfigError(
                f"unknown provider {key!r} (configured providers: {known})"
            )
        return provider


# ---------------------------------------------------------------------------
# remote HTTP client
# ---------------------------------------------------------------------------

def _http_error_message(exc: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        raw = exc.read()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        if isinstance(payload, dict):
            detail = str(payload.get("error") or payload.get("message") or "")
    except Exception:  # noqa: BLE001 - the body is only a hint
        detail = ""
    if exc.code == 401:
        return "authentication failed (HTTP 401); check the provider token_file"
    if exc.code == 403:
        return "access denied (HTTP 403); the token is not accepted by this provider"
    text = f"HTTP {exc.code}"
    if detail:
        text += f": {detail}"
    return text


def _url_error_message(exc: urllib.error.URLError, timeout: float) -> str:
    reason = exc.reason
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return f"timed out after {timeout:.0f}s"
    text = str(reason or exc)
    lowered = text.lower()
    if "certificate" in lowered or "ssl" in lowered or "tls" in lowered:
        return (
            f"TLS error: {text} (set verify_tls: false for a self-signed"
            " certificate)"
        )
    if "connection refused" in lowered:
        return f"connection refused ({text})"
    return f"unreachable: {text}"


class RemoteClient:
    """HTTP client for another mvm control plane's REST API.

    The method surface mirrors the subset of :class:`mvm.cli.ApiBackend` the
    federated commands use, so the CLI can treat a remote provider like a local
    backend for reads and lifecycle actions.
    """

    def __init__(self, provider: Provider):
        if provider.is_local:
            raise ProviderConfigError(
                f"provider {provider.name!r} is local and is not reached over HTTP"
            )
        if not provider.url:
            raise ProviderConfigError(f"provider {provider.name!r} has no url")
        self.provider = provider
        self.base = provider.url.rstrip("/")
        self._secrets: list[str] = []

    # -- auth / tls ----------------------------------------------------
    def _token(self) -> str:
        path = self.provider.token_file
        name = self.provider.name
        if not path:
            raise ProviderConfigError(f"provider {name!r}: no token_file configured")
        try:
            info = os.stat(path)
        except OSError as exc:
            raise ProviderError(
                f"{self.provider.label()}: cannot stat token file {path}:"
                f" {exc.strerror or exc}"
            ) from exc
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            raise ProviderError(
                f"{self.provider.label()}: token file {path} is mode {mode:04o};"
                " it must be 0600 so other users cannot read it (chmod 600)"
            )
        try:
            with open(path, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError as exc:
            raise ProviderError(
                f"{self.provider.label()}: cannot read token file {path}:"
                f" {exc.strerror or exc}"
            ) from exc
        if not token:
            raise ProviderError(
                f"{self.provider.label()}: token file {path} is empty"
            )
        return token

    def _ssl_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context()
        if not self.provider.verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    def _sanitize(self, text: str) -> str:
        cleaned = " ".join(str(text).split())
        for secret in self._secrets:
            if secret:
                cleaned = cleaned.replace(secret, "***")
        return cleaned

    # -- transport -----------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        """One authenticated JSON request against the remote API."""
        if not path.startswith("/"):
            raise ProviderConfigError(f"provider request path must start with '/': {path!r}")
        url = self.base + path
        limit = float(timeout or self.provider.timeout or DEFAULT_TIMEOUT)
        token = self._token()
        if token not in self._secrets:
            self._secrets.append(token)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, default=str).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url, data=data, headers=headers, method=method.upper()
        )
        kwargs: dict[str, Any] = {"timeout": limit}
        if url.lower().startswith("https://"):
            kwargs["context"] = self._ssl_context()
        try:
            with urllib.request.urlopen(request, **kwargs) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise ProviderError(
                self._sanitize(
                    f"{self.provider.label()}: {method.upper()} {path} failed:"
                    f" {_http_error_message(exc)}"
                )
            ) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(
                self._sanitize(
                    f"{self.provider.label()}: {_url_error_message(exc, limit)}"
                )
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise ProviderError(
                f"{self.provider.label()}: timed out after {limit:.0f}s"
            ) from exc
        except OSError as exc:
            raise ProviderError(
                self._sanitize(f"{self.provider.label()}: {exc}")
            ) from exc
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError(
                f"{self.provider.label()}: invalid JSON response to"
                f" {method.upper()} {path}"
            ) from exc

    # -- read API ------------------------------------------------------
    def health(self) -> dict[str, Any]:
        payload = self.request("GET", "/v1/health")
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: /v1/health did not return a JSON object"
            )
        return payload

    def list_instances(self) -> list[dict[str, Any]]:
        payload = self.request("GET", "/v1/instances")
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: /v1/instances did not return a JSON object"
            )
        instances = payload.get("instances")
        if not isinstance(instances, list):
            raise ProviderError(
                f"{self.provider.label()}: /v1/instances did not return an instance list"
            )
        return [dict(row) for row in instances if isinstance(row, dict)]

    def inspect(self, name: str) -> dict[str, Any]:
        payload = self.request("GET", f"/v1/instances/{urllib.parse.quote(name, safe='')}")
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: inspect {name!r} did not return a JSON object"
            )
        return payload

    # -- lifecycle -----------------------------------------------------
    def create(self, name: str, **kwargs: Any) -> dict[str, Any]:
        body = build_create_body(name, kwargs)
        payload = self.request("POST", "/v1/instances", body, timeout=900)
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: create {name!r} returned an unexpected payload"
            )
        return payload

    def destroy(self, name: str, *, dry_run: bool, force: bool) -> dict[str, Any]:
        quoted = urllib.parse.quote(name, safe="")
        path = (
            f"/v1/instances/{quoted}?dry_run={'true' if dry_run else 'false'}"
            f"&force={'true' if force else 'false'}"
        )
        payload = self.request("DELETE", path, timeout=600)
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: destroy {name!r} returned an unexpected payload"
            )
        return payload

    def power(self, name: str, action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ProviderConfigError(f"unsupported power action {action!r}")
        quoted = urllib.parse.quote(name, safe="")
        payload = self.request("POST", f"/v1/instances/{quoted}/{action}", timeout=300)
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: {action} {name!r} returned an unexpected payload"
            )
        return payload

    def exec(self, reference: str, command: list[str], timeout: int = 120, *,
             stdin: bytes | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "guest": reference, "command": command, "timeout": timeout,
        }
        if stdin is not None:
            body["stdin_b64"] = base64.b64encode(stdin).decode("ascii")
        payload = self.request(
            "POST", "/v1/exec", body, timeout=timeout + 30,
        )
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: exec {reference!r} returned an unexpected payload"
            )
        return payload

    def reconcile(self, fix: bool) -> dict[str, Any]:
        payload = self.request("POST", "/v1/reconcile", {"fix": fix}, timeout=300)
        if not isinstance(payload, dict):
            raise ProviderError(
                f"{self.provider.label()}: reconcile returned an unexpected payload"
            )
        return payload

    # -- status --------------------------------------------------------
    def probe(self) -> dict[str, Any]:
        """Probe this provider; never raises (it returns ``reachable: false``)."""
        status: dict[str, Any] = {
            "name": self.provider.name,
            "kind": "remote",
            "url": self.base,
            "reachable": False,
            "version": None,
            "nodes": None,
            "guests": None,
            "error": None,
        }
        try:
            health = self.health()
        except ProviderError as exc:
            status["error"] = _short(str(exc))
            return status
        status["reachable"] = True
        version = health.get("version")
        if version is not None:
            status["version"] = str(version)
        nodes = health.get("nodes")
        if isinstance(nodes, list):
            status["nodes"] = len(nodes)
        else:
            pve_block = health.get("pve")
            if isinstance(pve_block, dict) and isinstance(pve_block.get("nodes"), int):
                status["nodes"] = int(pve_block["nodes"])
        db_block = health.get("db")
        if isinstance(db_block, dict):
            counts = db_block.get("counts")
            if isinstance(counts, dict) and "instances" in counts:
                try:
                    status["guests"] = int(counts["instances"])
                except (TypeError, ValueError):
                    status["guests"] = None
        return status


# ---------------------------------------------------------------------------
# request bodies shared with the local API client
# ---------------------------------------------------------------------------

def build_create_body(name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Body for ``POST /v1/instances`` (shared by the local and remote clients)."""
    options = dict(kwargs)
    volumes: list[dict[str, str]] = []
    for volume_name, mount_path in options.pop("volumes", None) or []:
        volumes.append({"name": volume_name, "mount_path": mount_path})
    gpu_id = options.pop("gpu_id", None) or options.get("gpu")
    return {
        "name": name,
        "profile": options.get("profile"),
        "template": options.get("template"),
        "gpu": gpu_id or None,
        "gpu_mode": options.get("gpu_mode"),
        "cores": options.get("cores"),
        "memory": options.get("memory"),
        "ip": options.get("ip"),
        "onboot": options.get("onboot"),
        "tags": options.get("tags"),
        "start": options.get("start", True),
        "dry_run": options.get("dry_run", False),
        "volumes": volumes,
    }


# ---------------------------------------------------------------------------
# local provider status
# ---------------------------------------------------------------------------

def local_status(
    cfg: dict[str, Any],
    *,
    db: Database | None = None,
    pve: Pve | None = None,
    timeout: int = LOCAL_PROBE_TIMEOUT,
) -> dict[str, Any]:
    """Status of the local provider (this control plane).

    ``db``/``pve`` may be passed by the API, which already has them open.  The
    function never raises: problems are reported in ``error``.
    """
    status: dict[str, Any] = {
        "name": LOCAL_PROVIDER_NAME,
        "kind": "local",
        "reachable": True,
        "version": __version__,
        "nodes": None,
        "guests": None,
        "error": None,
    }
    problems: list[str] = []
    if pve is None:
        pve = Pve(timeout=timeout)
    try:
        status["nodes"] = len(pve.nodes())
    except PveError as exc:
        problems.append(f"proxmox: {exc}")
    except Exception as exc:  # noqa: BLE001 - a status probe must not explode
        problems.append(f"proxmox: {exc}")
    opened_here = False
    if db is None:
        try:
            db = Database.open(str(cfg.get("db_path") or ""))
            opened_here = True
        except (DbError, OSError) as exc:
            problems.append(f"database: {exc}")
    if db is not None:
        try:
            counts = db.counts()
            status["guests"] = int(counts.get("instances", 0))
        except Exception as exc:  # noqa: BLE001
            problems.append(f"database: {exc}")
        finally:
            if opened_here:
                db.close()
    if problems:
        status["error"] = _short("; ".join(problems))
    return status


def _local_probe_status(
    cfg: dict[str, Any], local_probe: Callable[[], dict[str, Any]] | None
) -> dict[str, Any]:
    try:
        raw = local_probe() if local_probe is not None else local_status(cfg)
    except Exception as exc:  # noqa: BLE001 - the aggregate view must survive
        return {
            "name": LOCAL_PROVIDER_NAME,
            "kind": "local",
            "reachable": False,
            "version": __version__,
            "nodes": None,
            "guests": None,
            "error": _short(str(exc)),
        }
    raw = raw or {}
    return {
        "name": LOCAL_PROVIDER_NAME,
        "kind": "local",
        "reachable": bool(raw.get("reachable", True)),
        "version": raw.get("version") or __version__,
        "nodes": raw.get("nodes"),
        "guests": raw.get("guests"),
        "error": raw.get("error"),
    }


def _unreachable_status(provider: Provider, message: str) -> dict[str, Any]:
    return {
        "name": provider.name,
        "kind": "remote",
        "url": provider.url.rstrip("/"),
        "reachable": False,
        "version": None,
        "nodes": None,
        "guests": None,
        "error": _short(message),
    }


def probe_all(
    cfg: dict[str, Any],
    *,
    local_probe: Callable[[], dict[str, Any]] | None = None,
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """Probe every configured provider (local first) and return status dicts.

    Remotes are probed in parallel and each one is bounded by its own
    ``timeout`` plus a small grace period, so one dead provider neither stalls
    the others nor the caller.  Never raises for provider failures.
    """
    registry = ProviderRegistry.from_config(cfg)
    statuses: dict[str, dict[str, Any]] = {}
    local = registry.local()
    if local is not None:
        statuses[local.name] = _local_probe_status(cfg, local_probe)
    remotes = registry.remotes()
    if remotes:
        workers = max_workers or max(1, min(8, len(remotes)))
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mvm-provider")
        try:
            pending = []
            for provider in remotes:
                try:
                    client = RemoteClient(provider)
                except ProviderError as exc:
                    statuses[provider.name] = _unreachable_status(provider, str(exc))
                    continue
                pending.append((provider, pool.submit(client.probe)))
            for provider, future in pending:
                try:
                    result = future.result(timeout=provider.timeout + PROBE_GRACE)
                except FutureTimeoutError:
                    result = _unreachable_status(
                        provider, f"timed out after {provider.timeout}s"
                    )
                except Exception as exc:  # noqa: BLE001
                    result = _unreachable_status(provider, str(exc))
                statuses[provider.name] = result
        finally:
            # Do not join a stuck resolver thread; the caller must stay bounded.
            pool.shutdown(wait=False)
    return [statuses[provider.name] for provider in registry.all()
            if provider.name in statuses]


def reconcile_remotes(
    cfg: dict[str, Any],
    *,
    fix: bool = False,
    registry: ProviderRegistry | None = None,
) -> dict[str, Any]:
    """Collect reconcile reports from all remote providers (opt-in only).

    Mutations are the caller's explicit choice: ``fix`` is forwarded as given,
    which is why this is only reachable from ``--include-remote``.
    """
    registry = registry or ProviderRegistry.from_config(cfg)
    report: dict[str, Any] = {}
    for provider in registry.remotes():
        try:
            report[provider.name] = RemoteClient(provider).reconcile(fix)
        except ProviderError as exc:
            report[provider.name] = {"error": _short(str(exc))}
    return report


__all__ = [
    "LOCAL_PROVIDER_NAME",
    "Provider",
    "ProviderConfigError",
    "ProviderError",
    "ProviderRegistry",
    "RemoteClient",
    "build_create_body",
    "local_status",
    "probe_all",
    "reconcile_remotes",
]

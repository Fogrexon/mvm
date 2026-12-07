"""Transport, authentication, retry and the public client surface."""

from __future__ import annotations

import http.client
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, NoReturn

from .errors import MvmError, MvmTransportError, MvmUnsupportedError, MvmVersionError
from .models import ExecResult
from .resources import (
    ExposesResource,
    GpusResource,
    HealthResource,
    InstancesResource,
    IpPoolResource,
    NamesResource,
    NodesResource,
    OperationsResource,
    OperatorsResource,
    ProfilesResource,
    TemplatesResource,
    TokensResource,
    VolumesResource,
)

class _UnixConnection(http.client.HTTPConnection):
    """``HTTPConnection`` that speaks to a unix socket instead of TCP."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            sock.settimeout(self.timeout)
        sock.connect(self.unix_path)
        self.sock = sock


def _version(value: str | None) -> tuple[int, ...]:
    if not value:
        return ()
    parts = re.findall(r"\d+", str(value).split("-", 1)[0])
    return tuple(int(part) for part in parts[:3])


class MvmClient:
    """A dependency-free client for the mvm REST API.

    Exactly one connection mode is used: ``base_url`` (HTTP + bearer token) or
    ``socket`` (unix socket, uid authentication, no token).
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        socket: str | None = None,  # noqa: A002 - part of the public surface
        timeout: float = 30.0,
        min_api_version: str | None = None,
        check: bool = True,
        retry: bool | None = None,
        retries: int = 3,
    ) -> None:
        modes = [bool(base_url), bool(socket)]
        if sum(modes) != 1:
            raise ValueError("pass exactly one of base_url or socket")
        self.base_url = base_url.rstrip("/") if base_url else None
        self.token = token
        self.socket_path = socket
        self.timeout = float(timeout)
        self.retry_default = retry
        self.retries = max(1, int(retries))
        self.api_version: str | None = None

        self.health = HealthResource(self)
        self.instances = InstancesResource(self)
        self.volumes = VolumesResource(self)
        self.nodes = NodesResource(self)
        self.gpus = GpusResource(self)
        self.profiles = ProfilesResource(self)
        self.tokens = TokensResource(self)
        self.exposes = ExposesResource(self)
        self.names = NamesResource(self)
        self.operations = OperationsResource(self)
        self.ip_pool = IpPoolResource(self)
        self.templates = TemplatesResource(self)
        self.operators = OperatorsResource(self)

        if check:
            # One health request at construction.  check=False skips it for
            # environments where health is expensive or not yet up.
            info = self.health()
            self.api_version = info.version
            if min_api_version and _version(info.version) < _version(min_api_version):
                raise MvmVersionError(
                    f"mvm API {info.version} is older than required {min_api_version}",
                    required=min_api_version,
                    actual=info.version,
                )

    def whoami(self) -> dict[str, Any]:
        return self.request("GET", "/v1/auth/whoami")

    def exec(
        self,
        guest: str,
        command: list[str] | tuple[str, ...],
        *,
        timeout: float = 120,
        stdin: bytes | None = None,
        retry: bool | None = None,
        client_timeout: float | None = None,
    ) -> ExecResult:
        return self.instances.exec(guest, command, timeout=timeout,
                                   stdin=stdin, retry=retry, generic=True,
                                   client_timeout=client_timeout)

    def logs(self, guest: str, *, lines: int = 100) -> dict[str, Any]:
        return self.request("POST", "/v1/logs",
                            body={"guest": guest, "lines": lines})

    def reconcile(self, *, fix: bool = False, prune: bool = False) -> dict[str, Any]:
        """Report drift; ``fix=True`` repairs it and ``prune=True`` removes orphans."""
        return self.request("POST", "/v1/reconcile",
                            body={"fix": fix, "prune": prune})

    def console(self, guest: str | None = None) -> NoReturn:
        """Not available over HTTP: the console needs terminal file descriptors.

        ``POST /v1/console`` is served only by the local unix-socket handler,
        which passes the caller's stdin/stdout/stderr to ``pct enter`` with
        ``SCM_RIGHTS``.  A request/response SDK cannot carry that, so this
        always raises :class:`MvmUnsupportedError`; use :meth:`exec` instead.
        ``guest`` is accepted so callers can pass the instance they meant.
        """
        raise MvmUnsupportedError(
            "the interactive console is only served on the local unix socket"
            " (it needs the caller's terminal descriptors); use exec() for"
            " non-interactive commands"
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        idempotent: bool = False,
        retry: bool | None = None,
    ) -> Any:
        """Issue one request.  Resource methods normally call this for you."""
        do_retry = self.retry_default if retry is None else retry
        if do_retry is None:
            do_retry = idempotent or method == "GET"
        attempts = self.retries if do_retry else 1

        query = urllib.parse.urlencode(params) if params else ""
        full_path = path + ("?" + query if query else "")
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        if self.token and not self.socket_path:
            headers["Authorization"] = f"Bearer {self.token}"

        limit = float(timeout) if timeout is not None else self.timeout
        for attempt in range(attempts):
            try:
                status, data = self._send(method, full_path, raw, headers, limit)
            except MvmTransportError:
                if attempt + 1 >= attempts:
                    raise
                time.sleep(0.1 * (2 ** attempt))
                continue
            if status >= 500 and attempt + 1 < attempts:
                # A retryable request (GET, start/stop, or retry=True) may
                # meet a transient server error, e.g. a busy database.
                time.sleep(0.1 * (2 ** attempt))
                continue
            try:
                payload = self._decode(data)
            except MvmError:
                if status >= 400:
                    # A proxy's non-JSON error page: keep the HTTP status.
                    raise MvmError.from_response(
                        status, data[:512].decode("utf-8", "replace"),
                        method=method, path=path) from None
                raise
            if status >= 400:
                raise MvmError.from_response(status, payload,
                                             method=method, path=path)
            return payload
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self,
        method: str,
        full_path: str,
        raw: bytes | None,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        if self.socket_path:
            conn = _UnixConnection(self.socket_path, timeout)
            try:
                conn.request(method, full_path, body=raw, headers=headers)
                response = conn.getresponse()
                return int(response.status), response.read()
            except (OSError, http.client.HTTPException) as exc:
                raise MvmTransportError(f"unix socket {self.socket_path}: {exc}",
                                        cause=exc, method=method, path=full_path) from exc
            finally:
                conn.close()

        assert self.base_url is not None
        url = self.base_url + full_path
        request = urllib.request.Request(url, data=raw, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MvmTransportError(f"{method} {url}: {exc}",
                                    cause=exc, method=method, path=full_path) from exc

    @staticmethod
    def _decode(data: bytes) -> Any:
        if not data:
            return {}
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MvmError(0, "invalid_json", f"invalid JSON response: {exc}",
                           {"raw": data[:512]}) from exc

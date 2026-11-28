"""``mvm`` command line interface.

Two backends:

  * ``api``    - talk to mvm-api (default when ``mode: api``).  On the host the
                 CLI uses the operator unix socket (``api.socket``): root and
                 users listed in ``api.socket_operators_file`` are authenticated
                 by uid, so no sudo and no shared secret are needed.  Elsewhere (inside a
                 guest, or with the socket disabled) it uses TCP plus the token
                 in ``token_file``.
  * ``direct`` - operate on Proxmox and SQLite in-process (requires root).
                 Used when ``mode: direct``, and as a break-glass fallback for
                 root only when the API is down.

Every command, including the interactive console (``enter``/``shell``, whose
terminal is handed to the daemon over the socket) and ``logs``, works through
the API; nothing requires ``direct`` mode.  ``--dry-run`` never mutates
anything in either mode.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import pwd
import shlex
import signal
import socket
import subprocess
import sys
from typing import Any, Sequence

from . import __version__, agent as agent_mod, gpu as gpu_mod, tokens as tokens_mod
from .config import (
    ConfigError,
    LOCAL_PROVIDER_NAME,
    default_config_path,
    load_config,
    read_operators,
    read_token_file,
    require_config_file,
    socket_settings,
    write_operators,
)
from .db import Database, DbError
from .images import ImageError, Images
from .provision import Provisioner, ProvisionError
from .providers import (
    ProviderError,
    ProviderRegistry,
    RemoteClient,
    build_create_body,
    local_status,
    probe_all,
)
from .pve import Pve, PveError, shell_join
from .reconcile import Reconciler
from .spaces import SpaceError, Spaces
from .volumes import VolumeError, Volumes


class CliError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# output helpers
# ---------------------------------------------------------------------------

def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _emit_table(rows: list[dict[str, Any]], columns: Sequence[tuple[str, str]]) -> None:
    if not rows:
        print("(none)")
        return
    widths = {key: len(label) for key, label in columns}
    for row in rows:
        for key, _label in columns:
            widths[key] = max(widths[key], len(str(row.get(key, ""))))
    header = "  ".join(label.ljust(widths[key]) for key, label in columns)
    print(header.rstrip())
    print("  ".join("-" * widths[key] for key, _label in columns).rstrip())
    for row in rows:
        print(
            "  ".join(str(row.get(key, "")).ljust(widths[key]) for key, _label in columns).rstrip()
        )


def _emit_kv(pairs: Sequence[tuple[str, Any]]) -> None:
    width = max((len(key) for key, _ in pairs), default=0)
    for key, value in pairs:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, default=str)
        print(f"{key.ljust(width)}  {value}")


def _human_bytes(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(number) < 1024 or unit == "TiB":
            return f"{number:.1f}{unit}" if unit != "B" else f"{int(number)}B"
        number /= 1024
    return f"{number:.1f}TiB"


# ---------------------------------------------------------------------------
# backends
# ---------------------------------------------------------------------------

class ApiClientError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _UnixHTTPConnection(http.client.HTTPConnection):
    """``http.client`` over an AF_UNIX stream socket."""

    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._unix_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


def _read_http_response(sock: socket.socket) -> tuple[int, Any, bytes]:
    """Minimal HTTP/1.1 response reader for the console handshake.

    Returns ``(status, json_payload, leftover_bytes)``.  ``http.client`` is not
    used here because the same connection carries the console protocol after
    the response, and its buffered reader could swallow those bytes.
    """
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        chunk = sock.recv(4096)
        if not chunk:
            raise CliError("mvm-api closed the connection during the console handshake")
        buffer += chunk
        if len(buffer) > 65536:
            raise CliError("malformed response from mvm-api")
    head, rest = buffer.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1").split("\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError) as exc:
        raise CliError(f"malformed status line from mvm-api: {lines[0]!r}") from exc
    length = 0
    for line in lines[1:]:
        key, _, value = line.partition(":")
        if key.strip().lower() == "content-length":
            length = int(value.strip() or 0)
    while len(rest) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    raw, leftover = rest[:length], rest[length:]
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {"error": raw.decode("utf-8", "replace")}
    return status, payload, leftover


class ApiBackend:
    """Client for mvm-api.

    Transport is chosen once per process: the operator unix socket when this
    user may connect to it, otherwise TCP with the bearer token from
    ``token_file`` (the in-guest agent token, or root's admin token).
    """

    def __init__(self, cfg: dict[str, Any]):
        api_cfg = cfg.get("api") or {}
        self.host = str(api_cfg.get("host", "127.0.0.1"))
        self.port = int(api_cfg.get("port", 8787))
        self.base = f"http://{self.host}:{self.port}"
        self.token_path = str(cfg["token_file"])
        sock = socket_settings(cfg)
        self.socket_path = sock["path"]
        self.socket_operators = sock["operators"]
        self.cfg = cfg
        self._transport: str | None = None
        self._token_value: str | None = None

    # -- transport -----------------------------------------------------
    def where(self) -> str:
        if self._transport == "unix":
            return f"unix:{self.socket_path}"
        return self.base

    def _choose_transport(self) -> str:
        if self._transport:
            return self._transport
        reasons: list[str] = []
        if self.socket_path:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(3)
            try:
                probe.connect(self.socket_path)
            except PermissionError:
                reasons.append(
                    f"permission denied on {self.socket_path}: this user is not an"
                    " mvm operator (ask an operator to run: sudo mvm operator add"
                    f" {pwd.getpwuid(os.getuid()).pw_name})"
                )
            except FileNotFoundError:
                reasons.append(f"{self.socket_path} does not exist"
                               " (is mvm-api running? systemctl status mvm-api)")
            except OSError as exc:
                reasons.append(f"{self.socket_path}: {exc.strerror or exc}"
                               " (is mvm-api running? systemctl status mvm-api)")
            else:
                self._transport = "unix"
                return self._transport
            finally:
                probe.close()
        token = read_token_file(self.token_path)
        if token:
            self._token_value = token
            self._transport = "tcp"
            return self._transport
        reasons.append(f"the token file {self.token_path} is not readable")
        raise CliError("cannot authenticate to mvm-api: " + "; ".join(reasons))

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: int = 60,
    ) -> Any:
        transport = self._choose_transport()
        headers = {"Accept": "application/json"}
        if transport == "tcp":
            headers["Authorization"] = f"Bearer {self._token_value}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if transport == "unix":
            conn: http.client.HTTPConnection = _UnixHTTPConnection(self.socket_path, timeout)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status, reason = response.status, response.reason
        except (OSError, http.client.HTTPException) as exc:
            raise CliError(f"cannot reach mvm API at {self.where()}: {exc}") from exc
        finally:
            conn.close()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"error": raw.decode("utf-8", "replace")[:500]}
        if status >= 400:
            message = payload.get("error") if isinstance(payload, dict) else None
            raise ApiClientError(int(status), str(message or reason))
        return payload

    def health(self) -> dict[str, Any]:
        """The daemon's own report (version, node, DB counts)."""
        return self._request("GET", "/v1/health", timeout=10)

    def check(self) -> dict[str, Any]:
        """Authenticate once; raises CliError with the precise reason."""
        try:
            return self._request("GET", "/v1/auth/whoami", timeout=5)
        except ApiClientError as exc:
            raise CliError(f"mvm-api at {self.where()} refused us: {exc}") from exc

    def ping(self) -> bool:
        try:
            self.check()
            return True
        except Exception:  # noqa: BLE001 - any failure means "not usable"
            return False

    # -- nodes / inventory --------------------------------------------
    def ip_pool(self) -> dict[str, Any]:
        return self._request("GET", "/v1/ip-pool")

    def nodes(self) -> dict[str, Any]:
        return self._request("GET", "/v1/nodes", timeout=60)

    def gpus(self) -> dict[str, Any]:
        return self._request("GET", "/v1/gpus")

    def guests(self) -> dict[str, Any]:
        return self._request("GET", "/v1/guests")

    def profiles(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/profiles")["profiles"]

    # -- providers -----------------------------------------------------
    def providers(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/v1/providers", timeout=90)
        return payload if isinstance(payload, list) else []

    # -- lifecycle -----------------------------------------------------
    def create(self, name: str, **kwargs: Any) -> dict[str, Any]:
        body = build_create_body(name, kwargs)
        return self._request("POST", "/v1/instances", body, timeout=900)

    def list_instances(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/instances")["instances"]

    def inspect(self, name: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/instances/{name}")

    def destroy(self, name: str, *, dry_run: bool, force: bool) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/v1/instances/{name}?dry_run={'true' if dry_run else 'false'}"
            f"&force={'true' if force else 'false'}",
            timeout=600,
        )

    def power(self, name: str, action: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/instances/{name}/{action}", timeout=300)

    def exec(self, reference: str, command: list[str], timeout: int = 120, *,
             stdin: bytes | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "guest": reference, "command": command, "timeout": timeout,
        }
        if stdin is not None:
            body["stdin_b64"] = base64.b64encode(stdin).decode("ascii")
        return self._request("POST", "/v1/exec", body, timeout=timeout + 30)

    def logs(self, reference: str, lines: int = 100) -> dict[str, Any]:
        return self._request("POST", "/v1/logs", {"guest": reference, "lines": lines})

    def console(self, reference: str, *, dry_run: bool = False) -> int:
        """Interactive console: hand this terminal to the daemon's ``pct enter``.

        Only possible over the unix socket (file descriptors cannot cross TCP).
        """
        if self._choose_transport() != "unix":
            raise CliError(
                "the interactive console needs the local operator socket"
                f" ({self.socket_path or 'api.socket is disabled'}); over TCP use"
                " `mvm exec NAME -- CMD` instead"
            )
        body = json.dumps({
            "guest": reference,
            "term": os.environ.get("TERM", ""),
            "dry_run": bool(dry_run),
        }).encode("utf-8")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(60)
            sock.connect(self.socket_path)
            sock.sendall(
                b"POST /v1/console HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
            )
            status, payload, leftover = _read_http_response(sock)
            if status != 200:
                message = payload.get("error") if isinstance(payload, dict) else payload
                raise ApiClientError(status, str(message))
            if dry_run:
                print(
                    f"resolved {reference!r}: kind={payload.get('kind')}"
                    f" vmid={payload.get('vmid')} node={payload.get('node')}"
                    f" name={payload.get('name') or '-'}"
                )
                print(f"would run (in mvm-api): pct enter {payload.get('vmid')}")
                return 0
            return _run_console(sock, leftover)
        except OSError as exc:
            raise CliError(f"console: {exc}") from exc
        finally:
            sock.close()

    # -- volumes -------------------------------------------------------
    def volume_create(self, name: str) -> dict[str, Any]:
        return self._request("POST", "/v1/volumes", {"name": name})

    def volume_adopt(self, source: str, name: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/volumes/adopt",
            {"source": source, "name": name},
        )

    def volume_list(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/volumes")["volumes"]

    def volume_get(self, name: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/volumes/{name}")

    def volume_remove(self, name: str, *, force: bool, keep: bool) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/v1/volumes/{name}?force={'true' if force else 'false'}"
            f"&keep_directory={'true' if keep else 'false'}",
        )

    def volume_attach(self, name: str, instance: str, mount_path: str | None,
                      *, no_restart: bool, shared: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {
            "instance": instance,
            "no_restart": no_restart,
            "shared": shared,
        }
        if mount_path:
            body["mount_path"] = mount_path
        return self._request("POST", f"/v1/volumes/{name}/attach", body, timeout=600)

    def volume_detach(self, name: str, instance: str | None,
                      *, no_restart: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"no_restart": no_restart}
        if instance:
            body["instance"] = instance
        return self._request("POST", f"/v1/volumes/{name}/detach", body, timeout=600)

    # -- misc ----------------------------------------------------------
    def reconcile(self, fix: bool, include_remote: bool = False) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/reconcile",
            {"fix": fix, "include_remote": include_remote},
            timeout=600,
        )

    def operations(self, limit: int) -> list[dict[str, Any]]:
        return self._request("GET", f"/v1/operations?limit={limit}")["operations"]

    def prune_orphans(self, *, dry_run: bool = True, force: bool = False,
                      include_running: bool = False) -> dict[str, Any]:
        return self._request(
            "POST", "/v1/prune",
            {"dry_run": dry_run, "force": force, "include_running": include_running},
            timeout=1800,
        )

    # -- operators (who may use the unix socket) -----------------------
    def operators(self) -> dict[str, Any]:
        return self._request("GET", "/v1/operators")

    def operator_add(self, user: str) -> dict[str, Any]:
        return self._request("POST", "/v1/operators", {"user": user})

    def operator_remove(self, user: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/operators/{user}")

    # -- agent tokens --------------------------------------------------
    def whoami(self) -> dict[str, Any]:
        return self._request("GET", "/v1/auth/whoami")

    def token_issue(self, instance: str, **kwargs: Any) -> dict[str, Any]:
        body: dict[str, Any] = {"instance": instance}
        for key in ("actions", "targets", "ttl", "spawn_profiles", "spawn_gpu",
                    "spawn_volumes", "max_children", "note", "install"):
            value = kwargs.get(key)
            if value not in (None, "", [], False):
                body[key] = value
        return self._request("POST", "/v1/tokens", body, timeout=300)

    def token_install_cli(self, instance: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/instances/{instance}/agent", {}, timeout=300)

    def gpu_set_mode(self, instance: str, mode: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/v1/instances/{instance}/gpu-mode", {"mode": mode}, timeout=300
        )

    # -- self update -----------------------------------------------------
    def update_check(self) -> dict[str, Any]:
        return self._request("GET", "/v1/update", timeout=120)

    def update_apply(self, *, version: str | None = None, no_restart: bool = False,
                     rollback: bool = False) -> dict[str, Any]:
        return self._request(
            "POST", "/v1/update",
            {"version": version, "no_restart": no_restart, "rollback": rollback},
            timeout=900,
        )

    # -- persistent sessions -------------------------------------------
    def sessions(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/sessions")["sessions"]

    def session_create(self, instance: str, command: str = "",
                       rows: int = 24, cols: int = 80) -> dict[str, Any]:
        return self._request(
            "POST", "/v1/sessions",
            {"instance": instance, "command": command, "rows": rows, "cols": cols},
            timeout=60,
        )

    def session_kill(self, name: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/sessions/{name}")

    def session_attach(self, name: str, *, dry_run: bool = False) -> int:
        """Hijack the operator socket and run the raw terminal relay."""
        from .session import attach

        if self._choose_transport() != "unix":
            raise CliError(
                "attaching to a session needs the local operator socket"
                f" ({self.socket_path or 'api.socket is disabled'})"
            )
        if dry_run:
            state = self._request("GET", "/v1/sessions")["sessions"]
            match = [row for row in state if str(row.get("id")) == name]
            print(f"would attach to session {name}"
                  f" ({match[0]['instance'] if match else 'unknown'})")
            return 0
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(30)
            sock.connect(self.socket_path)
            sock.sendall(
                f"POST /v1/sessions/{name}/attach HTTP/1.1\r\nHost: localhost\r\n"
                "Content-Type: application/json\r\nContent-Length: 0\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
            )
            status, payload, leftover = _read_http_response(sock)
            if status != 200:
                message = payload.get("error") if isinstance(payload, dict) else payload
                raise ApiClientError(status, str(message))
            sock.settimeout(None)
            return attach(sock, initial=leftover)
        except OSError as exc:
            raise CliError(f"session attach: {exc}") from exc
        finally:
            sock.close()

    # -- pod-to-pod names and internal ports ---------------------------
    def names(self) -> dict[str, Any]:
        return self._request("GET", "/v1/names")

    def names_sync(self, name: str | None = None) -> dict[str, Any]:
        return self._request(
            "POST", "/v1/names/sync", {"name": name} if name else {}, timeout=600
        )

    def exposures(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/exposures")["exposures"]

    def exposure_add(self, name: str, instance: str, guest_port: int,
                     listen_port: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "instance": instance,
                               "guest_port": int(guest_port)}
        if listen_port:
            body["listen_port"] = int(listen_port)
        return self._request("POST", "/v1/exposures", body, timeout=120)

    def exposure_remove(self, name: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/exposures/{name}")

    def provider_forward(self, provider: str, method: str, path: str,
                         body: Any = None, *, timeout: float | None = None) -> Any:
        wait = int((timeout or 10) + 30)
        result = self._request(
            "POST",
            f"/v1/providers/{provider}/forward",
            {"method": method, "path": path, "body": body, "timeout": timeout},
            timeout=wait,
        )
        return result.get("payload") if isinstance(result, dict) else result

    def token_list(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/tokens")["tokens"]

    def token_revoke(self, token_id: int) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/tokens/{int(token_id)}")

    # -- cua spaces ----------------------------------------------------
    def spaces_list(self) -> list[dict[str, Any]]:
        return self._request("GET", "/v1/spaces")["spaces"]

    def space_get(self, name: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/spaces/{name}")

    def space_create(self, name: str, **kwargs: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": name,
            "image": kwargs.get("image") or None,
            "cpus": kwargs.get("cpus"),
            "memory_mb": kwargs.get("memory_mb"),
            "disk_size_gb": kwargs.get("disk_gb"),
            "env": kwargs.get("env") or {},
            "dry_run": bool(kwargs.get("dry_run")),
        }
        if kwargs.get("ready_timeout_secs"):
            body["ready_timeout_secs"] = kwargs["ready_timeout_secs"]
        return self._request("POST", "/v1/spaces", body,
                             timeout=int(kwargs.get("timeout") or 3600))

    def space_power(self, name: str, action: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/spaces/{name}/{action}", timeout=1800)

    def space_delete(self, name: str) -> dict[str, Any]:
        return self._request("DELETE", f"/v1/spaces/{name}?force=true", timeout=900)

    def space_exec(self, name: str, argv: list[str],
                   env: dict[str, str] | None = None,
                   timeout: int = 120) -> dict[str, Any]:
        import base64

        result = self._request(
            "POST",
            f"/v1/spaces/{name}/exec",
            {"argv": argv, "env": env or {}, "timeout": timeout},
            timeout=timeout + 60,
        )
        return {
            "name": name,
            "returncode": int(result.get("exit_code", 1)),
            "stdout": base64.b64decode(result.get("stdout_b64") or "").decode(
                "utf-8", "replace"),
            "stderr": base64.b64decode(result.get("stderr_b64") or "").decode(
                "utf-8", "replace"),
        }

    def spaces_images(self) -> dict[str, Any]:
        return self._request("GET", "/v1/spaces/images")

    def space_image_build(self, reference: str) -> dict[str, Any]:
        return self._request("POST", "/v1/spaces/images",
                             {"reference": reference}, timeout=3600)

    def space_publish(self, name: str, action: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/spaces/{name}/{action}", timeout=300)

    def space_volume(self, name: str, action: str, volume: str,
                     *, mount_path: str | None, read_only: bool,
                     no_restart: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"volume": volume, "read_only": read_only,
                                "no_restart": no_restart}
        if mount_path:
            body["mount_path"] = mount_path
        return self._request("POST", f"/v1/spaces/{name}/volumes/{action}", body,
                             timeout=900)

    def space_resize(self, name: str, *, disk_gb: int | None,
                     grow_gb: int | None, dry_run: bool) -> dict[str, Any]:
        body: dict[str, Any] = {"dry_run": dry_run}
        if disk_gb is not None:
            body["disk_gb"] = disk_gb
        if grow_gb is not None:
            body["grow_gb"] = grow_gb
        return self._request("POST", f"/v1/spaces/{name}/resize", body, timeout=600)

    def spaces_autogrow(self, *, dry_run: bool) -> dict[str, Any]:
        return self._request("POST", "/v1/spaces/autogrow",
                             {"dry_run": dry_run}, timeout=900)



class DirectBackend:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.db = Database.open(str(cfg["db_path"]))
        self.pve = Pve()
        self.provisioner = Provisioner(cfg, self.db, self.pve)
        self.volumes = Volumes(cfg, self.db, self.pve)
        self.reconciler = Reconciler(cfg, self.db, self.pve,
                                     default_node=self.provisioner.default_node())

    def ip_pool(self) -> dict[str, Any]:
        return self.provisioner.ip_pool_report()

    def nodes(self) -> dict[str, Any]:
        return self.provisioner.nodes_overview()

    def gpus(self) -> dict[str, Any]:
        return self.provisioner.gpus()

    def guests(self) -> dict[str, Any]:
        return self.provisioner.infra_guests()

    def profiles(self) -> list[dict[str, Any]]:
        return self.provisioner.profiles()

    def create(self, name: str, **kwargs: Any) -> dict[str, Any]:
        profile = kwargs.pop("profile")
        return self.provisioner.create(name, profile, **kwargs)

    def list_instances(self) -> list[dict[str, Any]]:
        return self.provisioner.list_instances()

    def inspect(self, name: str) -> dict[str, Any]:
        return self.provisioner.inspect(name)

    def destroy(self, name: str, *, dry_run: bool, force: bool) -> dict[str, Any]:
        return self.provisioner.destroy(name, dry_run=dry_run, force=force)

    def power(self, name: str, action: str) -> dict[str, Any]:
        return {
            "start": self.provisioner.start,
            "stop": self.provisioner.stop,
            "restart": self.provisioner.restart,
        }[action](name)

    def exec(self, reference: str, command: list[str], timeout: int = 120, *,
             stdin: bytes | None = None) -> dict[str, Any]:
        if stdin is None:
            return self.provisioner.exec(reference, command, timeout=timeout)
        return self.provisioner.exec(reference, command, timeout=timeout,
                                     stdin=stdin)

    def logs(self, reference: str, lines: int = 100) -> dict[str, Any]:
        return self.provisioner.logs(reference, lines=lines)

    def console(self, reference: str, *, dry_run: bool = False) -> int:
        if dry_run:
            guest = self.provisioner.resolve_guest(reference)
            print(
                f"resolved {reference!r}: kind={guest['kind']} vmid={guest['vmid']}"
                f" node={guest['node']} name={guest['name'] or '-'}"
            )
            print(f"would run: pct enter {guest['vmid']}")
            return 0
        return self.provisioner.enter(reference)

    def volume_create(self, name: str) -> dict[str, Any]:
        return self.volumes.create(name)

    def volume_adopt(self, source: str, name: str) -> dict[str, Any]:
        return self.volumes.adopt(source, name=name)

    def volume_list(self) -> list[dict[str, Any]]:
        return self.volumes.list()

    def volume_get(self, name: str) -> dict[str, Any]:
        return self.volumes.inspect(name)

    def volume_remove(self, name: str, *, force: bool, keep: bool) -> dict[str, Any]:
        return self.volumes.remove(name, force=force, keep_directory=keep)

    def volume_attach(self, name: str, instance: str, mount_path: str | None,
                      *, no_restart: bool, shared: bool = False) -> dict[str, Any]:
        return self.volumes.attach(
            name, instance, mount_path, no_restart=no_restart, shared=shared
        )

    def volume_detach(self, name: str, instance: str | None,
                      *, no_restart: bool) -> dict[str, Any]:
        return self.volumes.detach(name, instance, no_restart=no_restart)

    def reconcile(self, fix: bool, include_remote: bool = False) -> dict[str, Any]:
        report = self.reconciler.run(fix=fix)
        if include_remote:
            from .providers import reconcile_remotes

            report["remote"] = reconcile_remotes(self.cfg, fix=fix)
        return report

    def operations(self, limit: int) -> list[dict[str, Any]]:
        return self.db.list_operations(limit)

    def prune_orphans(self, *, dry_run: bool = True, force: bool = False,
                      include_running: bool = False) -> dict[str, Any]:
        return self.provisioner.prune_orphans(
            dry_run=dry_run, force=force, include_running=include_running
        )

    # -- agent tokens --------------------------------------------------
    def whoami(self) -> dict[str, Any]:
        return {"kind": "admin", "instance": "", "actions": ["*"]}

    def token_issue(self, instance: str, **kwargs: Any) -> dict[str, Any]:
        row, plaintext = tokens_mod.issue(
            self.db,
            instance=instance,
            actions=kwargs.get("actions"),
            targets=kwargs.get("targets"),
            ttl=kwargs.get("ttl"),
            spawn_profiles=kwargs.get("spawn_profiles"),
            spawn_gpu=bool(kwargs.get("spawn_gpu")),
            spawn_volumes=kwargs.get("spawn_volumes"),
            max_children=int(kwargs.get("max_children") or 0),
            note=str(kwargs.get("note") or ""),
        )
        view = dict(row)
        view.pop("token_hash", None)
        view["token"] = plaintext
        if kwargs.get("install"):
            try:
                view["installed"] = agent_mod.install_token(
                    self.cfg, instance, plaintext, db=self.db, pve=self.pve)
            except Exception:
                self.db.revoke_token(int(row["id"]))
                raise
        return view

    def token_install_cli(self, instance: str) -> dict[str, Any]:
        return agent_mod.install_cli(self.cfg, instance, db=self.db, pve=self.pve)

    def gpu_set_mode(self, instance: str, mode: str) -> dict[str, Any]:
        return self.provisioner.set_gpu_mode(instance, mode)

    def names(self) -> dict[str, Any]:
        return {"entries": self.provisioner.guest_names()}

    def names_sync(self, name: str | None = None) -> dict[str, Any]:
        return self.provisioner.sync_names(name)

    def _exposures(self) -> Any:
        from .expose import Exposures

        return Exposures(self.cfg, str(self.cfg["db_path"]), self.pve)

    def exposures(self) -> list[dict[str, Any]]:
        return self._exposures().list()

    def exposure_add(self, name: str, instance: str, guest_port: int,
                     listen_port: int | None = None) -> dict[str, Any]:
        # The listener belongs to mvm-api; direct mode has none to talk to.
        raise CliError(
            "publishing an internal port needs the API (it owns the listener);"
            " start mvm-api, or use `mvm api serve` for a standalone instance"
        )

    def exposure_remove(self, name: str) -> dict[str, Any]:
        raise CliError("removing an exposure needs the API (see `mvm expose ls`)")

    # -- operators -----------------------------------------------------
    def operators(self) -> dict[str, Any]:
        import pwd as pwd_mod

        settings = socket_settings(self.cfg)
        rows = []
        for entry in read_operators(settings["operators"]):
            row: dict[str, Any] = {"entry": entry, "uid": None, "user": None}
            try:
                account = (pwd_mod.getpwuid(int(entry)) if entry.isdigit()
                           else pwd_mod.getpwnam(entry))
            except (KeyError, ValueError):
                row["note"] = "unknown user (kept as written)"
            else:
                row.update(uid=account.pw_uid, user=account.pw_name)
            rows.append(row)
        return {"file": settings["operators"], "groups": settings["groups"],
                "operators": rows}

    def operator_add(self, user: str) -> dict[str, Any]:
        import pwd as pwd_mod

        settings = socket_settings(self.cfg)
        path = settings["operators"]
        if not path:
            raise CliError("api.socket_operators_file is empty; set it to manage"
                           " operators, or use api.socket_groups")
        try:
            account = (pwd_mod.getpwuid(int(user)) if user.isdigit()
                       else pwd_mod.getpwnam(user))
        except (KeyError, ValueError) as exc:
            raise CliError(f"no such local user: {user}") from exc
        entries = read_operators(path)
        if account.pw_name not in entries and str(account.pw_uid) not in entries:
            entries.append(account.pw_name)
            write_operators(path, entries)
        return {"file": path, "user": account.pw_name, "uid": account.pw_uid,
                "operators": entries}

    def operator_remove(self, user: str) -> dict[str, Any]:
        import pwd as pwd_mod

        path = socket_settings(self.cfg)["operators"]
        entries = read_operators(path)
        names = {user}
        try:
            names.add(pwd_mod.getpwuid(int(user)).pw_name if user.isdigit()
                      else pwd_mod.getpwnam(user).pw_name)
        except (KeyError, ValueError):
            pass
        kept = [item for item in entries if item not in names]
        if len(kept) == len(entries):
            raise CliError(f"{user} is not in {path}")
        write_operators(path, kept)
        return {"file": path, "removed": user, "operators": kept}

    def token_list(self) -> list[dict[str, Any]]:
        rows = self.db.list_tokens(include_revoked=True)
        for row in rows:
            row.pop("token_hash", None)
        return rows

    def token_revoke(self, token_id: int) -> dict[str, Any]:
        if not self.db.revoke_token(token_id):
            raise CliError(f"no live token with id {token_id}")
        return {"id": token_id, "revoked": True}

    # -- cua spaces ----------------------------------------------------
    def _spaces(self) -> Spaces:
        return Spaces(self.cfg, self.db, self.pve)

    def _images(self) -> Images:
        return Images(self.cfg, self.db, self.pve)

    def spaces_list(self) -> list[dict[str, Any]]:
        return self._spaces().list()

    def space_get(self, name: str) -> dict[str, Any]:
        return self._spaces().get(name)

    def space_create(self, name: str, **kwargs: Any) -> dict[str, Any]:
        return self._spaces().create(
            name,
            image=kwargs.get("image") or None,
            cpus=kwargs.get("cpus"),
            memory_mb=kwargs.get("memory_mb"),
            disk_gb=kwargs.get("disk_gb"),
            env=kwargs.get("env") or None,
            ready_timeout_secs=kwargs.get("ready_timeout_secs"),
            dry_run=bool(kwargs.get("dry_run")),
        )

    def space_power(self, name: str, action: str) -> dict[str, Any]:
        spaces = self._spaces()
        return spaces.start(name) if action == "start" else spaces.stop(name)

    def space_delete(self, name: str) -> dict[str, Any]:
        return self._spaces().delete(name)

    def space_exec(self, name: str, argv: list[str],
                   env: dict[str, str] | None = None,
                   timeout: int = 120) -> dict[str, Any]:
        return self._spaces().exec(name, argv, env=env, timeout=timeout)

    def spaces_images(self) -> dict[str, Any]:
        from .config import spaces_settings

        settings = spaces_settings(self.cfg)
        return {
            "images": self._images().list(),
            "offered": settings["images"],
            "default": settings["default_image"],
        }

    def space_image_build(self, reference: str) -> dict[str, Any]:
        return self._images().build(reference)

    def space_publish(self, name: str, action: str) -> dict[str, Any]:
        spaces = self._spaces()
        return spaces.publish(name) if action == "publish" else spaces.unpublish(name)

    def space_resize(self, name: str, *, disk_gb: int | None,
                     grow_gb: int | None, dry_run: bool) -> dict[str, Any]:
        return self._spaces().resize(name, disk_gb=disk_gb, grow_gb=grow_gb,
                                     dry_run=dry_run)

    def space_volume(self, name: str, action: str, volume: str,
                     *, mount_path: str | None, read_only: bool,
                     no_restart: bool) -> dict[str, Any]:
        spaces = self._spaces()
        if action == "attach":
            return spaces.attach_volume(name, volume, mount_path,
                                        read_only=read_only,
                                        no_restart=no_restart)
        return spaces.detach_volume(name, volume, no_restart=no_restart)

    def spaces_autogrow(self, *, dry_run: bool) -> dict[str, Any]:
        return self._spaces().autogrow(dry_run=dry_run)



def require_root(what: str = "this command") -> None:
    if os.geteuid() != 0:
        raise CliError(
            f"{what} needs root (pct/pvesm and the state database are root-only)"
            " - run with sudo"
        )


def get_backend(cfg: dict[str, Any], *, force_direct: bool = False) -> Any:
    """The local backend: mvm-api when usable, else (root only) direct.

    A non-root user never falls back: direct operation could not work for them
    anyway, and the precise API error (not running / not in the group) is far
    more useful than "run with sudo".
    """
    mode = str(cfg.get("mode", "api")).lower()
    if mode not in {"api", "direct"}:
        raise CliError(f"invalid mode {mode!r} in config (expected 'api' or 'direct')")
    if not force_direct and mode == "api":
        client = ApiBackend(cfg)
        try:
            client.check()
            return client
        except CliError as exc:
            if os.geteuid() != 0:
                raise
            print(f"mvm: warning: {exc}; falling back to direct mode", file=sys.stderr)
    require_root("direct mode")
    require_config_file(str(cfg.get("_path")))
    return DirectBackend(cfg)


def provider_registry(cfg: dict[str, Any]) -> ProviderRegistry:
    """Parse the ``providers:`` block (strict provider-name resolution)."""
    return ProviderRegistry.from_config(cfg)


class ForwardedRemoteClient(RemoteClient):
    """A remote provider reached through the local mvm-api.

    Provider token files stay root-only; a local operator who cannot read them
    asks the daemon (over the operator socket) to make the call on their
    behalf.  The method surface is :class:`RemoteClient`'s - only the transport
    differs.
    """

    def __init__(self, provider: Any, local: ApiBackend):
        super().__init__(provider)
        self.local = local

    def request(self, method: str, path: str, body: Any = None, *,
                timeout: float | None = None) -> Any:
        try:
            return self.local.provider_forward(
                self.provider.name, method.upper(), path, body,
                timeout=float(timeout or self.provider.timeout or 10),
            )
        except ApiClientError as exc:
            # The daemon's message already names the provider.
            raise ProviderError(str(exc)) from exc
        except CliError as exc:
            raise ProviderError(f"{self.provider.label()}: {exc}") from exc


def remote_client(cfg: dict[str, Any], provider: Any) -> RemoteClient:
    """Direct HTTP when we can read the provider token, else via mvm-api."""
    path = str(provider.token_file or "")
    if os.geteuid() == 0 or (path and os.access(path, os.R_OK)):
        return RemoteClient(provider)
    return ForwardedRemoteClient(provider, ApiBackend(cfg))


def backend_for(cfg: dict[str, Any], provider_name: str | None = None) -> Any:
    """Backend for one provider.

    The local provider keeps the existing path (``get_backend``).  A remote
    provider is always reached over HTTP (directly, or relayed by the local
    API when its token is root-only); it never executes anything on the local
    node.

    Unknown provider names raise :class:`ProviderConfigError` - there is no
    silent fallback to ``local``.
    """
    provider = provider_registry(cfg).get(provider_name)
    if provider.is_local:
        return get_backend(cfg)
    return remote_client(cfg, provider)


def _run_console(sock: socket.socket, leftover: bytes) -> int:
    """Second half of ``mvm enter``: pass our stdio, relay resizes, wait."""
    saved = None
    try:
        import termios

        if os.isatty(0):
            saved = termios.tcgetattr(0)
    except (ImportError, OSError):
        termios = None  # type: ignore[assignment]

    def on_winch(_signum: int, _frame: Any) -> None:
        try:
            sock.send(b"winch\n")
        except OSError:
            pass

    previous = signal.signal(signal.SIGWINCH, on_winch)
    try:
        if saved is not None:
            # Raw mode: every key (Ctrl-C, Ctrl-Z, arrows) goes to the guest.
            # The daemon relays our terminal to the console; we restore below.
            import tty

            tty.setraw(0, termios.TCSANOW)
        socket.send_fds(sock, [b"F"], [0, 1, 2])
        sock.settimeout(None)
        buffer = leftover
        while b"\n" not in buffer:
            chunk = sock.recv(64)
            if not chunk:
                break
            buffer += chunk
        line = buffer.split(b"\n", 1)[0].decode("ascii", "replace").strip()
        if line.startswith("exit "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return 1
        print("mvm: console connection lost", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGWINCH, previous)
        if saved is not None and termios is not None:
            try:
                termios.tcsetattr(0, termios.TCSADRAIN, saved)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

def _print_plan(plan: dict[str, Any]) -> None:
    print(
        f"DRY-RUN  instance={plan.get('name')} vmid={plan.get('vmid')}"
        f" node={plan.get('node')} profile={(plan.get('profile') or {}).get('name')}"
        f" template={plan.get('template')}"
    )
    placement = plan.get("placement") or {}
    chosen = placement.get("chosen") or {}
    if chosen:
        print(
            f"  placement: {chosen.get('node')} score={chosen.get('score')}"
            f" (cpu_free={chosen.get('cpu_free_ratio')}"
            f" mem_free={chosen.get('mem_free_ratio')}"
            f" disk_free={chosen.get('disk_free_ratio')})"
        )
        for entry in placement.get("excluded") or []:
            print(f"  skipped {entry['node']}: " + "; ".join(entry.get("reasons") or []))
    gpu_plan = plan.get("gpu_plan")
    if gpu_plan:
        print(
            f"  GPU: {gpu_plan.get('lease_id') or gpu_plan['gpu_id']}"
            f" ({gpu_plan['vendor']} {gpu_plan['model']}) mode={plan.get('gpu_mode')}"
        )
        for line in gpu_plan.get("allow_lines") or []:
            print(f"    lxc.cgroup2.devices.allow: {line}")
        for line in gpu_plan.get("mount_entries") or []:
            print(f"    lxc.mount.entry: {line}")
        for warning in gpu_plan.get("warnings") or []:
            print(f"    warning: {warning}")
    for volume in plan.get("volumes") or []:
        print(
            f"  volume: {volume['volume']} -> {volume['mount_path']}"
            f" ({volume['host_path']}, node={volume.get('node')}, pct {volume['mp']})"
        )
    print("  commands (nothing was executed):")
    for command in plan.get("commands") or []:
        print(f"    # {command['description']}")
        print(f"    sudo {shell_join(command['argv'])}")


def _instance_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        lease = row.get("gpu_lease") or {}
        out.append(
            {
                "name": row.get("name"),
                "vmid": row.get("vmid"),
                "node": row.get("node") or "-",
                "profile": row.get("profile"),
                "state": row.get("state", row.get("db_state")),
                "gpu": row.get("gpu_id") or "-",
                "mode": lease.get("mode", "-") if lease else "-",
                "created_at": row.get("created_at", ""),
            }
        )
    return out


def _volume_rows(volumes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for volume in volumes:
        attachments = volume.get("attachments") or []
        if attachments:
            attached_to = ", ".join(item["instance"] for item in attachments)
            mount = ", ".join(item.get("mount_path") or "" for item in attachments)
        else:
            attached_to = "-"
            mount = "-"
        rows.append(
            {
                "name": volume["name"],
                "node": volume.get("node") or "-",
                "attached_to": attached_to,
                "mount": mount,
                "created_at": volume.get("created_at", ""),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_create(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = backend_for(cfg, getattr(args, "provider", None))
    gpu_id = args.gpu
    volumes: list[tuple[str, str]] = []
    for spec in args.volume or []:
        if ":" not in spec:
            raise CliError(f"--volume {spec!r} must be NAME:/mount/path")
        volume_name, mount_path = spec.split(":", 1)
        volumes.append((volume_name, mount_path))
    result = backend.create(
        args.name,
        profile=args.profile,
        template=args.template,
        gpu_id=gpu_id,
        cores=args.cores,
        memory=args.memory,
        ip=args.ip,
        onboot=args.onboot,
        tags=args.tags,
        start=not args.no_start,
        dry_run=args.dry_run,
        volumes=volumes,
        gpu_mode=getattr(args, "gpu_mode", None),
    )
    if args.output == "json":
        _emit_json(result)
    elif args.dry_run:
        _print_plan(result)
    else:
        print(
            f"created {result['name']} vmid={result['vmid']} node={result['node']}"
            f" profile={result['profile']['name']}"
            f" state={'running' if result['start'] else 'stopped'}"
        )
        if result.get("gpu_id"):
            print(f"  gpu: {result['gpu_id']} ({result.get('gpu_mode')})")
        for volume in result.get("volumes") or []:
            print(f"  volume: {volume['volume']} -> {volume['mount_path']}")
    return 0


LOCAL_ONLY_COLUMNS = [
    ("name", "NAME"),
    ("vmid", "VMID"),
    ("node", "NODE"),
    ("profile", "PROFILE"),
    ("state", "STATE"),
    ("gpu", "GPU"),
    ("created_at", "CREATED"),
]

FEDERATED_COLUMNS = [("provider", "PROVIDER"), *LOCAL_ONLY_COLUMNS]


def cmd_list(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    provider_name = getattr(args, "provider", None)
    want_all = bool(getattr(args, "all", False))
    if want_all and provider_name:
        raise CliError("--all and --provider are mutually exclusive")
    if not want_all and not provider_name:
        # Unchanged local-only behaviour (same columns, same fallback path).
        backend = get_backend(cfg)
        rows = _instance_rows(backend.list_instances())
        if args.output == "json":
            _emit_json(rows)
        else:
            _emit_table(rows, LOCAL_ONLY_COLUMNS)
        return 0

    registry = provider_registry(cfg)
    names = [provider.name for provider in registry.all()] if want_all else [provider_name]
    rows: list[dict[str, Any]] = []
    failures: list[tuple[str, str]] = []
    for name in names:
        provider = registry.get(name)
        try:
            backend = (get_backend(cfg) if provider.is_local
                       else remote_client(cfg, provider))
            instances = backend.list_instances()
        except (ProviderError, CliError, ApiClientError, PveError) as exc:
            failures.append((name, str(exc)))
            continue
        for instance in instances:
            row = _instance_rows([instance])[0]
            row["provider"] = name
            rows.append(row)
    if args.output == "json":
        _emit_json(rows)
    else:
        _emit_table(rows, FEDERATED_COLUMNS)
    for name, message in failures:
        print(f"mvm: warning: provider {name}: {message}", file=sys.stderr)
    if failures and not rows and not want_all:
        return 1
    return 0


def cmd_inspect(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = backend_for(cfg, getattr(args, "provider", None))
    data = backend.inspect(args.name)
    if args.output == "json":
        _emit_json(data)
        return 0
    inst = data.get("instance") or {}
    live = data.get("live") or {}
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    _emit_kv(
        [
            ("name", inst.get("name")),
            ("vmid", inst.get("vmid")),
            ("node", data.get("node")),
            ("profile", inst.get("profile")),
            ("template", inst.get("template")),
            ("db_state", inst.get("state")),
            ("live_state", (live or {}).get("status", "missing")),
            ("created_at", inst.get("created_at")),
            ("tags", inst.get("tags")),
            ("gpu_id", inst.get("gpu_id") or "-"),
            ("gpu_mode", inst.get("gpu_mode") or "-"),
            ("gpu_lease", data.get("gpu_lease") or "-"),
            ("volumes", data.get("volumes") or []),
            ("hostname", config.get("hostname")),
            ("cores", config.get("cores")),
            ("memory", config.get("memory")),
            ("net0", config.get("net0")),
        ]
    )
    return 0


def cmd_power(action: str):
    def handler(cfg: dict[str, Any], args: argparse.Namespace) -> int:
        backend = backend_for(cfg, getattr(args, "provider", None))
        result = backend.power(args.name, action)
        if args.output == "json":
            _emit_json(result)
        else:
            print(
                f"{action}: {result.get('name')} vmid={result.get('vmid')}"
                f" node={result.get('node')} state={result.get('state')}"
            )
        return 0

    return handler


def cmd_destroy(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = backend_for(cfg, getattr(args, "provider", None))
    result = backend.destroy(args.name, dry_run=args.dry_run, force=args.force)
    if args.output == "json":
        _emit_json(result)
    elif args.dry_run:
        _print_plan(result)
    else:
        print(f"destroyed {result['name']} (vmid {result['vmid']} on {result['node']})")
    return 0


def cmd_enter(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    provider_name = getattr(args, "provider", None)
    if provider_name and provider_name != LOCAL_PROVIDER_NAME:
        provider = provider_registry(cfg).get(provider_name)
        raise CliError(
            f"interactive enter is local-only: {provider.label()} cannot hand you"
            f" a console over HTTP. Try: mvm exec --provider {provider.name}"
            f" {args.guest} -- <command>, or run `mvm enter` on the remote host."
        )
    backend = get_backend(cfg)
    if args.dry_run:
        return backend.console(args.guest, dry_run=True)
    # A shell that survives a closed terminal, a dropped connection and an
    # mvm-api restart: the session holder owns the pty, this CLI only attaches.
    return _attach_or_start(cfg, backend, args.guest, "", reuse=True)


def cmd_exec(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    command = [item for item in (args.command or []) if item != "--"]
    stdin_flag = bool(getattr(args, "stdin", False))
    # argparse's REMAINDER swallows options written after the guest name, so
    # `mvm exec POD --stdin -- CMD` must work as well as the canonical form.
    while command and command[0] == "--stdin":
        command.pop(0)
        stdin_flag = True
    if not command:
        raise CliError("exec needs a command, e.g. mvm exec NAME -- uname -a")
    provider_name = getattr(args, "provider", None)
    if getattr(args, "tty", False):
        if provider_name and provider_name != LOCAL_PROVIDER_NAME:
            provider = provider_registry(cfg).get(provider_name)
            raise CliError(
                f"--tty is local-only: {provider.label()} cannot allocate a"
                " terminal. Use `mvm exec` without --tty for remote providers."
            )
        backend = get_backend(cfg)
        return _attach_or_start(cfg, backend, args.guest, " ".join(command),
                               reuse=False)
    stdin = None
    if stdin_flag:
        if getattr(args, "tty", False):
            raise CliError("--stdin and --tty cannot be used together")
        stdin = sys.stdin.buffer.read()
    backend = backend_for(cfg, provider_name)
    if stdin is None:
        result = backend.exec(args.guest, command, timeout=args.timeout)
    else:
        result = backend.exec(args.guest, command, timeout=args.timeout,
                              stdin=stdin)
    if args.output == "json":
        _emit_json(result)
        return 0 if result.get("success") else 1
    sys.stdout.write(result.get("stdout") or "")
    sys.stderr.write(result.get("stderr") or "")
    return int(result.get("returncode", 0))


def cmd_logs(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    result = backend.logs(args.guest, lines=args.lines)
    if args.output == "json":
        _emit_json(result)
    else:
        print(str(result.get("log") or "").rstrip())
    return 0


def cmd_nodes(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    data = backend.nodes()
    if args.output == "json":
        _emit_json(data)
        return 0
    print(
        f"local node: {data.get('local_node')}   placement pool:"
        f" {data.get('configured_nodes') or 'auto (all nodes)'}"
    )
    rows = []
    for node in data.get("nodes", []):
        maxmem = int(node.get("maxmem") or 0)
        mem = int(node.get("mem") or 0)
        mem_free = max(maxmem - mem, 0)
        storage = node.get("rootfs_storage") or {}
        gpus = node.get("gpus") or []
        rows.append(
            {
                "node": node["node"],
                "status": node["status"],
                "cores": node.get("maxcpu"),
                "cpu_free": f"{max(0.0, 1.0 - float(node.get('cpu') or 0)) * 100:.0f}%",
                "mem_free": f"{_human_bytes(mem_free)}/{_human_bytes(maxmem)}",
                "disk_avail": _human_bytes(storage.get("avail")),
                "guests": node.get("guests", 0),
                "gpus": ", ".join(gpu["id"] for gpu in gpus) or "-",
                "placement": "yes" if node.get("placement") else "no",
            }
        )
    _emit_table(
        rows,
        [
            ("node", "NODE"),
            ("status", "STATUS"),
            ("cores", "CORES"),
            ("cpu_free", "CPU_FREE"),
            ("mem_free", "MEM_FREE"),
            ("disk_avail", "DISK_AVAIL"),
            ("guests", "GUESTS"),
            ("gpus", "GPUS"),
            ("placement", "POOL"),
        ],
    )
    return 0


def cmd_gpu_list(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    data = backend.gpus()
    if args.output == "json":
        _emit_json(data)
        return 0
    rows = []
    for gpu in data.get("gpus", []):
        lease = gpu.get("lease") or {}
        holders = gpu.get("leases") or ([lease] if lease else [])
        modes = {str(row.get("mode") or "") for row in holders}
        rows.append(
            {
                "node": gpu.get("node") or "-",
                "id": gpu["id"],
                "vendor": gpu["vendor"],
                "model": gpu["model"],
                "online": "yes" if gpu["online"] else "no",
                "remote": "yes" if gpu.get("remote") else "no",
                "devices": gpu["device_count"],
                "lease": ", ".join(str(row.get("instance")) for row in holders) or "-",
                "mode": ", ".join(sorted(m for m in modes if m)) or gpu.get("mode", "-"),
                "available": "yes" if gpu.get("available") else "no",
            }
        )
    allow = "shared allowed" if data.get("allow_shared", True) else "shared disabled"
    print(f"gpu allocation mode: {data.get('mode')} ({allow})")
    _emit_table(
        rows,
        [
            ("node", "NODE"),
            ("id", "ID"),
            ("vendor", "VENDOR"),
            ("model", "MODEL"),
            ("online", "ONLINE"),
            ("remote", "REMOTE"),
            ("devices", "DEVS"),
            ("lease", "LEASED_TO"),
            ("mode", "MODE"),
            ("available", "AVAILABLE"),
        ],
    )
    return 0


def cmd_gpu_mode(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Switch one instance's GPU lease between shared and exclusive."""
    backend = get_backend(cfg)
    result = backend.gpu_set_mode(args.instance, args.lease_mode)
    if args.output == "json":
        _emit_json(result)
        return 0
    print(
        f"{result['instance']}: GPU {result.get('gpu_id') or '-'}"
        f" lease mode = {result['mode']}"
    )
    others = [row for row in (result.get("leases") or [])
              if str(row.get("instance")) != result["instance"]]
    if others:
        print("  shared with: "
              + ", ".join(f"{row['instance']} ({row['mode']})" for row in others))
    return 0


def cmd_guests(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    data = backend.guests()
    if args.output == "json":
        _emit_json(data)
        return 0
    rows = [
        {
            "vmid": guest.get("vmid"),
            "node": guest.get("node"),
            "name": guest.get("name"),
            "type": guest.get("type"),
            "status": guest.get("status"),
            "managed": "yes" if guest.get("managed") else "no",
        }
        for guest in data.get("guests", [])
    ]
    _emit_table(
        rows,
        [
            ("vmid", "VMID"),
            ("node", "NODE"),
            ("name", "NAME"),
            ("type", "TYPE"),
            ("status", "STATUS"),
            ("managed", "MVM"),
        ],
    )
    return 0


def cmd_profile_list(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    profiles = backend.profiles()
    if args.output == "json":
        _emit_json(profiles)
        return 0
    rows = [
        {
            "name": profile["name"],
            "cores": profile["cores"],
            "memory_gb": profile["memory_gb"],
            "swap_mb": profile["swap_mb"],
            "disk_gb": profile["disk_gb"],
            "gpu": "yes" if profile["gpu"] else "no",
            "unprivileged": "yes" if profile["unprivileged"] else "no",
            "description": profile["description"],
        }
        for profile in profiles
    ]
    _emit_table(
        rows,
        [
            ("name", "NAME"),
            ("cores", "CORES"),
            ("memory_gb", "MEM_GB"),
            ("swap_mb", "SWAP_MB"),
            ("disk_gb", "DISK_GB"),
            ("gpu", "GPU"),
            ("unprivileged", "UNPRIV"),
            ("description", "DESCRIPTION"),
        ],
    )
    return 0


def cmd_volume(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    action = args.volume_action
    if action == "create":
        result = backend.volume_create(args.name)
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"created volume {result['name']} at {result['path']} (node {result['node']})")
        return 0
    if action == "adopt":
        result = backend.volume_adopt(args.source, args.name or "")
        if args.output == "json":
            _emit_json(result)
        else:
            print(
                f"adopted {result['path']} as volume '{result['name']}' "
                f"(node {result['node']})"
            )
        return 0
    if action in {"list", "ls"}:
        volumes = backend.volume_list()
        if args.output == "json":
            _emit_json(volumes)
        else:
            _emit_table(
                _volume_rows(volumes),
                [
                    ("name", "NAME"),
                    ("node", "NODE"),
                    ("attached_to", "ATTACHED-TO"),
                    ("mount", "MOUNT"),
                    ("created_at", "CREATED"),
                ],
            )
        return 0
    if action in {"inspect", "show"}:
        data = backend.volume_get(args.name)
        if args.output == "json":
            _emit_json(data)
        else:
            attachments = data.get("attachments") or []
            _emit_kv(
                [
                    ("name", data.get("name")),
                    ("source", data.get("path")),
                    ("node", data.get("node")),
                    ("shared", data.get("shared")),
                    ("exists", data.get("exists")),
                    ("disk_usage", _human_bytes(data.get("disk_usage_bytes"))),
                    (
                        "filesystem_free",
                        _human_bytes((data.get("filesystem") or {}).get("free_bytes"))
                        if data.get("filesystem")
                        else "-",
                    ),
                    ("created_at", data.get("created_at")),
                    (
                        "attachments",
                        [
                            f"{row['instance']} -> {row['mount_path']}"
                            for row in attachments
                        ]
                        or "-",
                    ),
                ]
            )
        return 0
    if action == "attach":
        instance = args.instance or args.instance_opt
        if not instance:
            raise CliError("volume attach needs an instance: mvm volume attach NAME INSTANCE")
        result = backend.volume_attach(
            args.name, instance, args.path,
            no_restart=args.no_restart, shared=bool(getattr(args, "shared", False)),
        )
        if args.output == "json":
            _emit_json(result)
        else:
            print(
                f"attached volume {result['volume']} to {result['instance']}"
                f" at {result['mount_path']} ({result['mp']} on {result['node']})"
            )
            if result.get("restarted"):
                print("  container was stopped, mount added and started again")
            if result.get("moved_from"):
                moved = ", ".join(item["instance"] for item in result["moved_from"])
                print(f"  moved from: {moved}")
            if result.get("shared"):
                print("  shared: other containers keep this volume mounted")
        return 0
    if action == "detach":
        instance = args.instance or args.instance_opt
        result = backend.volume_detach(
            args.name, instance, no_restart=args.no_restart
        )
        if args.output == "json":
            _emit_json(result)
        else:
            print(
                f"detached volume {result['volume']} from {result['instance']}"
                f" ({result['mp']} on {result['node']})"
            )
            if result.get("restarted"):
                print("  container was stopped, mount removed and started again")
        return 0
    if action in {"rm", "remove"}:
        result = backend.volume_remove(args.name, force=args.force, keep=args.keep_directory)
        if args.output == "json":
            _emit_json(result)
        else:
            note = "directory kept" if not result.get("directory_removed") else "directory removed"
            print(f"removed volume {result['name']} ({note})")
        return 0
    raise CliError(f"unknown volume action: {action}")


def cmd_ip(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    report = backend.ip_pool()
    if args.output == "json":
        _emit_json(report)
        return 0
    if not report.get("configured"):
        print("no IP pool configured (network.ip_pool.start/end)")
        return 0
    print(
        f"pool {report['range']} (/{report['cidr']})  "
        f"total={report['total']} used={report['used']} free={report['free']}"
    )
    rows = [
        row for row in report["addresses"]
        if row["instance"] or row["excluded"]
    ]
    if rows:
        _emit_table(rows, [("ip", "ADDRESS"), ("instance", "INSTANCE"),
                           ("excluded", "EXCLUDED")])
    return 0


def cmd_prune(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Clean up mvm-named guests that the database does not know about."""
    backend = get_backend(cfg)
    result = backend.prune_orphans(
        dry_run=not args.force,
        force=args.purge,
        include_running=args.include_running,
    )
    if args.output == "json":
        _emit_json(result)
        if result.get("skipped"):
            return 1
        return 0
    orphans = result.get("orphans") or []
    if not orphans:
        print("no orphan containers: every mvm-named guest in the vmid pool is"
              " owned by mvm")
        return 0
    rows = [
        {
            "vmid": row.get("vmid"),
            "name": row.get("name"),
            "status": row.get("status"),
            "action": row.get("action"),
            "error": row.get("error") or "",
        }
        for row in orphans
    ]
    _emit_table(
        rows,
        [("vmid", "VMID"), ("name", "NAME"), ("status", "STATUS"),
         ("action", "ACTION"), ("error", "ERROR")],
    )
    destroyed = len(result.get("destroyed") or [])
    if result.get("dry_run"):
        print(f"\nDRY-RUN: {len(orphans)} orphan(s) would be destroyed."
              " Re-run with --force to delete them (stopped only; add"
              " --include-running for running ones).")
        return 0
    print(f"\ndestroyed {destroyed} orphan(s)")
    for row in result.get("skipped") or []:
        print(f"  skipped {row.get('vmid')} {row.get('name')}:"
              f" {row.get('error') or row.get('action')}")
    return 0 if destroyed or not result.get("skipped") else 1


def cmd_reconcile(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    report = backend.reconcile(
        fix=args.fix, include_remote=bool(getattr(args, "include_remote", False))
    )
    if args.output == "json":
        _emit_json(report)
    else:
        counts = report.get("counts", {})
        print(
            f"reconcile local_node={report.get('local_node')}"
            f" nodes={report.get('nodes')} fix={report.get('fix')}"
            f" db_instances={counts.get('db_instances')} pve_guests={counts.get('pve_guests')}"
        )
        if report.get("pve_error"):
            print(f"  pve error: {report['pve_error']}")
        sections = [
            ("DB-only (owned but missing on any node)", report.get("db_only") or []),
            ("Proxmox-only mvm-named orphans", report.get("pve_only") or []),
            ("State drift", report.get("state_drift") or []),
            ("Node drift", report.get("node_drift") or []),
            ("Stale GPU leases", report.get("stale_gpu_leases") or []),
            ("Running on a GPU with no lease", report.get("missing_gpu_leases") or []),
            ("Stale volume attachments", report.get("stale_volume_attachments") or []),
            ("Missing volume directories", report.get("missing_volume_dirs") or []),
        ]
        for title, rows in sections:
            print(f"\n{title}: {len(rows)}")
            for row in rows:
                print(f"  - {json.dumps(row, default=str)}")
        ignored = report.get("ignored") or []
        print(f"\nUnowned containers ignored: {len(ignored)}")
        for row in ignored:
            classification = row.get("classification")
            if classification == "space-template":
                note = "mvm Space image template (not an instance), left alone"
            elif classification == "space":
                note = "mvm Cua Space (see `mvm space ls`), left alone"
            else:
                note = "not mvm-managed, left untouched"
            print(
                f"  - vmid {row['vmid']} {row['name']!r} @ {row['node']}"
                f" ({row['status']}) -> {note}"
            )
        fixed = report.get("fixed") or []
        if report.get("fix"):
            print(f"\nFixed: {len(fixed)}")
            for row in fixed:
                print(f"  - {json.dumps(row, default=str)}")
        remote = report.get("remote")
        if remote is not None:
            print(f"\nRemote providers: {len(remote)}")
            for name, entry in remote.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("error"):
                    print(f"  - {name}: error: {entry['error']}")
                    continue
                remote_counts = entry.get("counts") or {}
                print(
                    f"  - {name}: local_node={entry.get('local_node')}"
                    f" drift={'yes' if entry.get('drift') else 'no'}"
                    f" db_instances={remote_counts.get('db_instances')}"
                    f" pve_guests={remote_counts.get('pve_guests')}"
                )
        print(
            f"\nSummary: drift={'yes' if report.get('drift') else 'no'}"
            f" fixed={counts.get('fixed', 0)}"
        )
    return 0


# ---------------------------------------------------------------------------
# scoped agent tokens
# ---------------------------------------------------------------------------



def _spawn_hardware(row: dict[str, Any]) -> str:
    """Compact view of a token's hardware grants for `mvm token ls`."""
    parts = []
    if row.get("spawn_gpu"):
        parts.append("gpu")
    volumes = str(row.get("spawn_volumes") or "")
    if volumes:
        parts.append("vol:" + volumes)
    return "+".join(parts) or "-"


def cmd_token(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    action = args.token_action
    backend = get_backend(cfg)

    if action == "whoami":
        result = backend.whoami()
        if args.output == "json":
            _emit_json(result)
        else:
            _emit_kv([(key, value) for key, value in result.items()])
        return 0

    if action == "install-cli":
        installed = backend.token_install_cli(args.instance)
        if args.output == "json":
            _emit_json(installed)
        else:
            print(f"installed the mvm CLI in {installed['instance']}")
            print(f"  binary: {installed['cli']}")
            print(f"  config: {installed['config']}")
            print(f"  api:    {installed['api_url']}")
        return 0

    if action == "issue":
        actions = args.actions
        if args.all_actions:
            actions = tokens_mod.WILDCARD
        if (args.spawn_profile or args.spawn_volume or args.spawn_gpu) and not actions:
            actions = ",".join(list(tokens_mod.DEFAULT_ACTIONS) + ["create", "delete"])
        result = backend.token_issue(
            args.instance,
            actions=actions,
            targets=list(args.target or []) or None,
            ttl=args.ttl,
            spawn_profiles=list(args.spawn_profile or []) or None,
            spawn_gpu=bool(args.spawn_gpu),
            spawn_volumes=list(args.spawn_volume or []) or None,
            max_children=args.max_children,
            note=args.note,
            install=bool(args.install),
        )
        installed = result.get("installed")
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"issued token #{result['id']} for {result['instance']}")
            print(f"  actions:  {result['actions']}")
            if result.get("targets"):
                print(f"  targets:  {result['targets']}")
            if result.get("spawn_profiles"):
                print(f"  spawn:    {result['spawn_profiles']}"
                      f" (max children {result.get('max_children')})")
            if result.get("spawn_gpu"):
                print("  gpu:      allowed (config must also set api.spawn.allow_gpu)")
            if result.get("spawn_volumes"):
                print(f"  volumes:  {result['spawn_volumes']}"
                      " (config must also list them in api.spawn.allowed_volumes)")
            print(f"  expires:  {result.get('expires_at') or 'never'}")
            print(f"  token:    {result['token']}")
            print("  (store it now: mvm only keeps a hash)")
            if installed:
                print(f"  installed in {result['instance']}: {installed['token_path']}"
                      f", {installed['env_path']}, {installed['cli']}")
                print("  inside the instance:")
                print("    mvm ls")
                print("    mvm exec web -- hostname")
        return 0

    if action in {"ls", "list"}:
        rows = backend.token_list()
        if args.output == "json":
            _emit_json(rows)
        else:
            _emit_table(
                [
                    {
                        "id": row["id"],
                        "instance": row["instance"],
                        "actions": row["actions"],
                        "targets": row.get("targets") or "-",
                        "spawn": row["spawn_profiles"] or "-",
                        "hw": _spawn_hardware(row),
                        "max": row["max_children"] or "-",
                        "expires": row["expires_at"] or "never",
                        "revoked": "yes" if row.get("revoked") else "no",
                        "note": row.get("note") or "",
                    }
                    for row in rows
                ],
                [
                    ("id", "ID"),
                    ("instance", "INSTANCE"),
                    ("actions", "ACTIONS"),
                    ("targets", "TARGETS"),
                    ("spawn", "SPAWN-PROFILES"),
                    ("hw", "HW"),
                    ("max", "MAX-CHILDREN"),
                    ("expires", "EXPIRES"),
                    ("revoked", "REVOKED"),
                    ("note", "NOTE"),
                ],
            )
        return 0

    if action in {"revoke", "rm"}:
        result = backend.token_revoke(args.id)
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"revoked token #{result['id']}")
        return 0

    raise CliError(f"unknown token action {action!r}")


def cmd_operator(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Who may use the operator socket: `mvm operator ls|add|rm`."""
    action = args.operator_action or "ls"
    backend = get_backend(cfg)
    if action == "add":
        result = backend.operator_add(args.user)
    elif action == "rm":
        result = backend.operator_remove(args.user)
    else:
        result = backend.operators()
    if action in {"add", "rm"}:
        if args.output == "json":
            _emit_json(result)
        else:
            verb = "added" if action == "add" else "removed"
            print(f"{verb} {result.get('user') or result.get('removed')}"
                  f" ({result['file']})")
            print("  effective immediately; no re-login or group needed")
        return 0
    if args.output == "json":
        _emit_json(result)
        return 0
    print(f"operators file: {result.get('file') or '-'}")
    print(f"extra groups:   {', '.join(result.get('groups') or []) or '-'}")
    rows = result.get("operators") or []
    if not rows:
        print("(root only; add a user with `sudo mvm operator add USER`)")
        return 0
    _emit_table(
        [
            {
                "user": row.get("user") or row.get("entry"),
                "uid": row.get("uid") if row.get("uid") is not None else "-",
                "note": row.get("note") or "",
            }
            for row in rows
        ],
        [("user", "USER"), ("uid", "UID"), ("note", "NOTE")],
    )
    return 0


def _attach_or_start(cfg: dict[str, Any], backend: Any, instance: str,
                    command: str, *, reuse: bool) -> int:
    """Attach to a live session of this instance, or start one and attach.

    ``reuse`` (``mvm enter``) rejoins the shell you detached from; without it
    (``mvm exec --tty``) a fresh session is created every time.
    """
    if reuse:
        try:
            rows = backend.sessions()
        except (CliError, ApiClientError):
            rows = []
        live = [row for row in rows
                if str(row.get("instance")) == instance
                and str(row.get("command") or "shell") == "shell"]
        if live:
            age = int((__import__("time").time() - float(live[0].get("started_at") or 0)))
            print(f"mvm: re-attaching to the running session of {instance}"
                  f" ({age // 60}m old); Ctrl-P Ctrl-Q detaches"
                  if age > 2 else "", file=sys.stderr)
            return backend.session_attach(str(live[0]["id"]))
    size = _terminal_size()
    state = backend.session_create(instance, command,
                                   rows=size[0], cols=size[1])
    return backend.session_attach(str(state["id"]))


def _terminal_size(default: tuple[int, int] = (24, 80)) -> tuple[int, int]:
    try:
        import fcntl
        import struct
        import termios

        if os.isatty(0):
            rows, cols = struct.unpack(
                "HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))[:2]
            if rows and cols:
                return int(rows), int(cols)
    except (ImportError, OSError):
        pass
    return default


def cmd_update(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Update the control plane from the repository's releases."""
    backend = get_backend(cfg)

    if args.rollback:
        result = backend.update_apply(rollback=True)
        _report_update(result, cfg, rolled_back=True)
        return 0

    if args.check or args.dry_run:
        prepared = backend.update_check()
        if args.output == "json":
            _emit_json(prepared)
            return 0
        print(f"current: {prepared['current']}")
        print(f"latest:  {prepared['latest']} ({prepared['tag']})")
        if prepared["newer"]:
            print(f"  wheel:  {prepared['wheel']}")
            print("  run `mvm update` to install it")
        else:
            print("  already up to date")
        return 0

    result = backend.update_apply(version=args.version,
                                  no_restart=args.no_restart)
    _report_update(result, cfg)
    if result.get("restart_required"):
        print("restart mvm-api to finish: sudo systemctl restart mvm-api")
        return 0
    _wait_for_version(cfg, result["installed"])
    return 0


def _report_update(result: dict[str, Any], cfg: dict[str, Any], *,
                   rolled_back: bool = False) -> None:
    if rolled_back:
        print("rolled back to the previous package")
    else:
        print(f"installed mvm {result['installed']} ({result.get('tag')})")
        print(f"  sha256: {result.get('sha256')}")
        if result.get("backup"):
            print(f"  previous package kept at {result['backup']}")
    if result.get("restart_scheduled"):
        print("  mvm-api restarts in a moment")


def _wait_for_version(cfg: dict[str, Any], expected: str,
                      timeout: float = 90.0) -> None:
    """Wait until the restarted API reports the version we just installed."""
    import time

    deadline = time.time() + timeout
    seen = ""
    while time.time() < deadline:
        time.sleep(1.5)
        try:
            seen = str(ApiBackend(cfg).health().get("version") or "")
        except (CliError, ApiClientError):
            continue          # still restarting
        if seen == expected:
            print(f"  mvm-api is running {seen}")
            return
        if seen:
            break
    print(f"  mvm-api reports {seen or 'nothing yet'};"
          " see `systemctl status mvm-api` if it does not come back")


def cmd_session(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Persistent pod sessions: new / ls / attach / kill."""
    backend = get_backend(cfg)
    action = args.session_action or "ls"

    if action == "new":
        command = " ".join(args.command or [])
        result = backend.session_create(args.instance, command)
        if args.output == "json":
            _emit_json(result)
            return 0
        print(f"session {result['id']} on {result['instance']}"
              f" ({result.get('command') or 'shell'})")
        if args.attach:
            return backend.session_attach(str(result["id"]))
        print(f"  attach with: mvm session attach {result['id']}")
        return 0

    if action in {"attach", "a"}:
        return backend.session_attach(args.session, dry_run=args.dry_run)

    if action in {"kill", "rm"}:
        result = backend.session_kill(args.session)
        print(f"killed session {result.get('id')} ({result.get('instance')})")
        return 0

    rows = backend.sessions()
    if args.output == "json":
        _emit_json(rows)
        return 0
    if not rows:
        print("(no sessions)  start one with: mvm session new POD")
        return 0
    _emit_table(
        [
            {
                "id": row.get("id"),
                "instance": row.get("instance"),
                "command": row.get("command") or "shell",
                "age": f"{int((__import__('time').time() - float(row.get('started_at') or 0)) // 60)}m",
                "size": f"{row.get('rows')}x{row.get('cols')}",
            }
            for row in rows
        ],
        [("id", "ID"), ("instance", "INSTANCE"), ("command", "COMMAND"),
         ("age", "AGE"), ("size", "SIZE")],
    )
    return 0


def cmd_dns(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Pod-to-pod names (`mvm dns ls|sync`)."""
    backend = get_backend(cfg)
    action = args.dns_action or "ls"
    if action == "sync":
        result = backend.names_sync(getattr(args, "instance", None))
        if args.output == "json":
            _emit_json(result)
            return 0
        print(f"names: {len(result.get('entries') or {})}")
        for name in result.get("updated") or []:
            print(f"  updated {name}")
        for row in result.get("skipped") or []:
            print(f"  skipped {row.get('name')}: {row.get('reason')}")
        return 0
    result = backend.names()
    entries = result.get("entries") or {}
    if args.output == "json":
        _emit_json(result)
        return 0
    if not entries:
        print("(no running instances with an address)")
        return 0
    _emit_table(
        [{"name": name, "address": entries[name], "fqdn": f"{name}.mvm"}
         for name in sorted(entries)],
        [("name", "NAME"), ("address", "ADDRESS"), ("fqdn", "ALIAS")],
    )
    return 0


def cmd_expose(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Publish a pod port on the bridge address (pod-to-pod only)."""
    backend = get_backend(cfg)
    action = args.expose_action or "ls"
    if action == "add":
        result = backend.exposure_add(
            getattr(args, "name", None) or f"{args.instance}-{args.guest_port}",
            args.instance, args.guest_port,
            listen_port=getattr(args, "as_port", None),
        )
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"published {result['name']}: {result['url']} ->"
                  f" {result['instance']}:{result['guest_port']}")
            print("  reachable from other pods on the bridge (not from outside)")
        return 0
    if action in {"rm", "remove"}:
        result = backend.exposure_remove(args.name)
        print(f"unpublished {result['name']}"
              f" ({result['listen_address']}:{result['listen_port']})")
        return 0
    rows = backend.exposures()
    if args.output == "json":
        _emit_json(rows)
        return 0
    if not rows:
        print("(no published internal ports)")
        return 0
    _emit_table(
        [
            {
                "name": row["name"],
                "url": f"{row['listen_address']}:{row['listen_port']}",
                "target": f"{row['instance']}:{row['guest_port']}",
                "guest": row.get("guest_address") or row.get("error") or "-",
                "listening": "yes" if row.get("listening") else "no",
            }
            for row in rows
        ],
        [("name", "NAME"), ("url", "PUBLISHED-AT"), ("target", "ROUTES-TO"),
         ("guest", "GUEST-IP"), ("listening", "LISTENING")],
    )
    return 0


def cmd_operations(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    rows = backend.operations(args.limit)
    if args.output == "json":
        _emit_json(rows)
    else:
        _emit_table(
            rows,
            [
                ("id", "ID"),
                ("ts", "TIMESTAMP"),
                ("action", "ACTION"),
                ("target", "TARGET"),
                ("result", "RESULT"),
                ("detail", "DETAIL"),
            ],
        )
    return 0


def _probe_providers(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Probe every provider.

    The local API is preferred (it probes as root and in parallel); when it is
    unreachable or was started with a different config, probe from here.
    """
    registry = provider_registry(cfg)
    expected = [(provider.name, provider.url) for provider in registry.all()]
    if str(cfg.get("mode", "api")).lower() == "api":
        try:
            client = ApiBackend(cfg)
            if client.ping():
                statuses = client.providers()
                actual = [
                    (str(item.get("name")), str(item.get("url") or ""))
                    for item in statuses
                ]
                # Only trust the API's view when it runs the same provider set
                # (it is a long-running process; the config may have changed).
                if actual == expected:
                    return statuses
        except (CliError, ApiClientError):
            pass
    return probe_all(cfg, local_probe=lambda: local_status(cfg))


def cmd_providers(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    registry = provider_registry(cfg)
    statuses: list[dict[str, Any]] = []
    if args.probe:
        statuses = _probe_providers(cfg)
        rows = [
            {
                "name": status.get("name"),
                "kind": status.get("kind"),
                "url": status.get("url") or "-",
                "reachable": "yes" if status.get("reachable") else "no",
                "version": status.get("version") or "-",
                "guests": "-" if status.get("guests") is None else status.get("guests"),
            }
            for status in statuses
        ]
    else:
        rows = [
            {
                "name": provider.name,
                "kind": provider.kind,
                "url": provider.url or "-",
                "reachable": "-",
                "version": "-",
                "guests": "-",
            }
            for provider in registry.all()
        ]
    if args.output == "json":
        if args.probe:
            _emit_json(statuses)
        else:
            _emit_json(
                [
                    {
                        "name": provider.name,
                        "kind": provider.kind,
                        "url": provider.url or None,
                        "timeout": provider.timeout,
                    }
                    for provider in registry.all()
                ]
            )
        return 0
    _emit_table(
        rows,
        [
            ("name", "NAME"),
            ("kind", "KIND"),
            ("url", "URL"),
            ("reachable", "REACHABLE"),
            ("version", "VERSION"),
            ("guests", "GUESTS"),
        ],
    )
    if args.probe:
        for status in statuses:
            if not status.get("reachable") and status.get("error"):
                print(f"  ! {status.get('name')}: {status['error']}")
    else:
        print("\n(use --probe to check reachability, version and instance counts)")
    return 0


def cmd_api_serve(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    from .api import serve

    require_root("the API daemon")
    serve(cfg, host=args.host, port=args.port)
    return 0


def cmd_panel(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """Serve the web panel (thin wrapper over mvm.panel's own argument parser)."""
    from .panel import main as panel_main

    argv: list[str] = []
    if args.host:
        argv += ["--host", args.host]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.prefix:
        argv += ["--prefix", args.prefix]
    if getattr(args, "api_url", None):
        argv += ["--upstream", args.api_url]
    return panel_main(argv)


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# cua spaces
# ---------------------------------------------------------------------------

def _space_rows(spaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for item in spaces:
        endpoints = item.get("endpoints") or {}
        rows.append(
            {
                "name": item.get("name", ""),
                "vmid": item.get("vmid", ""),
                "node": item.get("node", ""),
                "status": item.get("status", ""),
                "cpus": item.get("cpus", ""),
                "memory_mb": item.get("memory_mb", ""),
                "endpoint": endpoints.get("host", "-"),
                "relay": ((item.get("relay") or {}).get("url") or "-"),
                "image": (item.get("image") or {}).get("reference", ""),
                "created_at": item.get("created_at", ""),
            }
        )
    return rows


def _parse_env(values: Sequence[str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for item in values or []:
        if "=" not in item:
            raise CliError(f"--env {item!r} must be KEY=VALUE")
        key, value = item.split("=", 1)
        if not key:
            raise CliError(f"--env {item!r} has an empty key")
        env[key] = value
    return env


def cmd_space(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    backend = get_backend(cfg)
    action = args.space_action

    if action in {"list", "ls"}:
        spaces = backend.spaces_list()
        if args.output == "json":
            _emit_json(spaces)
        else:
            _emit_table(
                _space_rows(spaces),
                [
                    ("name", "NAME"),
                    ("vmid", "VMID"),
                    ("node", "NODE"),
                    ("status", "STATUS"),
                    ("cpus", "CPUS"),
                    ("memory_mb", "MEM-MB"),
                    ("endpoint", "ENDPOINT"),
                    ("relay", "RELAY URL"),
                    ("image", "IMAGE"),
                ],
            )
        return 0

    if action == "create":
        result = backend.space_create(
            args.name,
            image=args.image,
            cpus=args.cpus,
            memory_mb=args.memory,
            disk_gb=args.disk,
            env=_parse_env(args.env),
            volumes=list(args.volume or []),
            ready_timeout_secs=args.ready_timeout,
            dry_run=args.dry_run,
        )
        if args.output == "json":
            _emit_json(result)
        elif args.dry_run:
            print(
                f"DRY-RUN  space={result['name']} image={result['image']}"
                f" digest={result['image_digest']}"
                f" template={result['template_vmid']} node={result['node']}"
            )
            print("  commands (nothing was executed):")
            for command in result.get("commands") or []:
                print(f"    {command}")
        else:
            endpoints = result.get("endpoints") or {}
            print(
                f"created space {result['name']} vmid={result['vmid']}"
                f" node={result['node']} status={result['status']}"
                f" endpoint={endpoints.get('host', '-')}"
            )
        return 0

    if action in {"inspect", "show"}:
        result = backend.space_get(args.name)
        if args.output == "json":
            _emit_json(result)
        else:
            endpoints = result.get("endpoints") or {}
            _emit_kv(
                [
                    ("name", result["name"]),
                    ("vmid", result["vmid"]),
                    ("node", result["node"]),
                    ("status", result["status"]),
                    ("hostname", result.get("hostname") or "-"),
                    ("image", (result.get("image") or {}).get("reference", "-")),
                    ("digest", (result.get("image") or {}).get("digest", "-")),
                    ("cpus", result.get("cpus")),
                    ("memory_mb", result.get("memory_mb")),
                    ("endpoint", endpoints.get("host", "-")),
                    ("volumes", ", ".join(
                        f"{item['volume']}->{item['mount_path']}"
                        for item in result.get("volumes") or []) or "-"),
                    ("published", "yes" if result.get("published") else "no"),
                    ("relay", ((result.get("relay") or {}).get("url") or "-")),
                    ("created_at", result.get("created_at")),
                    ("error", result.get("error") or "-"),
                ]
            )
        return 0

    if action in {"start", "stop"}:
        result = backend.space_power(args.name, action)
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"{action}ed space {result['name']} (status {result['status']})")
        return 0

    if action in {"rm", "remove", "delete", "destroy"}:
        result = backend.space_delete(args.name)
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"deleted space {result['name']} (vmid {result['vmid']})")
        return 0

    if action == "exec":
        command = list(args.command or [])
        if command and command[0] == "--":
            command = command[1:]
        if not command:
            raise CliError("space exec needs a command: mvm space exec NAME -- CMD ...")
        result = backend.space_exec(
            args.name, command, env=_parse_env(args.env), timeout=args.timeout
        )
        sys.stdout.write(result.get("stdout") or "")
        if result.get("stderr"):
            sys.stderr.write(result["stderr"])
        return int(result.get("returncode") or 0)

    if action in {"volume-attach", "volume-detach"}:
        result = backend.space_volume(
            args.name,
            "attach" if action == "volume-attach" else "detach",
            args.volume,
            mount_path=getattr(args, "path", None),
            read_only=getattr(args, "read_only", False),
            no_restart=getattr(args, "no_restart", False),
        )
        if args.output == "json":
            _emit_json(result)
        elif action == "volume-attach":
            attached = result.get("attached") or {}
            print(f"attached volume {args.volume} to {result['name']} at"
                  f" {attached.get('mount_path')} ({attached.get('mp')})")
        else:
            print(f"detached volume {args.volume} from {result['name']}")
        return 0

    if action == "resize":
        result = backend.space_resize(
            args.name, disk_gb=args.disk, grow_gb=args.grow, dry_run=args.dry_run
        )
        if args.output == "json":
            _emit_json(result)
        elif result.get("dry_run"):
            print(f"DRY-RUN  space={result['name']} vmid={result['vmid']}"
                  f" {result['from_gb']}G -> {result['to_gb']}G"
                  f" (status {result['status']})")
        else:
            print(f"resized space {result['name']} to {result['disk_gb']}G"
                  f" (online, status {result['status']})")
        return 0

    if action == "autogrow":
        result = backend.spaces_autogrow(dry_run=args.dry_run)
        actions = result.get("actions") or []
        if args.output == "json":
            _emit_json(result)
        else:
            print(f"autogrow: threshold=free<{result.get('min_free_percent')}%"
                  f" step={result.get('step_gb')}G"
                  f" dry_run={result.get('dry_run')}")
            if not actions:
                print("  (no Space needed more disk)")
            for row in actions:
                print(f"  - {row['name']}: {row['from_gb']}G -> {row['to_gb']}G"
                      f" (used {row['used_percent']}%)")
        return 0

    if action in {"publish", "unpublish"}:
        result = backend.space_publish(args.name, action)
        if args.output == "json":
            _emit_json(result)
        elif action == "publish":
            print(f"published space {result['name']} -> {result.get('relay_space')}")
            print(f"  URL: {result.get('url')}   (open it from another device signed"
                  " in to the same Cua account)")
            print(f"  direct address: {result.get('address')}")
        else:
            print(f"unpublished space {result['name']} (it keeps running locally)")
        return 0

    if action == "images":
        payload = backend.spaces_images()
        if args.output == "json":
            _emit_json(payload)
        else:
            rows = [
                {
                    "digest": (image.get("digest") or "")[:19],
                    "reference": image.get("reference", ""),
                    "template": image.get("template_vmid", ""),
                    "present": "yes" if image.get("template_present") else "no",
                    "created_at": image.get("created_at", ""),
                }
                for image in payload.get("images") or []
            ]
            _emit_table(
                rows,
                [
                    ("digest", "DIGEST"),
                    ("reference", "REFERENCE"),
                    ("template", "TPL-VMID"),
                    ("present", "PRESENT"),
                    ("created_at", "CREATED"),
                ],
            )
            print(f"default image: {payload.get('default')}")
            for offered in payload.get("offered") or []:
                default = " (default)" if offered.get("default") else ""
                print(f"  offered: {offered.get('reference')}{default}")
        return 0

    if action == "image-build":
        result = backend.space_image_build(args.reference)
        if args.output == "json":
            _emit_json(result)
        else:
            print(
                f"built image {result['reference']} digest={result['digest']}"
                f" template_vmid={result['template_vmid']}"
            )
        return 0

    raise CliError(f"unknown space action {action!r}")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS so a subcommand does not clobber a global "-o json" given before
    # the subcommand.  Both "mvm -o json list" and "mvm list -o json" work.
    common.add_argument(
        "-o",
        "--output",
        choices=["table", "json"],
        default=argparse.SUPPRESS,
        dest="output",
        help="output format (default: table)",
    )

    parser = argparse.ArgumentParser(
        prog="mvm",
        description="mvm - managed virtual environment control plane for Proxmox VE",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  mvm nodes\n"
            "  mvm profile list && mvm gpu list\n"
            "  mvm create dev1 --profile standard --volume data:/workspace\n"
            "  mvm create dev1 --profile gpu --gpu nvidia-gpu0 --dry-run\n"
            "  mvm create gpu2 --profile gpu --gpu amd-igpu0 --gpu-mode shared\n"
            "  mvm list\n"
            "  mvm enter 301            # any container: mvm instance, PVE name or VMID\n"
            "  mvm exec my-container -- hostname\n"
            "  mvm volume create data && mvm volume attach data dev1\n"
            "  mvm dns sync             # name -> address in every pod's /etc/hosts\n"
            "  mvm expose add dev1 8080 # publish a pod port on the bridge (internal)\n"
            "  mvm operator add alice   # let a local user run mvm without sudo\n"
            "  mvm reconcile --fix\n"
            "  mvm prune                # mvm-named guests missing from the database\n"
            "  mvm providers --probe\n"
            "  mvm list --all                  # every configured provider\n"
            "  mvm create dev2 --profile lightweight --provider vps1\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"mvm {__version__}")
    parser.add_argument("--config", default=None, help="config file path")
    parser.add_argument(
        "-o",
        "--output",
        choices=["table", "json"],
        default="table",
        help="output format (default: table)",
    )
    parser.add_argument(
        "--mode",
        choices=["api", "direct"],
        default=None,
        help="override config mode for this invocation",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    create = sub.add_parser("create", parents=[common], help="create an instance")
    create.add_argument("name")
    create.add_argument("--profile", required=True, help="resource profile name")
    create.add_argument("--template", default=None, help="template volume ID or filename")
    create.add_argument(
        "--volume", action="append", metavar="NAME:PATH",
        help="attach a persistent volume (repeatable)",
    )
    create.add_argument(
        "--gpu", nargs="?", const="auto", default=None, metavar="ID",
        help="attach a GPU (optional id/lease id, default: any available)",
    )
    create.add_argument(
        "--gpu-mode", default=None, choices=["exclusive", "shared"],
        help="lease mode for --gpu (default: gpu.mode in the config)",
    )
    create.add_argument("--cores", type=int, default=None)
    create.add_argument("--memory", type=int, default=None, metavar="MB")
    create.add_argument("--ip", default=None, help="\'dhcp\', \'manual\', \'pool\' or CIDR (default from config)")
    create.add_argument("--onboot", action="store_true", default=None)
    create.add_argument("--no-start", action="store_true", help="create but do not start")
    create.add_argument("--tags", default=None)
    create.add_argument("--dry-run", action="store_true", help="print the argv, do nothing")
    create.add_argument("--provider", default=None, metavar="NAME",
                        help="create on a configured remote provider (default: local)")
    create.set_defaults(func=cmd_create)

    for name in ("list", "ls", "pods"):
        listing = sub.add_parser(name, parents=[common], help="list mvm instances")
        listing.add_argument("--all", action="store_true",
                             help="list instances on every configured provider")
        listing.add_argument("--provider", default=None, metavar="NAME",
                             help="list instances of one provider (default: local)")
        listing.set_defaults(func=cmd_list)

    nodes = sub.add_parser("nodes", parents=[common], help="cluster nodes and capacity")
    nodes.set_defaults(func=cmd_nodes)

    guests = sub.add_parser("guests", parents=[common],
                            help="all cluster guests (mvm-owned and infra)")
    guests.set_defaults(func=cmd_guests)

    providers = sub.add_parser("providers", parents=[common],
                               help="configured mvm providers (local + remotes)")
    providers.add_argument("--probe", action="store_true",
                           help="check reachability now (bounded per-provider timeout)")
    providers.set_defaults(func=cmd_providers)

    inspect = sub.add_parser("inspect", parents=[common], aliases=["show"],
                             help="show one instance")
    inspect.add_argument("name")
    inspect.add_argument("--provider", default=None, metavar="NAME",
                         help="inspect on a configured provider (default: local)")
    inspect.set_defaults(func=cmd_inspect)

    for action in ("start", "stop", "restart"):
        power = sub.add_parser(action, parents=[common], help=f"{action} an instance")
        power.add_argument("name")
        power.add_argument("--provider", default=None, metavar="NAME",
                           help="act on a configured provider (default: local)")
        power.set_defaults(func=cmd_power(action))

    destroy = sub.add_parser("destroy", parents=[common], aliases=["rm"],
                             help="destroy an mvm-owned instance")
    destroy.add_argument("name")
    destroy.add_argument("--force", action="store_true", help="purge backup/replication jobs")
    destroy.add_argument("--dry-run", action="store_true", help="print the argv, do nothing")
    destroy.add_argument("--provider", default=None, metavar="NAME",
                         help="destroy on a configured provider (default: local)")
    destroy.set_defaults(func=cmd_destroy)

    enter = sub.add_parser("enter", parents=[common],
                           help="interactive console for any guest (pct enter)")
    enter.add_argument("guest", help="mvm instance name, PVE hostname, or VMID")
    enter.add_argument("--dry-run", action="store_true",
                       help="only resolve the guest and print the pct argv")
    enter.add_argument("--provider", default=None, metavar="NAME",
                       help="only 'local' is supported (see docs/providers.md)")
    enter.set_defaults(func=cmd_enter)

    shell = sub.add_parser("shell", parents=[common],
                           help="alias of enter (managed instances)")
    shell.add_argument("guest", help="mvm instance name, PVE hostname, or VMID")
    shell.add_argument("--dry-run", action="store_true")
    shell.add_argument("--provider", default=None, metavar="NAME",
                       help="only 'local' is supported (see docs/providers.md)")
    shell.set_defaults(func=cmd_enter)

    execute = sub.add_parser("exec", parents=[common],
                             help="run a command in any guest (mvm instance or infra)")
    execute.add_argument("guest", help="mvm instance name, PVE hostname, or VMID")
    execute.add_argument("--timeout", type=int, default=120)
    execute.add_argument(
        "--stdin", action="store_true",
        help="pipe this process's stdin bytes into the guest command"
    )
    execute.add_argument(
        "-t", "--tty", action="store_true",
        help="allocate a terminal (runs as a session; Ctrl-P Ctrl-Q detaches)")
    execute.add_argument("--provider", default=None, metavar="NAME",
                         help="run the command on a configured provider (default: local)")
    execute.add_argument("command", nargs=argparse.REMAINDER)
    execute.set_defaults(func=cmd_exec)

    logs = sub.add_parser("logs", parents=[common], help="container journal logs")
    logs.add_argument("guest")
    logs.add_argument("--lines", type=int, default=100)
    logs.set_defaults(func=cmd_logs)

    gpu = sub.add_parser("gpu", help="GPU inventory")
    gpu_sub = gpu.add_subparsers(dest="gpu_command", metavar="ACTION")
    gpu_list = gpu_sub.add_parser("list", parents=[common], help="list GPUs and leases")
    gpu_list.set_defaults(func=cmd_gpu_list)
    gpu_mode = gpu_sub.add_parser(
        "mode", parents=[common],
        help="switch an instance's GPU lease between shared and exclusive")
    gpu_mode.add_argument("instance")
    # `dest` must not be "mode": that is the global --mode option.
    gpu_mode.add_argument("lease_mode", metavar="MODE",
                          choices=["shared", "exclusive"])
    gpu_mode.set_defaults(func=cmd_gpu_mode)

    volume = sub.add_parser("volume", help="persistent volume management")
    volume_sub = volume.add_subparsers(dest="volume_action", metavar="ACTION")
    volume_create = volume_sub.add_parser("create", parents=[common], help="create a volume")
    volume_create.add_argument("name")
    volume_create.set_defaults(func=cmd_volume)
    volume_adopt = volume_sub.add_parser(
        "adopt", parents=[common],
        help="register an existing directory as a volume (no copy)",
    )
    volume_adopt.add_argument("source", help="name under volumes_root, or an absolute path")
    volume_adopt.add_argument("--name", default="", help="volume name (default: basename)")
    volume_adopt.set_defaults(func=cmd_volume)
    volume_list = volume_sub.add_parser("ls", parents=[common], aliases=["list"],
                                        help="list volumes")
    volume_list.set_defaults(func=cmd_volume)
    volume_inspect = volume_sub.add_parser("inspect", parents=[common], aliases=["show"],
                                           help="show a volume")
    volume_inspect.add_argument("name")
    volume_inspect.set_defaults(func=cmd_volume)
    volume_attach = volume_sub.add_parser("attach", parents=[common],
                                          help="attach a volume (defaults to /workspace)")
    volume_attach.add_argument("name")
    volume_attach.add_argument("instance", nargs="?", default=None,
                               help="instance to attach to (positional)")
    volume_attach.add_argument("--instance", dest="instance_opt", default=None,
                               help=argparse.SUPPRESS)
    volume_attach.add_argument("--path", default=None,
                               help="mount path (default: /workspace, configurable)")
    volume_attach.add_argument("--no-restart", action="store_true",
                               help="refuse instead of restarting a running container")
    volume_attach.add_argument("--shared", action="store_true",
                               help="keep other attachments in place (mount the same"
                                    " volume into several containers)")
    volume_attach.set_defaults(func=cmd_volume)
    volume_detach = volume_sub.add_parser("detach", parents=[common],
                                          help="detach a volume (instance inferred)")
    volume_detach.add_argument("name")
    volume_detach.add_argument("instance", nargs="?", default=None)
    volume_detach.add_argument("--instance", dest="instance_opt", default=None,
                               help=argparse.SUPPRESS)
    volume_detach.add_argument("--no-restart", action="store_true")
    volume_detach.set_defaults(func=cmd_volume)
    volume_rm = volume_sub.add_parser("rm", parents=[common], aliases=["remove"],
                                      help="remove a volume")
    volume_rm.add_argument("name")
    volume_rm.add_argument("--force", action="store_true", help="delete non-empty directory")
    volume_rm.add_argument("--keep-directory", action="store_true")
    volume_rm.set_defaults(func=cmd_volume)

    ipcmd = sub.add_parser("ip", help="static IP pool usage (network.ip_pool)")
    ip_sub = ipcmd.add_subparsers(dest="ip_action", metavar="ACTION")
    ip_pool = ip_sub.add_parser("pool", parents=[common],
                                help="show pool usage and allocations")
    ip_pool.set_defaults(func=cmd_ip)

    profile = sub.add_parser("profile", help="resource profiles")
    profile_sub = profile.add_subparsers(dest="profile_action", metavar="ACTION")
    profile_list = profile_sub.add_parser("list", parents=[common], help="list profiles")
    profile_list.set_defaults(func=cmd_profile_list)

    reconcile = sub.add_parser("reconcile", parents=[common],
                               help="compare database with live Proxmox state")
    reconcile.add_argument("--fix", action="store_true",
                           help="release stale leases and mark missing instances LOST")
    reconcile.add_argument("--include-remote", action="store_true",
                           help="also collect reconcile reports from remote providers"
                                " (never fan out by default)")
    reconcile.set_defaults(func=cmd_reconcile)

    token = sub.add_parser("token", help="scoped agent tokens for containers")
    token_sub = token.add_subparsers(dest="token_action", metavar="ACTION")
    token_whoami = token_sub.add_parser("whoami", parents=[common],
                                        help="what this token may do")
    token_whoami.set_defaults(func=cmd_token)
    token_issue = token_sub.add_parser("issue", parents=[common],
                                       help="issue a token for one instance")
    token_issue.add_argument("instance")
    token_issue.add_argument("--actions", default=None,
                             help="comma list (default: inspect,exec,start,stop,"
                                  "restart,logs). '*' means every action, including"
                                  " ones added later")
    token_issue.add_argument("--all", dest="all_actions", action="store_true",
                             help="shortcut for --actions '*' (operator-grade sandbox)")
    token_issue.add_argument("--target", action="append", default=[],
                             help="another existing instance this token may also"
                                  " operate (repeatable). '*' means every instance,"
                                  " present and future")
    token_issue.add_argument("--ttl", default=None, help="30d / 12h / 3600")
    token_issue.add_argument("--spawn-profile", action="append", default=[],
                             help="profile this token may create (repeatable;"
                                  " implies create)")
    token_issue.add_argument("--spawn-gpu", action="store_true",
                             help="the token may request a GPU for children"
                                  " (needs api.spawn.allow_gpu on the host)")
    token_issue.add_argument("--spawn-volume", action="append", default=[],
                             help="volume name the token may attach to children"
                                  " (repeatable; needs api.spawn.allowed_volumes)")
    token_issue.add_argument("--max-children", type=int, default=0,
                             help="how many child instances the token may own"
                                  " (-1 = unlimited)")
    token_issue.add_argument("--note", default="")
    token_issue.add_argument("--install", action="store_true",
                             help="write the token into the running instance")
    token_issue.set_defaults(func=cmd_token)
    token_install_cli = token_sub.add_parser(
        "install-cli", parents=[common],
        help="copy the mvm CLI into a running instance")
    token_install_cli.add_argument("instance")
    token_install_cli.set_defaults(func=cmd_token)
    token_list = token_sub.add_parser("ls", parents=[common], aliases=["list"],
                                      help="list tokens")
    token_list.set_defaults(func=cmd_token)
    token_revoke = token_sub.add_parser("revoke", parents=[common],
                                        aliases=["rm"], help="revoke a token")
    token_revoke.add_argument("id", type=int)
    token_revoke.set_defaults(func=cmd_token)

    operator = sub.add_parser(
        "operator", help="who may use the operator socket (no sudo needed)")
    operator_sub = operator.add_subparsers(dest="operator_action", metavar="ACTION")
    operator_ls = operator_sub.add_parser("ls", parents=[common],
                                          aliases=["list"],
                                          help="list operators")
    operator_ls.set_defaults(func=cmd_operator)
    operator_add = operator_sub.add_parser("add", parents=[common],
                                           help="let a local user run mvm without sudo")
    operator_add.add_argument("user")
    operator_add.set_defaults(func=cmd_operator)
    operator_rm = operator_sub.add_parser("rm", parents=[common],
                                          aliases=["remove"],
                                          help="take the permission away again")
    operator_rm.add_argument("user")
    operator_rm.set_defaults(func=cmd_operator)

    update = sub.add_parser(
        "update", parents=[common],
        help="install the latest release from the repository")
    update.add_argument("--check", action="store_true",
                        help="only report what is available")
    update.add_argument("--dry-run", action="store_true",
                        help="alias of --check (nothing is installed)")
    update.add_argument("--version", default=None, metavar="X.Y.Z",
                        help="install a specific release instead of the latest")
    update.add_argument("--rollback", action="store_true",
                        help="put the previous package back")
    update.add_argument("--no-restart", action="store_true",
                        help="install but leave mvm-api running the old code")
    update.set_defaults(func=cmd_update)

    session = sub.add_parser(
        "session", help="persistent pod shells (detach, re-attach, survive a restart)")
    session_sub = session.add_subparsers(dest="session_action", metavar="ACTION")
    session_new = session_sub.add_parser(
        "new", parents=[common],
        help="start a shell or command that outlives the client")
    session_new.add_argument("instance")
    session_new.add_argument("--attach", action="store_true",
                             help="attach right away")
    session_new.add_argument("command", nargs=argparse.REMAINDER,
                             help="command to run (default: a login shell)")
    session_new.set_defaults(func=cmd_session)
    session_ls = session_sub.add_parser("ls", parents=[common], aliases=["list"],
                                        help="live sessions")
    session_ls.set_defaults(func=cmd_session)
    session_attach = session_sub.add_parser(
        "attach", parents=[common], aliases=["a"],
        help="join a session (Ctrl-P Ctrl-Q detaches)")
    session_attach.add_argument("session")
    session_attach.add_argument("--dry-run", action="store_true")
    session_attach.set_defaults(func=cmd_session)
    session_kill = session_sub.add_parser("kill", parents=[common],
                                          aliases=["rm"], help="end a session")
    session_kill.add_argument("session")
    session_kill.set_defaults(func=cmd_session)

    dns = sub.add_parser("dns", help="pod-to-pod names (/etc/hosts block)")
    dns_sub = dns.add_subparsers(dest="dns_action", metavar="ACTION")
    dns_ls = dns_sub.add_parser("ls", parents=[common], aliases=["list"],
                                help="name -> address for every running pod")
    dns_ls.set_defaults(func=cmd_dns)
    dns_sync = dns_sub.add_parser(
        "sync", parents=[common],
        help="rewrite the managed /etc/hosts block in every running pod")
    dns_sync.add_argument("instance", nargs="?", default=None)
    dns_sync.set_defaults(func=cmd_dns)

    expose = sub.add_parser(
        "expose", help="publish a pod port on the bridge (pod-to-pod only)")
    expose_sub = expose.add_subparsers(dest="expose_action", metavar="ACTION")
    expose_ls = expose_sub.add_parser("ls", parents=[common], aliases=["list"],
                                      help="published internal ports")
    expose_ls.set_defaults(func=cmd_expose)
    expose_add = expose_sub.add_parser("add", parents=[common],
                                       help="publish INSTANCE:PORT on the bridge")
    expose_add.add_argument("instance")
    expose_add.add_argument("guest_port", type=int)
    expose_add.add_argument("--as", dest="as_port", type=int, default=None,
                            metavar="PORT", help="port to listen on (default: auto)")
    expose_add.add_argument("--name", default=None,
                            help="label (default: INSTANCE-PORT)")
    expose_add.set_defaults(func=cmd_expose)
    expose_rm = expose_sub.add_parser("rm", parents=[common], aliases=["remove"],
                                      help="stop publishing")
    expose_rm.add_argument("name")
    expose_rm.set_defaults(func=cmd_expose)

    prune = sub.add_parser(
        "prune", parents=[common],
        help="destroy mvm-named guests that are missing from the database")
    prune.add_argument("--force", action="store_true",
                       help="actually destroy them (default: dry-run)")
    prune.add_argument("--purge", action="store_true",
                       help="also purge the container's disks and options")
    prune.add_argument("--include-running", action="store_true",
                       help="also stop and destroy orphans that are running")
    prune.set_defaults(func=cmd_prune)

    operations = sub.add_parser("operations", parents=[common],
                                help="show the operations log")
    operations.add_argument("-n", "--limit", type=int, default=50)
    operations.set_defaults(func=cmd_operations)

    space = sub.add_parser("space", help="Cua Spaces (one Space = one LXC)")
    space_sub = space.add_subparsers(dest="space_action", metavar="ACTION")
    space_list = space_sub.add_parser("ls", parents=[common], aliases=["list"],
                                      help="list spaces")
    space_list.set_defaults(func=cmd_space)
    space_create = space_sub.add_parser("create", parents=[common],
                                        help="create a space (clone + boot)")
    space_create.add_argument("name")
    space_create.add_argument("--image", default=None,
                              help="OCI image reference (default: spaces.default_image)")
    space_create.add_argument("--cpus", type=int, default=None)
    space_create.add_argument("--memory", type=int, default=None, help="MiB")
    space_create.add_argument("--disk", type=int, default=None, help="GiB")
    space_create.add_argument("--env", action="append", default=[],
                              metavar="KEY=VALUE")
    space_create.add_argument("--volume", action="append", default=[],
                              metavar="NAME[:/mount]",
                              help="host directory under volumes_root (default:"
                                   " one per Space at /workspace)")
    space_create.add_argument("--ready-timeout", type=int, default=None)
    space_create.add_argument("--dry-run", action="store_true")
    space_create.set_defaults(func=cmd_space)
    space_inspect = space_sub.add_parser("inspect", parents=[common],
                                         aliases=["show"], help="inspect a space")
    space_inspect.add_argument("name")
    space_inspect.set_defaults(func=cmd_space)
    for action, help_text in (("start", "start a space"), ("stop", "stop a space")):
        power = space_sub.add_parser(action, parents=[common], help=help_text)
        power.add_argument("name")
        power.set_defaults(func=cmd_space)
    space_rm = space_sub.add_parser("rm", parents=[common],
                                    aliases=["remove", "delete", "destroy"],
                                    help="delete a space")
    space_rm.add_argument("name")
    space_rm.set_defaults(func=cmd_space)
    space_exec = space_sub.add_parser("exec", parents=[common],
                                      help="run a command in a space")
    space_exec.add_argument("name")
    space_exec.add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
    space_exec.add_argument("--timeout", type=int, default=120)
    space_exec.add_argument("command", nargs=argparse.REMAINDER)
    space_exec.set_defaults(func=cmd_space)
    volume_attach = space_sub.add_parser("volume-attach", parents=[common],
                                        help="mount a host volume into a space")
    volume_attach.add_argument("name")
    volume_attach.add_argument("volume")
    volume_attach.add_argument("--path", default=None, help="mount path in the guest")
    volume_attach.add_argument("--read-only", action="store_true")
    volume_attach.add_argument("--no-restart", action="store_true")
    volume_attach.set_defaults(func=cmd_space)
    volume_detach = space_sub.add_parser("volume-detach", parents=[common],
                                        help="unmount a host volume from a space")
    volume_detach.add_argument("name")
    volume_detach.add_argument("volume")
    volume_detach.add_argument("--no-restart", action="store_true")
    volume_detach.set_defaults(func=cmd_space)
    space_resize = space_sub.add_parser("resize", parents=[common],
                                        help="grow a space's disk (online)")
    space_resize.add_argument("name")
    space_resize.add_argument("--disk", type=int, default=None,
                              help="target size in GiB (grow only)")
    space_resize.add_argument("--grow", type=int, default=None,
                              help="add this many GiB")
    space_resize.add_argument("--dry-run", action="store_true")
    space_resize.set_defaults(func=cmd_space)
    space_autogrow = space_sub.add_parser("autogrow", parents=[common],
                                          help="grow spaces that are low on free disk")
    space_autogrow.add_argument("--dry-run", action="store_true")
    space_autogrow.set_defaults(func=cmd_space)
    for action, help_text in (
        ("publish", "publish a space to the Cua relay (open it from other devices)"),
        ("unpublish", "take a space off the Cua relay (it keeps running)"),
    ):
        node = space_sub.add_parser(action, parents=[common], help=help_text)
        node.add_argument("name")
        node.set_defaults(func=cmd_space)
    space_images = space_sub.add_parser("images", parents=[common],
                                        help="image cache (template containers)")
    space_images.set_defaults(func=cmd_space)
    space_image_build = space_sub.add_parser("image-build", parents=[common],
                                             help="convert an OCI image to a template")
    space_image_build.add_argument("reference")
    space_image_build.set_defaults(func=cmd_space)

    api = sub.add_parser("api", help="REST API")
    api_sub = api.add_subparsers(dest="api_action", metavar="ACTION")
    api_serve = api_sub.add_parser("serve", help="run the REST API")
    api_serve.add_argument("--host", default=None)
    api_serve.add_argument("--port", type=int, default=None)
    api_serve.set_defaults(func=cmd_api_serve)

    panel = sub.add_parser("panel", help="web management panel (boat.dev-style UI)")
    panel.add_argument("--host", default=None, help="bind host (default 127.0.0.1)")
    panel.add_argument("--port", type=int, default=None, help="bind port (default 8790)")
    panel.add_argument("--prefix", default=None,
                       help="mount the UI under a URL prefix, e.g. /mvm")
    panel.add_argument("--api-url", default=None,
                       help="upstream mvm API base (default http://127.0.0.1:8787/v1)")
    panel.set_defaults(func=cmd_panel)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2

    try:
        cfg = load_config(args.config or default_config_path())
        if getattr(args, "mode", None):
            cfg["mode"] = args.mode
    except ConfigError as exc:
        print(f"mvm: error: {exc}", file=sys.stderr)
        return 1

    try:
        return int(args.func(cfg, args) or 0)
    except ApiClientError as exc:
        print(f"mvm: API error {exc.status}: {exc}", file=sys.stderr)
        return 1
    except (
        CliError,
        ProviderError,
        ProvisionError,
        VolumeError,
        SpaceError,
        ImageError,
        DbError,
        PveError,
        ConfigError,
        gpu_mod.GpuError,
        tokens_mod.TokenError,
        ValueError,
        TypeError,
    ) as exc:
        print(f"mvm: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("mvm: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

"""Port exposure: a listener on a chosen host address, forwarded into an instance.

An instance that serves something (an inference API, a UI, a database) can be
given a stable host-side address:

    mvm expose add dsh-cast 7861 --bind 127.0.0.1        # host only
    mvm expose add dsh-llm  8080 --bind 10.0.0.9 --as 18080

The listener lives on the host and re-resolves the guest address for every
connection, so a recreated instance keeps its published port.  ``--bind`` is
mandatory and names exactly who may reach it: ``127.0.0.1`` for a proxy running
on the host, or a host address on an outside network to publish it there.  There
is no default and nothing binds ``0.0.0.0``.

Instances reach each other by name (``dsh-cast:7861`` through the managed
/etc/hosts block) and do not need an exposure for that.  Whether the listener is
reachable from outside the host is decided by the host's own network and
firewall, not by mvm: mvm never edits firewall or NAT rules.  For traffic leaving
the host, put a gateway instance in front.
"""
from __future__ import annotations

import ipaddress
import socket
import threading
from typing import Any

from .db import Database
from .pve import Pve, PveError

DEFAULT_RANGE = (17000, 17999)


class ExposeError(RuntimeError):
    """Publishing or starting a listener failed."""


def validate_bind_address(bind: Any) -> str:
    """The host address a listener may accept on.

    Mandatory on purpose: an exposure that defaults to a public address is a
    port opened by accident.  ``0.0.0.0`` is refused for the same reason - the
    caller names who may reach it.  IPv6 is refused because the listener is an
    IPv4 socket (``Exposure.start``); saying so here beats a bind error later.
    """
    address = str(bind or "").strip()
    if not address:
        raise ExposeError(
            "an exposure needs a bind address: pass --bind 127.0.0.1 for the"
            " host only, or --bind <host address> to publish it there"
        )
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise ExposeError(f"invalid bind address {address!r}: {exc}") from exc
    if parsed.version != 4:
        raise ExposeError(
            f"bind address {address!r} is not IPv4; the listener is an IPv4"
            " socket"
        )
    if parsed.is_unspecified or parsed.is_multicast:
        raise ExposeError(
            f"bind address {address!r} would accept from everywhere;"
            " name the address to listen on (127.0.0.1 or a host address)"
        )
    return str(parsed)


def _port_range(cfg: dict[str, Any]) -> tuple[int, int]:
    raw = ((cfg.get("api") or {}).get("expose") or {}).get("range")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return int(raw[0]), int(raw[1])
    return DEFAULT_RANGE


def free_port(cfg: dict[str, Any], bind: str, used: set[int]) -> int:
    """First port in the configured range that nothing else holds on ``bind``."""
    host = validate_bind_address(bind)
    start, end = _port_range(cfg)
    for port in range(start, end + 1):
        if port in used:
            continue
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((host, port))
        except OSError:
            continue
        finally:
            probe.close()
        return port
    raise ExposeError(f"no free port in {start}-{end}")


class Exposure:
    """One listener: accept, resolve the guest, splice bytes both ways."""

    def __init__(self, cfg: dict[str, Any], db_path: str, row: dict[str, Any],
                 pve: Pve | None = None):
        self.cfg = cfg
        # A listener accepts on its own thread, and a sqlite3 connection may only
        # be used from the thread that made it: keep the path, not a handle.
        self.db_path = str(db_path)
        self.pve = pve or Pve()
        self.row = row
        self.address = str(row["listen_address"])
        self.port = int(row["listen_port"])
        self.instance = str(row["instance"])
        self.guest_port = int(row["guest_port"])
        self.server: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self.server is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self.address, self.port))
            sock.listen(64)
        except OSError as exc:
            sock.close()
            raise ExposeError(
                f"cannot listen on {self.address}:{self.port}: {exc}"
            ) from exc
        sock.settimeout(0.2)
        self.server = sock
        self.thread = threading.Thread(target=self._serve, daemon=True,
                                       name=f"expose-{self.instance}-{self.port}")
        self.thread.start()

    def stop(self) -> None:
        """Close the listener now.

        Closing the fd alone does not interrupt a thread that is already inside
        ``accept()`` - the syscall keeps the socket alive until it returns - so
        the listener is shut down first, which makes ``accept()`` fail at once
        and releases the port without waiting for the poll interval.
        """
        self._stop.set()
        server = self.server
        self.server = None
        if server is None:
            return
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            server.close()
        except OSError:
            pass

    # -- guest address -------------------------------------------------
    def guest_address(self) -> str:
        """Fresh address for the guest (a recreated instance keeps working)."""
        with Database.open(self.db_path) as db:
            inst = db.get_instance(self.instance)
        if not inst:
            raise ExposeError(f"no such instance: {self.instance}")
        static = str(inst.get("ip") or "").strip()
        if static:
            return static.split("/")[0]
        node = str(inst.get("node") or self.pve.local_node)
        vmid = int(inst["vmid"])
        if self.pve.status(node, vmid) != "running":
            raise ExposeError(f"{self.instance} is not running")
        try:
            result = self.pve.exec(
                node, vmid,
                ["sh", "-c", "hostname -I 2>/dev/null || ip -4 -o addr show scope global"],
                timeout=20,
            )
        except PveError as exc:
            raise ExposeError(f"cannot resolve {self.instance}: {exc}") from exc
        for token in str(result.get("stdout") or "").split():
            candidate = token.split("/")[0]
            if candidate.count(".") == 3 and not candidate.startswith("127."):
                return candidate
        raise ExposeError(f"cannot determine the address of {self.instance}")

    # -- relaying ------------------------------------------------------
    def _serve(self) -> None:
        while not self._stop.is_set():
            server = self.server
            if server is None:
                return
            try:
                client, _peer = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,),
                             daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            address = self.guest_address()
            upstream = socket.create_connection((address, self.guest_port), timeout=10)
            client.settimeout(None)
            upstream.settimeout(None)
            threading.Thread(target=_pump, args=(client, upstream),
                             daemon=True).start()
            _pump(upstream, client)
        except ExposeError as exc:
            self._record("failed", str(exc))
            _close(client)
        except OSError as exc:
            self._record("failed",
                         f"{self.address}:{self.port} -> {self.guest_port}: {exc}")
            _close(client)
        finally:
            if upstream is None:
                _close(client)


    def _record(self, result: str, detail: str) -> None:
        try:
            with Database.open(self.db_path) as db:
                db.record_op("expose.forward", self.instance, result, detail)
        except Exception:  # noqa: BLE001 - never fail a relay over logging
            pass


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        _close(src)
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


class Exposures:
    """The registry plus the listeners that belong to it (one per mvm-api)."""

    def __init__(self, cfg: dict[str, Any], db_path: str, pve: Pve | None = None):
        self.cfg = cfg
        self.db_path = str(db_path)
        self.pve = pve or Pve()
        self._live: dict[int, Exposure] = {}
        self._lock = threading.Lock()

    # -- queries -------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        rows = []
        with Database.open(self.db_path) as db:
            stored = db.list_exposures()
        for row in stored:
            row = dict(row)
            try:
                row["guest_address"] = Exposure(self.cfg, self.db_path, row,
                                                self.pve).guest_address()
            except ExposeError as exc:
                row["guest_address"] = None
                row["error"] = str(exc)
            row["listening"] = int(row["id"]) in self._live
            rows.append(row)
        return rows

    def get(self, name: str) -> dict[str, Any]:
        with Database.open(self.db_path) as db:
            row = db.get_exposure(name)
        if not row:
            raise ExposeError(f"no such exposure: {name}")
        return dict(row)

    # -- mutations -----------------------------------------------------
    def add(self, name: str, instance: str, guest_port: int, *, bind: str,
            listen_port: int | None = None) -> dict[str, Any]:
        address = validate_bind_address(bind)
        with Database.open(self.db_path) as db:
            inst = db.get_instance(instance)
            if not inst:
                raise ExposeError(f"no such instance: {instance}")
            if db.get_exposure(name):
                raise ExposeError(f"exposure {name!r} already exists")
            used = {int(row["listen_port"]) for row in db.list_exposures()}
        port = int(listen_port or free_port(self.cfg, address, used))
        if port in used:
            raise ExposeError(f"port {port} is already published")
        with Database.open(self.db_path) as db:
            row = db.insert_exposure(
                name=name, instance=instance, guest_port=int(guest_port),
                listen_address=address, listen_port=port,
            )
        exposure = Exposure(self.cfg, self.db_path, row, self.pve)
        try:
            exposure.start()
        except ExposeError:
            # No listener, no registration: otherwise the name and port stay
            # taken by an exposure that never served anything.
            with Database.open(self.db_path) as db:
                db.delete_exposure(name)
            raise
        with self._lock:
            self._live[int(row["id"])] = exposure
        with Database.open(self.db_path) as db:
            db.record_op("expose.add", name, "ok",
                         f"instance={instance} {address}:{port} ->"
                         f" {instance}:{int(guest_port)}")
        return {**{k: row[k] for k in row}, "listening": True,
                "url": f"{address}:{port}"}

    def remove(self, name: str) -> dict[str, Any]:
        with Database.open(self.db_path) as db:
            row = db.get_exposure(name)
        if not row:
            raise ExposeError(f"no such exposure: {name}")
        with self._lock:
            live = self._live.pop(int(row["id"]), None)
        if live is not None:
            live.stop()
        with Database.open(self.db_path) as db:
            db.delete_exposure(name)
            db.record_op("expose.rm", name, "ok",
                         f"{row['listen_address']}:{row['listen_port']} closed")
        return dict(row)

    # -- daemon integration --------------------------------------------
    def start_all(self) -> dict[str, Any]:
        """Start every registered exposure (called when mvm-api boots)."""
        started: list[str] = []
        failed: list[dict[str, str]] = []
        with Database.open(self.db_path) as db:
            stored = db.list_exposures()
        for row in stored:
            exposure = Exposure(self.cfg, self.db_path, row, self.pve)
            try:
                exposure.start()
            except ExposeError as exc:
                failed.append({"name": str(row["name"]), "error": str(exc)})
                continue
            with self._lock:
                self._live[int(row["id"])] = exposure
            started.append(str(row["name"]))
        return {"started": started, "failed": failed}

    def prune(self) -> list[str]:
        """Stop listeners whose registration is gone (e.g. instance destroyed)."""
        with Database.open(self.db_path) as db:
            ids = {int(row["id"]) for row in db.list_exposures()}
        with self._lock:
            gone = {key: exp for key, exp in self._live.items() if key not in ids}
            for key in gone:
                self._live.pop(key, None)
        for exposure in gone.values():
            exposure.stop()
        return [f"{exp.address}:{exp.port}" for exp in gone.values()]

    def stop_all(self) -> None:
        with self._lock:
            live = list(self._live.values())
            self._live.clear()
        for exposure in live:
            exposure.stop()

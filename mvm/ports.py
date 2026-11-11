"""Publish a container port onto a port of the tailnet.

A *port mapping* forwards one TCP port of one guest to one port on this node's
Tailscale address, using ``tailscale serve``.  Four transport modes are
supported, matching ``tailscale serve``:

==========  ==========================================================
mode        tailscale serve flag            use for
==========  ==========================================================
``https``   ``--https=<port>`` (default)    HTTP apps; tailscale issues
                                           the TLS certificate for you
``http``    ``--http=<port>``              plain HTTP (no TLS)
``tcp``     ``--tcp=<port>``               any raw TCP protocol (ssh,
                                           postgres, game servers, ...)
``tls-tcp``  ``--tls-terminated-tcp=``     TLS terminated at the node, then
                                           forwarded as plain TCP
==========  ==========================================================

The mapping is recorded in SQLite so mvm can list it, clean it up when the
instance is destroyed, and detect drift when someone edits the serve config by
hand.  mvm only ever removes serve entries **it** created: entries found in
``tailscale serve status`` that are not in the database are reported as
unmanaged and left alone.

Example
-------
::

    mvm port map web-01 8080              # -> https://<node>.<tailnet>:10000
    mvm port map web-01 8080 --as 8443
    mvm port map db-01 5432 --mode tcp --as 15432
    mvm port list
    mvm port rm --instance web-01 --guest-port 8080
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any, Sequence

from .db import Database

MODES = ("https", "http", "tcp", "tls-tcp")

_FLAG = {
    "https": "--https",
    "http": "--http",
    "tcp": "--tcp",
    "tls-tcp": "--tls-terminated-tcp",
}

#: Modes that are exposed as an HTTP(S) reverse proxy (path/host routing
#: applies) rather than a raw byte forwarder.
HTTP_MODES = ("https", "http")


class PortError(RuntimeError):
    """A port mapping could not be created, removed or resolved."""


def validate_port(value: Any, *, what: str = "port") -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise PortError(f"{what} must be an integer, got {value!r}") from None
    if not 1 <= port <= 65535:
        raise PortError(f"{what} must be between 1 and 65535, got {port}")
    return port


def validate_mode(value: Any) -> str:
    mode = str(value or "https").strip().lower()
    if mode not in MODES:
        raise PortError(f"unknown mode {value!r}; choose one of {', '.join(MODES)}")
    return mode


def validate_path(value: Any) -> str:
    path = str(value or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    if not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", path):
        raise PortError(f"unsupported characters in path {value!r}")
    return path


class Tailscale:
    """Minimal ``tailscale`` CLI adapter (status / serve / unserve)."""

    def __init__(
        self,
        binary: str = "tailscale",
        *,
        use_sudo: bool = False,
        timeout: int = 60,
        runner=None,
    ):
        self.binary = binary
        self.use_sudo = use_sudo
        self.timeout = int(timeout)
        self._runner = runner
        self._dns: str | None = None

    # -- plumbing ------------------------------------------------------
    def _argv(self, args: Sequence[str]) -> list[str]:
        argv = [self.binary, *[str(a) for a in args]]
        return (["sudo", "-n"] + argv) if self.use_sudo else argv

    def _run(self, args: Sequence[str], *, check: bool = True):
        argv = self._argv(args)
        if self._runner is not None:
            return self._runner(argv)
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=self.timeout, check=False
        )
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise PortError(
                f"`{' '.join(argv)}` failed (rc={proc.returncode})"
                + (f": {detail[-1]}" if detail else "")
            )
        return proc

    def available(self) -> bool:
        return bool(shutil.which(self.binary) or self.binary.startswith("/"))

    # -- queries -------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Parsed ``tailscale serve status --json`` (empty dict when unset)."""
        proc = self._run(["serve", "status", "--json"], check=False)
        if getattr(proc, "returncode", 0) != 0:
            return {}
        raw = (proc.stdout or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def dns_name(self) -> str:
        """This node's MagicDNS name without the trailing dot."""
        if self._dns is not None:
            return self._dns
        proc = self._run(["status", "--json"], check=False)
        name = ""
        if getattr(proc, "returncode", 0) == 0 and proc.stdout:
            try:
                data = json.loads(proc.stdout)
                name = str((data.get("Self") or {}).get("DNSName") or "")
            except (json.JSONDecodeError, AttributeError):
                name = ""
        self._dns = name.rstrip(".") or "localhost"
        return self._dns

    def entry(self, tailnet_port: int) -> dict[str, Any] | None:
        """The serve config entry serving ``tailnet_port``, if any."""
        data = self.status()
        key = str(int(tailnet_port))
        tcp = (data.get("TCP") or {}).get(key)
        if not tcp:
            return None
        host = self.dns_name()
        web = (data.get("Web") or {}).get(f"{host}:{key}") or {}
        handlers = web.get("Handlers") or {}
        root = handlers.get("/") or {}
        if tcp.get("HTTPS"):
            mode = "https"
        elif tcp.get("HTTP"):
            mode = "http"
        elif tcp.get("TCPForward"):
            mode = "tcp"
        elif tcp.get("TLSTerminatedTCP"):
            mode = "tls-tcp"
        else:
            mode = "unknown"
        target = tcp.get("TCPForward") or root.get("Proxy") or root.get("Path") or ""
        return {
            "tailnet_port": int(tailnet_port),
            "mode": mode,
            "target": str(target),
            "path": "/",
            "handlers": sorted(handlers),
        }

    def managed_ports(self) -> dict[int, dict[str, Any]]:
        data = self.status()
        out: dict[int, dict[str, Any]] = {}
        for key in (data.get("TCP") or {}):
            try:
                port = int(key)
            except (TypeError, ValueError):
                continue
            entry = self.entry(port)
            if entry:
                out[port] = entry
        return out

    # -- mutations -----------------------------------------------------
    def publish(self, *, mode: str, tailnet_port: int, target: str) -> None:
        flag = _FLAG[validate_mode(mode)]
        port = validate_port(tailnet_port, what="tailnet port")
        if mode in HTTP_MODES:
            spec = target if "://" in target else f"http://{target}"
        else:
            spec = target if "://" in target else f"tcp://{target}"
        self._run(["serve", "--bg", f"{flag}={port}", spec])

    def unpublish(self, *, mode: str, tailnet_port: int) -> None:
        flag = _FLAG[validate_mode(mode)]
        port = validate_port(tailnet_port, what="tailnet port")
        self._run(["serve", f"{flag}={port}", "off"], check=False)


class PortMapper:
    """Database-backed port mappings for mvm instances."""

    def __init__(self, cfg: dict[str, Any], db: Database, pve=None, *, tailscale=None):
        self.cfg = cfg
        self.db = db
        self.pve = pve
        settings = (cfg or {}).get("ports") or {}
        self.settings = settings
        self.enabled = bool(settings.get("enabled", True))
        self.default_mode = validate_mode(settings.get("mode") or "https")
        lo, hi = (settings.get("range") or [10000, 10999])[:2]
        self.range = (validate_port(lo, what="ports.range start"),
                      validate_port(hi, what="ports.range end"))
        self.host = str(settings.get("tailnet_host") or "auto")
        if tailscale is not None:
            self.ts = tailscale
        else:
            self.ts = Tailscale(
                str(settings.get("binary") or "tailscale"),
                use_sudo=bool(settings.get("use_sudo", False)),
                timeout=int(settings.get("timeout") or 60),
            )

    # -- helpers -------------------------------------------------------
    def _require_enabled(self) -> None:
        if not self.enabled:
            raise PortError(
                "port publishing is disabled; set `ports.enabled: true` in the config"
            )

    def instance(self, reference: str) -> dict[str, Any]:
        """Resolve an mvm-owned instance by name (only mvm instances may be published)."""
        inst = self.db.get_instance(str(reference))
        if not inst:
            raise PortError(
                f"unknown instance: {reference} (only mvm-managed instances can be"
                " published)"
            )
        return inst

    def guest_ip(self, inst: dict[str, Any]) -> str:
        """Current IPv4 of the guest, or a clear error when it is not running."""
        node = str(inst.get("node") or "")
        vmid = int(inst["vmid"])
        if self.pve is not None:
            state = ""
            try:
                state = str(self.pve.status(node, vmid))
            except Exception:  # noqa: BLE001 - status is best effort
                state = ""
            if state and state != "running":
                raise PortError(
                    f"instance {inst['name']} is {state}; start it before publishing"
                    " a port"
                )
            # A freshly booted guest may still be waiting on DHCP, so retry
            # briefly before falling back to the host's neighbour table.
            for attempt in range(int(self.settings.get("ip_retries") or 4)):
                ip = self._ip_from_guest(vmid)
                if ip:
                    return ip
                ip = self._ip_from_neigh(node, vmid)
                if ip:
                    return ip
                if attempt + 1 < int(self.settings.get("ip_retries") or 4):
                    time.sleep(float(self.settings.get("ip_retry_delay") or 2))
        configured = str((self.settings or {}).get("guest_ip") or "")
        if configured:
            return configured
        raise PortError(
            f"cannot determine the IPv4 address of {inst['name']}; is the container"
            " running and on a bridged interface?"
        )

    def _ip_from_guest(self, vmid: int) -> str | None:
        try:
            proc = self.pve.run(
                ["pct", "exec", str(vmid), "--", "ip", "-4", "-o", "addr",
                 "show", "dev", "eth0"],
                check=False, timeout=20,
            )
        except Exception:  # noqa: BLE001
            return None
        match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", proc.stdout or "")
        return match.group(1) if match else None

    def _ip_from_neigh(self, node: str, vmid: int) -> str | None:
        """Fall back to the host's ARP/neighbour table via the guest's MAC."""
        try:
            conf = self.pve.config(node, vmid)
        except Exception:  # noqa: BLE001
            return None
        blob = " ".join(
            str(v) for k, v in conf.items() if str(k).startswith("net")
        )
        match = re.search(r"hwaddr=([0-9A-Fa-f:]{17})", blob)
        if not match:
            return None
        mac = match.group(1).lower()
        try:
            proc = self.pve.run(["ip", "neigh", "show"], check=False, timeout=15)
        except Exception:  # noqa: BLE001
            return None
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].count(".") == 3:
                if parts[4].lower() == mac and "lladdr" in line:
                    return parts[0]
        return None

    def target_for(self, ip: str, guest_port: int) -> str:
        return f"{ip}:{int(guest_port)}"

    def tailnet_host(self) -> str:
        return self.ts.dns_name() if self.host in ("", "auto") else self.host.rstrip(".")

    def _reserved(self) -> set[int]:
        ports = {int(row["tailnet_port"]) for row in self.db.list_port_mappings()}
        ports |= set(self.ts.managed_ports())
        return ports

    def allocate(self) -> int:
        lo, hi = self.range
        used = self._reserved()
        for port in range(lo, hi + 1):
            if port not in used:
                return port
        raise PortError(
            f"no free tailnet port in {lo}-{hi}; widen ports.range or remove a mapping"
        )

    # -- operations ----------------------------------------------------
    def map(
        self,
        instance: str,
        guest_port: Any,
        *,
        tailnet_port: Any = None,
        mode: Any = None,
        path: Any = "/",
    ) -> dict[str, Any]:
        self._require_enabled()
        inst = self.instance(instance)
        gport = validate_port(guest_port, what="guest port")
        pmode = validate_mode(mode or self.default_mode)
        mount = validate_path(path)

        existing = [
            row for row in self.db.list_port_mappings(instance=inst["name"])
            if int(row["guest_port"]) == gport
        ]
        if existing:
            row = existing[0]
            raise PortError(
                f"guest port {gport} of {inst['name']} is already published on tailnet"
                f" port {row['tailnet_port']} (mapping #{row['id']}); remove it first"
            )

        if tailnet_port in (None, ""):
            tport = self.allocate()
        else:
            tport = validate_port(tailnet_port, what="tailnet port")
            clash = self.db.get_port_mapping_by_tailnet(tport)
            if clash:
                raise PortError(
                    f"tailnet port {tport} is already mapped to"
                    f" {clash['instance']}:{clash['guest_port']} (mapping #{clash['id']})"
                )
            live = self.ts.entry(tport)
            if live:
                raise PortError(
                    f"tailnet port {tport} is already served by something mvm does not"
                    f" manage ({live['mode']} -> {live['target'] or 'unknown'});"
                    " pick another port"
                )

        ip = self.guest_ip(inst)
        target = self.target_for(ip, gport)
        self.ts.publish(mode=pmode, tailnet_port=tport, target=target)

        mapping_id = self.db.insert_port_mapping(
            instance=inst["name"],
            node=str(inst.get("node") or ""),
            guest_port=gport,
            tailnet_port=tport,
            mode=pmode,
            path=mount,
            target=target,
        )
        url = self.url_for(pmode, tport, mount)
        self.db.record_op(
            "port.map",
            inst["name"],
            "ok",
            f"guest={ip}:{gport} tailnet={tport} mode={pmode} path={mount} url={url}",
        )
        return {
            "id": mapping_id,
            "instance": inst["name"],
            "vmid": int(inst["vmid"]),
            "guest_port": gport,
            "tailnet_port": tport,
            "mode": pmode,
            "path": mount,
            "target": target,
            "guest_ip": ip,
            "url": url,
        }

    def url_for(self, mode: str, tailnet_port: int, path: str = "/") -> str:
        host = self.tailnet_host()
        suffix = "" if int(tailnet_port) == 443 else f":{int(tailnet_port)}"
        if mode == "https":
            base = f"https://{host}{suffix}/"
        elif mode == "http":
            base = f"http://{host}{suffix}/"
        elif mode == "tls-tcp":
            return f"tls://{host}:{int(tailnet_port)}"
        else:
            return f"tcp://{host}:{int(tailnet_port)}"
        if path and path != "/":
            base += path.lstrip("/")
        return base

    def _row_or_error(self, mapping_id: int) -> dict[str, Any]:
        row = self.db.get_port_mapping(int(mapping_id))
        if not row:
            raise PortError(f"no such port mapping: #{mapping_id}")
        return row

    def unmap(
        self,
        mapping_id: int | None = None,
        *,
        instance: str | None = None,
        guest_port: Any = None,
    ) -> dict[str, Any]:
        """Remove one mapping (by id) or every mapping of an instance/guest port."""
        if mapping_id is not None:
            rows = [self._row_or_error(int(mapping_id))]
        elif instance is not None:
            rows = self.db.list_port_mappings(instance=str(instance))
            if guest_port not in (None, ""):
                want = validate_port(guest_port, what="guest port")
                rows = [r for r in rows if int(r["guest_port"]) == want]
            if not rows:
                detail = f" for guest port {guest_port}" if guest_port not in (None, "") else ""
                raise PortError(f"no port mapping found for instance {instance}{detail}")
        else:
            raise PortError("unmap needs a mapping id, or an instance (and optionally a port)")

        removed = []
        for row in rows:
            tport = int(row["tailnet_port"])
            # Only remove the serve entry if it is still the one we created.
            live = self.ts.entry(tport)
            if live is None:
                note = "serve entry already gone"
            elif str(live.get("target") or "") and self._same_target(row, live):
                self.ts.unpublish(mode=str(row["mode"]), tailnet_port=tport)
                note = "serve entry removed"
            else:
                note = (
                    "serve entry left untouched (it now points somewhere else:"
                    f" {live.get('mode')} -> {live.get('target')})"
                )
            self.db.delete_port_mapping(int(row["id"]))
            self.db.record_op(
                "port.unmap", str(row["instance"]), "ok",
                f"id={row['id']} tailnet={tport} guest_port={row['guest_port']} {note}",
            )
            removed.append({
                "id": int(row["id"]),
                "instance": row["instance"],
                "guest_port": int(row["guest_port"]),
                "tailnet_port": tport,
                "note": note,
            })
        return {"removed": removed, "count": len(removed)}

    @staticmethod
    def _same_target(row: dict[str, Any], live: dict[str, Any]) -> bool:
        target = str(live.get("target") or "")
        guest_port = int(row["guest_port"])
        return target.endswith(f":{guest_port}")

    def cleanup_instance(self, instance: str) -> list[dict[str, Any]]:
        """Drop every mapping of an instance; used when the instance is destroyed."""
        try:
            rows = self.db.list_port_mappings(instance=str(instance))
        except Exception:  # noqa: BLE001 - never block a destroy
            return []
        removed: list[dict[str, Any]] = []
        for row in rows:
            try:
                result = self.unmap(int(row["id"]))
                removed.extend(result["removed"])
            except Exception as exc:  # noqa: BLE001
                self.db.record_op(
                    "port.unmap", str(instance), "failed",
                    f"id={row['id']} error={exc}",
                )
        return removed

    def list(self, *, verify: bool = False) -> list[dict[str, Any]]:
        rows = self.db.list_port_mappings()
        live = self.ts.managed_ports() if verify else {}
        out = []
        for row in rows:
            entry = dict(row)
            entry["url"] = self.url_for(
                str(row["mode"]), int(row["tailnet_port"]), str(row["path"] or "/")
            )
            entry["node"] = entry.get("node") or ""
            entry["host"] = self.tailnet_host()
            target = str(row.get("target") or "")
            entry["target"] = target
            entry["guest_ip"] = target.rsplit(":", 1)[0] if ":" in target else ""
            if verify:
                present = live.get(int(row["tailnet_port"]))
                entry["live"] = bool(present)
                entry["live_target"] = str((present or {}).get("target") or "")
                entry["drift"] = None if present else "serve entry missing"
                if present and not self._same_target(row, present):
                    entry["drift"] = (
                        f"serve entry points to {present.get('target')}"
                    )
            out.append(entry)
        return out

    def inspect(self, mapping_id: int) -> dict[str, Any]:
        row = dict(self._row_or_error(int(mapping_id)))
        row["url"] = self.url_for(
            str(row["mode"]), int(row["tailnet_port"]), str(row["path"] or "/")
        )
        row["host"] = self.tailnet_host()
        target = str(row.get("target") or "")
        if target:
            row["guest_ip"] = target.rsplit(":", 1)[0]
        live = self.ts.entry(int(row["tailnet_port"]))
        row["live"] = live
        try:
            inst = self.db.get_instance(str(row["instance"]))
            row["guest_ip"] = self.guest_ip(inst) if inst else None
        except (PortError, Exception):  # noqa: BLE001
            row["guest_ip"] = None
        return row

    # -- drift ---------------------------------------------------------
    def drift(self) -> dict[str, Any]:
        """Compare the database with the live ``tailscale serve`` config."""
        rows = self.db.list_port_mappings()
        live = self.ts.managed_ports()
        by_port = {int(r["tailnet_port"]): r for r in rows}

        missing: list[dict[str, Any]] = []
        retargeted: list[dict[str, Any]] = []
        for row in rows:
            port = int(row["tailnet_port"])
            entry = live.get(port)
            if entry is None:
                missing.append(dict(row))
            elif not self._same_target(row, entry):
                retargeted.append({
                    **dict(row),
                    "live_mode": entry.get("mode"),
                    "live_target": entry.get("target"),
                })

        unmanaged = [
            {"tailnet_port": port, **entry}
            for port, entry in sorted(live.items())
            if port not in by_port
        ]
        return {
            "mappings": len(rows),
            "live_entries": len(live),
            "missing_in_serve": missing,
            "retargeted": retargeted,
            "unmanaged_entries": unmanaged,
            "drift": bool(missing or retargeted),
        }

    def repair(self) -> dict[str, Any]:
        """Re-create serve entries that disappeared (database is the intent)."""
        fixed: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        report = self.drift()
        for row in report["missing_in_serve"] + report["retargeted"]:
            inst = self.db.get_instance(str(row["instance"]))
            if not inst:
                errors.append({
                    "id": row["id"],
                    "instance": row["instance"],
                    "error": "instance no longer exists in the database",
                })
                continue
            try:
                ip = self.guest_ip(inst)
                target = self.target_for(ip, int(row["guest_port"]))
                self.ts.publish(
                    mode=str(row["mode"]),
                    tailnet_port=int(row["tailnet_port"]),
                    target=target,
                )
                self.db.update_port_mapping_target(int(row["id"]), target)
                self.db.record_op(
                    "port.repair", str(row["instance"]), "ok",
                    f"id={row['id']} tailnet={row['tailnet_port']} target={target}",
                )
                fixed.append({"id": row["id"], "tailnet_port": row["tailnet_port"],
                              "target": target})
            except PortError as exc:
                errors.append({"id": row["id"], "instance": row["instance"],
                               "error": str(exc)})
        return {"fixed": fixed, "errors": errors, "report": report}

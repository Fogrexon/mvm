"""Thin, defensive adapter around the Proxmox VE command line tools.

Only the documented CLIs are used (pct, pvesm, pvesh).  Every command is passed
as an argv list -- no shell is ever involved, so guest names and paths cannot
inject commands.

Node awareness
--------------
There is no single fixed node any more.  Node-scoped operations take the node as
an argument:

* On the **local** node (the hostname mvm runs on) ``pct`` is used, which is the
  fast path and the only one that supports ``exec``/``enter``/``journal``.
* On **remote** cluster nodes the cluster API (``pvesh``) is used, e.g.
  ``pvesh create /nodes/{node}/lxc/{vmid}/status/start``.  These calls are
  genuinely routed to the owning node; they are not faked.  ``pct exec`` has no
  API equivalent, so interactive/exec access to a remote guest is refused with a
  clear error rather than silently doing something else.

Cluster-wide discovery uses ``pvesh get /nodes`` and
``pvesh get /cluster/resources --type vm``, with a per-node fallback if the
cluster endpoint is unavailable.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from typing import Any, Iterable, Sequence


class PveError(RuntimeError):
    """A Proxmox command failed."""

    def __init__(self, message: str, *, argv: Sequence[str] | None = None,
                 returncode: int | None = None, stdout: str = "", stderr: str = ""):
        super().__init__(message)
        self.argv = list(argv or [])
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def as_dict(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "argv": self.argv,
            "returncode": self.returncode,
            "stdout": self.stdout.strip()[-4000:],
            "stderr": self.stderr.strip()[-4000:],
        }


def _decode_output(value: bytes | None) -> str:
    """Keep exec responses text-shaped; binary I/O is handled by ``mvm cp``."""
    return (value or b"").decode("utf-8", errors="replace")


def _resolve(binary: str, candidates: Iterable[str]) -> str:
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which(binary)
    if found:
        return found
    # Last resort: return the conventional path so the error message is useful.
    return next(iter(candidates), binary)


PCT = _resolve("pct", ["/usr/sbin/pct", "/usr/bin/pct"])
PVESM = _resolve("pvesm", ["/usr/sbin/pvesm", "/usr/bin/pvesm"])
PVESH = _resolve("pvesh", ["/usr/bin/pvesh", "/usr/sbin/pvesh"])
PVE_VERSION = _resolve("pveversion", ["/usr/bin/pveversion", "/usr/sbin/pveversion"])
JOURNALCTL = _resolve("journalctl", ["/usr/bin/journalctl", "/bin/journalctl"])
LXC_ATTACH = _resolve("lxc-attach", ["/usr/bin/lxc-attach", "/usr/sbin/lxc-attach"])
_SYSTEM_PCT = PCT

#: Variables ``pct exec`` deletes before attaching (PVE's rust SSL probe sets
#: them for the host; inside a guest they point at the wrong CA store).
_PCT_CLEARED_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR")


def guest_exec_argv(vmid: int, command: Sequence[str]) -> list[str]:
    """argv that runs *command* in local container *vmid*, like ``pct exec``.

    ``pct exec`` only loads the config, checks the guest is running and then
    execs ``lxc-attach -n <vmid> --keep-env -- ...``; its Perl/PVE start-up
    alone costs ~0.35 s per call, while ``lxc-attach`` takes ~10 ms.  Calling
    ``lxc-attach`` directly keeps the same semantics (environment kept, the
    two SSL variables dropped).  Falls back to ``pct exec`` when lxc-attach is
    not installed, or when ``PCT`` was replaced (tests point it at a stub).
    """
    parts = [str(part) for part in command]
    if PCT != _SYSTEM_PCT or not os.path.isfile(LXC_ATTACH):
        return [PCT, "exec", str(int(vmid)), "--", *parts]
    argv = [LXC_ATTACH, "-n", str(int(vmid)), "--keep-env", "--", *parts]
    unset = [name for name in _PCT_CLEARED_ENV if name in os.environ]
    if unset:
        prefix = ["env"]
        for name in unset:
            prefix += ["-u", name]
        argv = prefix + argv
    return argv


def shell_join(argv: Sequence[str]) -> str:
    """Render an argv list for display/dry-run output (never executed)."""
    return " ".join(shlex.quote(str(part)) for part in argv)


class Pve:
    def __init__(
        self,
        *,
        local_node: str | None = None,
        use_sudo: bool | None = None,
        timeout: int = 180,
        cache_ttl: float = 2.0,
    ):
        self.local_node = local_node or os.uname().nodename
        if use_sudo is None:
            use_sudo = os.geteuid() != 0
        self.use_sudo = use_sudo
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self._cache: dict[str, tuple[float, Any]] = {}

    # -- process helpers ----------------------------------------------
    def _wrap(self, argv: Sequence[str]) -> list[str]:
        cmd = [str(part) for part in argv]
        if self.use_sudo:
            cmd = ["sudo", "-n"] + cmd
        return cmd

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout: int | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self._wrap(argv)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                input=input_text,
            )
        except subprocess.TimeoutExpired as exc:
            raise PveError(
                f"command timed out after {timeout or self.timeout}s: {shell_join(cmd)}",
                argv=cmd,
            ) from exc
        except FileNotFoundError as exc:
            raise PveError(f"command not found: {cmd[0]}", argv=cmd) from exc
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise PveError(
                f"command failed ({proc.returncode}): {shell_join(cmd)}: {detail}",
                argv=cmd,
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        return proc

    def run_bytes(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout: int | None = None,
        input_bytes: bytes | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        """Byte-oriented sibling of :meth:`run`; the only path that feeds raw
        bytes to a child.  ``run`` keeps its ``text=True`` contract unchanged.
        """
        cmd = self._wrap(argv)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=False,
                timeout=timeout or self.timeout,
                input=input_bytes,
            )
        except subprocess.TimeoutExpired as exc:
            raise PveError(
                f"command timed out after {timeout or self.timeout}s: {shell_join(cmd)}",
                argv=cmd,
            ) from exc
        except FileNotFoundError as exc:
            raise PveError(f"command not found: {cmd[0]}", argv=cmd) from exc
        if check and proc.returncode != 0:
            stdout = _decode_output(proc.stdout)
            stderr = _decode_output(proc.stderr)
            detail = (stderr or stdout).strip()
            raise PveError(
                f"command failed ({proc.returncode}): {shell_join(cmd)}: {detail}",
                argv=cmd,
                returncode=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            )
        return proc

    def run_interactive(self, argv: Sequence[str]) -> int:
        """Run a command attached to the caller's stdio (shell/console)."""
        cmd = self._wrap(argv)
        return subprocess.call(cmd)

    # -- cache ---------------------------------------------------------
    def invalidate(self) -> None:
        self._cache.clear()

    def _cached(self, key: str, ttl: float, func) -> Any:
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        value = func()
        self._cache[key] = (now + ttl, value)
        return value

    # -- pvesh ---------------------------------------------------------
    def pvesh(self, method: str, path: str, params: dict[str, Any] | None = None,
              *, timeout: int | None = None) -> Any:
        argv = [PVESH, method, path]
        for key, value in (params or {}).items():
            if value is None:
                continue
            if isinstance(value, bool):
                value = "1" if value else "0"
            argv.extend([f"--{key}", str(value)])
        if method == "get":
            argv.extend(["--output-format", "json"])
        proc = self.run(argv, timeout=timeout)
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    def pvesh_get(self, path: str) -> Any:
        return self.pvesh("get", path)

    # -- cluster / node discovery -------------------------------------
    @property
    def is_local_node(self) -> str:
        return self.local_node

    def is_local(self, node: str) -> bool:
        return str(node) == self.local_node

    def nodes(self) -> list[dict[str, Any]]:
        """Cluster nodes with capacity, from ``pvesh get /nodes``."""

        def fetch() -> list[dict[str, Any]]:
            data = self.pvesh_get("/nodes")
            rows: list[dict[str, Any]] = []
            for item in data or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") not in (None, "node"):
                    continue
                node = item.get("node") or str(item.get("id", "")).split("/")[-1]
                if not node:
                    continue
                rows.append(
                    {
                        "node": node,
                        "status": str(item.get("status") or "unknown"),
                        "cpu": float(item.get("cpu") or 0.0),
                        "maxcpu": int(item.get("maxcpu") or 0),
                        "mem": int(item.get("mem") or 0),
                        "maxmem": int(item.get("maxmem") or 0),
                        "disk": int(item.get("disk") or 0),
                        "maxdisk": int(item.get("maxdisk") or 0),
                        "uptime": int(item.get("uptime") or 0),
                        "level": str(item.get("level") or ""),
                    }
                )
            rows.sort(key=lambda row: row["node"])
            return rows

        return self._cached("nodes", self.cache_ttl, fetch)

    def node_names(self) -> list[str]:
        return [row["node"] for row in self.nodes()]

    def node(self, name: str) -> dict[str, Any] | None:
        for row in self.nodes():
            if row["node"] == name:
                return row
        return None

    def node_status(self, node: str | None = None) -> dict[str, Any]:
        node = node or self.local_node
        data = self.pvesh_get(f"/nodes/{node}/status")
        return data if isinstance(data, dict) else {}

    # -- guests --------------------------------------------------------
    def cluster_guests(self) -> list[dict[str, Any]]:
        """All LXC/QEMU guests in the cluster (normalized)."""

        def fetch() -> list[dict[str, Any]]:
            data = None
            cluster_error = None
            # Some pvesh builds refuse a query string in the path ("No 'get'
            # handler defined for '/cluster/resources?type=vm'"), so the two
            # attempts have to be independent: a failure in the first must not
            # skip the parameter form.
            try:
                data = self.pvesh_get("/cluster/resources?type=vm")
                if not isinstance(data, list):
                    data = None
            except PveError:
                data = None
            if data is None:
                try:
                    data = self.pvesh("get", "/cluster/resources", {"type": "vm"})
                except PveError as exc:
                    cluster_error = exc
                    data = None
            guests: list[dict[str, Any]] = []
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") not in ("lxc", "qemu"):
                        continue
                    vmid = item.get("vmid")
                    node = item.get("node")
                    if vmid is None or not node:
                        continue
                    guests.append(
                        {
                            "vmid": int(vmid),
                            "node": str(node),
                            "name": str(item.get("name") or ""),
                            "status": str(item.get("status") or "unknown"),
                            "type": str(item.get("type")),
                            "template": bool(item.get("template") or 0),
                            # Live usage, straight from the cluster resources
                            # payload: the panel draws per-guest CPU / RAM /
                            # disk meters from these.
                            "cpu": float(item.get("cpu") or 0.0),
                            "maxcpu": int(item.get("maxcpu") or 0),
                            "mem": int(item.get("mem") or 0),
                            "maxmem": int(item.get("maxmem") or 0),
                            "disk": int(item.get("disk") or 0),
                            "maxdisk": int(item.get("maxdisk") or 0),
                            "uptime": int(item.get("uptime") or 0),
                            "netin": int(item.get("netin") or 0),
                            "netout": int(item.get("netout") or 0),
                        }
                    )
            if not guests:
                # Degrade gracefully: walk the node list instead.
                nodes = self.nodes()
                if not nodes and cluster_error:
                    raise cluster_error
                for row in nodes:
                    try:
                        guests.extend(self.list_guests(row["node"]))
                    except PveError:
                        continue
            guests.sort(key=lambda guest: (guest["node"], guest["vmid"]))
            return guests

        return self._cached("cluster_guests", min(self.cache_ttl, 2.0), fetch)

    def list_guests(self, node: str | None = None) -> list[dict[str, Any]]:
        """Guests on one node (default: local node)."""
        node = node or self.local_node
        if self.is_local(node):
            return self._pct_list(node)
        data = self.pvesh_get(f"/nodes/{node}/lxc")
        rows: list[dict[str, Any]] = []
        for item in data or []:
            if not isinstance(item, dict):
                continue
            vmid = item.get("vmid")
            if vmid is None:
                continue
            rows.append(
                {
                    "vmid": int(vmid),
                    "node": node,
                    "status": str(item.get("status") or "unknown"),
                    "lock": str(item.get("lock") or ""),
                    "name": str(item.get("name") or ""),
                    "type": "lxc",
                    "template": False,
                    "cpu": float(item.get("cpu") or 0.0),
                    "maxcpu": int(item.get("maxcpu") or 0),
                    "mem": int(item.get("mem") or 0),
                    "maxmem": int(item.get("maxmem") or 0),
                    "disk": int(item.get("disk") or 0),
                    "maxdisk": int(item.get("maxdisk") or 0),
                    "uptime": int(item.get("uptime") or 0),
                    "netin": int(item.get("netin") or 0),
                    "netout": int(item.get("netout") or 0),
                }
            )
        rows.sort(key=lambda guest: guest["vmid"])
        return rows

    def _pct_list(self, node: str) -> list[dict[str, Any]]:
        """Parse ``pct list`` for the local node."""
        out = self.run([PCT, "list"]).stdout
        guests: list[dict[str, Any]] = []
        for line in out.splitlines()[1:]:
            if not line.strip():
                continue
            match = re.match(r"^\s*(\d+)\s+(\S+)(?:\s+(.*))?$", line)
            if not match:
                continue
            vmid = int(match.group(1))
            status = match.group(2)
            rest = (match.group(3) or "").strip()
            lock = ""
            name = ""
            if rest:
                parts = rest.split(None, 1)
                if len(parts) == 2 and self._looks_like_lock(parts[0]):
                    lock = parts[0]
                    name = parts[1].strip()
                else:
                    name = rest
            guests.append(
                {
                    "vmid": vmid,
                    "node": node,
                    "status": status,
                    "lock": lock,
                    "name": name,
                    "type": "lxc",
                    "template": self._is_template(node, vmid),
                    # ``pct list`` carries no usage; callers treat these as
                    # "unknown" rather than inventing numbers.
                    "cpu": 0.0,
                    "maxcpu": 0,
                    "mem": 0,
                    "maxmem": 0,
                    "disk": 0,
                    "maxdisk": 0,
                    "uptime": 0,
                    "netin": 0,
                    "netout": 0,
                }
            )
        return guests

    def _is_template(self, node: str, vmid: int) -> bool:
        """Whether the guest is a template, from its config file.

        ``pct list`` does not say; reading ``/etc/pve/lxc/<vmid>.conf`` is a
        cheap local file read on the owning node and does not need a pct call.
        """
        if not self.is_local(node):
            return False
        try:
            with open(f"/etc/pve/lxc/{int(vmid)}.conf", "r", encoding="utf-8",
                      errors="replace") as handle:
                for line in handle:
                    if line.startswith("template:"):
                        return line.split(":", 1)[1].strip() in {"1", "true"}
        except OSError:
            return False
        return False

    @staticmethod
    def _looks_like_lock(token: str) -> bool:
        known = {
            "backup", "create", "destroyed", "disk", "fstrim", "migrate",
            "mounted", "rollback", "snapshot", "snapshot-delete", "suspending",
            "suspended", "paused", "clone",
        }
        if not token:
            return False
        if token in known:
            return True
        return bool(re.fullmatch(r"[a-z][a-z0-9_,-]*", token)) and token not in {
            "running", "stopped",
        }

    def guest(self, node: str, vmid: int) -> dict[str, Any] | None:
        if not self.is_local(node):
            for candidate in self.cluster_guests():
                if candidate["vmid"] == int(vmid) and candidate["node"] == node:
                    return candidate
        for guest in self.list_guests(node):
            if guest["vmid"] == int(vmid):
                return guest
        return None

    def find_guest(self, reference: str) -> list[dict[str, Any]]:
        """Resolve a VMID or PVE hostname across the cluster."""
        ref = str(reference).strip()
        if not ref:
            return []
        guests = self.cluster_guests()
        if ref.isdigit():
            return [guest for guest in guests if guest["vmid"] == int(ref)]
        exact = [guest for guest in guests if guest["name"] == ref]
        if exact:
            return exact
        return [guest for guest in guests if guest["name"].lower() == ref.lower()]

    def guest_status(self, node: str, vmid: int) -> dict[str, Any]:
        """Live status dict for a guest (works for local and remote nodes)."""
        try:
            data = self.pvesh_get(f"/nodes/{node}/lxc/{int(vmid)}/status/current")
            if isinstance(data, dict):
                return data
        except PveError:
            # Not all PVE versions expose this status endpoint.
            pass
        if self.is_local(node):
            guest = self.guest(node, vmid)
            return guest or {}
        return {}

    def status(self, node: str, vmid: int) -> str:
        data = self.guest_status(node, vmid)
        state = data.get("status")
        if state:
            return str(state)
        if self.is_local(node):
            out = self.run([PCT, "status", str(int(vmid))]).stdout
            match = re.search(r"status:\s*(\S+)", out)
            if match:
                return match.group(1)
            return out.strip()
        return "unknown"

    def config(self, node: str, vmid: int) -> dict[str, Any]:
        """Container configuration as a dict; repeated keys become lists."""
        data = self.pvesh_get(f"/nodes/{node}/lxc/{int(vmid)}/config")
        conf: dict[str, Any] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "lxc" and isinstance(value, list):
                    for pair in value:
                        if isinstance(pair, (list, tuple)) and len(pair) == 2:
                            self._add_conf(conf, str(pair[0]), str(pair[1]))
                    continue
                if key in {"digest", "pending"}:
                    continue
                if isinstance(value, list):
                    for item in value:
                        self._add_conf(conf, key, str(item))
                else:
                    self._add_conf(conf, key, value)
        return conf

    @staticmethod
    def _add_conf(conf: dict[str, Any], key: str, value: Any) -> None:
        if key in conf:
            if not isinstance(conf[key], list):
                conf[key] = [conf[key]]
            conf[key].append(value)
        else:
            conf[key] = value

    # -- lifecycle -----------------------------------------------------
    def create(self, node: str, vmid: int, template: str,
               options: Sequence[tuple[str, str]]) -> str:
        if self.is_local(node):
            argv = [PCT, "create", str(int(vmid)), template]
            for key, value in options:
                argv.extend([key, value])
            out = self.run(argv, timeout=900).stdout
        else:
            params: dict[str, Any] = {"vmid": int(vmid), "ostemplate": template}
            for key, value in options:
                params[str(key).lstrip("-")] = value
            self.pvesh("create", f"/nodes/{node}/lxc", params, timeout=900)
            out = ""
        self.invalidate()
        return out

    def set(self, node: str, vmid: int, options: Sequence[tuple[str, str]],
            delete: Sequence[str] | None = None) -> str:
        if self.is_local(node):
            argv = [PCT, "set", str(int(vmid))]
            for key, value in options:
                argv.extend([key, value])
            if delete:
                argv.extend(["--delete", ",".join(delete)])
            out = self.run(argv).stdout
        else:
            params: dict[str, Any] = {}
            for key, value in options:
                params[str(key).lstrip("-")] = value
            if delete:
                params["delete"] = ",".join(delete)
            self.pvesh("set", f"/nodes/{node}/lxc/{int(vmid)}/config", params)
            out = ""
        self.invalidate()
        return out

    def start(self, node: str, vmid: int) -> str:
        if self.is_local(node):
            out = self.run([PCT, "start", str(int(vmid))], timeout=300).stdout
        else:
            self.pvesh("create", f"/nodes/{node}/lxc/{int(vmid)}/status/start",
                       timeout=300)
            out = ""
        self.invalidate()
        return out

    def stop(self, node: str, vmid: int, *, force: bool = False) -> str:
        # `pct stop` has no --force flag; PVE already escalates to SIGKILL after
        # its internal timeout, so `force` changes nothing here.
        if self.is_local(node):
            out = self.run([PCT, "stop", str(int(vmid))], timeout=300).stdout
        else:
            self.pvesh("create", f"/nodes/{node}/lxc/{int(vmid)}/status/stop",
                       timeout=300)
            out = ""
        self.invalidate()
        return out

    def reboot(self, node: str, vmid: int) -> str:
        if self.is_local(node):
            out = self.run([PCT, "reboot", str(int(vmid))], timeout=300).stdout
        else:
            self.pvesh("create", f"/nodes/{node}/lxc/{int(vmid)}/status/reboot",
                       timeout=300)
            out = ""
        self.invalidate()
        return out

    def destroy(self, node: str, vmid: int, *, force: bool = False,
                purge: bool = False) -> str:
        if self.is_local(node):
            argv = [PCT, "destroy", str(int(vmid))]
            if force:
                argv.append("--force")
            if purge:
                argv.append("--purge")
            out = self.run(argv, timeout=600).stdout
        else:
            params: dict[str, Any] = {}
            if force:
                params["force"] = True
            if purge:
                params["purge"] = True
            self.pvesh("delete", f"/nodes/{node}/lxc/{int(vmid)}", params,
                       timeout=600)
            out = ""
        self.invalidate()
        return out

    def pending_keys(self, node: str, vmid: int) -> list[str]:
        """Config keys with a change PVE could not apply live (needs a restart)."""
        rows = self.pvesh_get(f"/nodes/{node}/lxc/{int(vmid)}/pending") or []
        return [str(row.get("key")) for row in rows
                if isinstance(row, dict) and ("pending" in row or row.get("delete"))]

    def snapshot(self, node: str, vmid: int, snapname: str) -> str:
        if self.is_local(node):
            return self.run([PCT, "snapshot", str(int(vmid)), snapname]).stdout
        self.pvesh("create", f"/nodes/{node}/lxc/{int(vmid)}/snapshot",
                   {"snapname": snapname})
        self.invalidate()
        return ""

    # -- exec / enter / logs (local node only) -------------------------
    def _require_local(self, node: str, what: str) -> None:
        if not self.is_local(node):
            raise PveError(
                f"{what} is only possible on the local node ({self.local_node});"
                f" guest is on node {node!r} and pct has no remote API equivalent."
                " Run mvm on that node (or use a node-local agent) for interactive"
                " access."
            )

    def exec(self, node: str, vmid: int, command: Sequence[str], *,
             timeout: int = 120, stdin: bytes | None = None) -> dict[str, Any]:
        self._require_local(node, "pct exec")
        argv = guest_exec_argv(vmid, command)
        if stdin is None:
            # 0.7.1 behaviour, byte-for-byte: keep the existing text path.
            proc = self.run(argv, check=False, timeout=timeout)
            returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        else:
            raw = self.run_bytes(argv, check=False, timeout=timeout,
                                 input_bytes=stdin)
            returncode = raw.returncode
            stdout = _decode_output(raw.stdout)
            stderr = _decode_output(raw.stderr)
        if (returncode != 0 and argv[0] != PCT and not stdout
                and "Failed to get init pid" in (stderr or "")):
            # Keep pct's wording/status for a stopped or missing guest instead
            # of lxc-attach's internal "Connection refused" trace.
            if os.path.exists(f"/etc/pve/lxc/{int(vmid)}.conf"):
                stderr = f"container '{int(vmid)}' not running!\n"
            else:
                stderr = (f"Configuration file 'nodes/{node}/lxc/{int(vmid)}.conf'"
                          " does not exist\n")
            returncode = 255
        return {
            "vmid": int(vmid),
            "node": node,
            "argv": [str(part) for part in command],
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "success": returncode == 0,
        }

    def enter(self, node: str, vmid: int) -> int:
        self._require_local(node, "pct enter")
        return self.run_interactive([PCT, "enter", str(int(vmid))])

    def journal(self, node: str, vmid: int, lines: int = 100) -> str:
        self._require_local(node, "journalctl")
        proc = self.run(
            [JOURNALCTL, "-u", f"pve-container@{int(vmid)}", "-n", str(int(lines)),
             "--no-pager", "--output=short-iso"],
            check=False,
        )
        return (proc.stdout or "") + (proc.stderr or "")

    # -- node hardware / storage --------------------------------------
    def node_storage(self, node: str) -> list[dict[str, Any]]:
        """Storage status for one node (cluster API, works remotely)."""

        def fetch() -> list[dict[str, Any]]:
            try:
                data = self.pvesh_get(f"/nodes/{node}/storage")
            except PveError:
                return []
            rows: list[dict[str, Any]] = []
            for item in data or []:
                if not isinstance(item, dict):
                    continue
                total = int(item.get("total") or 0)
                used = int(item.get("used") or 0)
                avail = int(item.get("avail") or max(total - used, 0))
                content = str(item.get("content") or "")
                rows.append(
                    {
                        "node": node,
                        "storage": str(item.get("storage") or ""),
                        "type": str(item.get("type") or ""),
                        "content": content,
                        "active": bool(item.get("active")) if "active" in item else True,
                        "enabled": bool(item.get("enabled", 1)),
                        "shared": bool(item.get("shared", 0)),
                        "total": total,
                        "used": used,
                        "avail": avail,
                        "used_fraction": float(item.get("used_fraction") or 0.0),
                    }
                )
            # Fold only when the cluster storage definitions say the two
            # names point at the same host path (`GET /storage/{name}`).
            # Usage numbers are never evidence.
            groups: dict[tuple[Any, ...], list[str]] = {}
            for row in rows:
                name = str(row["storage"])
                try:
                    config = self.pvesh_get(f"/storage/{name}")
                except PveError:
                    # Only used to fold aliases; an unreadable definition must
                    # not make the whole node look storage-less to placement.
                    config = None
                row["path"] = (str(config.get("path") or "")
                               if isinstance(config, dict) else "")
                if not isinstance(config, dict) or not config.get("path"):
                    continue
                # Same type and same host path = the same storage backend
                # wearing two names. The allowed content list may differ (one
                # definition can be restricted to backups only) and that does
                # not make it a different device, so content is not part of the
                # identity key.
                key = (str(row["type"]), str(config["path"]))
                groups.setdefault(key, []).append(name)
            folded: dict[str, list[str]] = {}
            for names in groups.values():
                if len(names) < 2:
                    continue
                names.sort()
                folded[names[0]] = names[1:]
            rows = [
                {**row, "aliases": folded[row["storage"]]}
                if row["storage"] in folded else row
                for row in rows
                if row["storage"] not in {n for aliases in folded.values()
                                          for n in aliases}
            ]
            rows.sort(key=lambda row: row["storage"])
            return rows

        return self._cached(f"storage:{node}", max(self.cache_ttl, 3.0), fetch)

    def storage_for(self, node: str, storage_id: str) -> dict[str, Any] | None:
        for row in self.node_storage(node):
            if row["storage"] == storage_id or storage_id in row.get("aliases", []):
                return row
        return None

    def node_pci(self, node: str) -> list[dict[str, Any]]:
        """PCI devices of a node (used for remote GPU presence detection).

        A node whose inventory cannot be read raises: "no PCI devices" and "the
        node did not answer" are different facts, and GPU placement must not
        read the second as the first.
        """

        def fetch() -> list[dict[str, Any]]:
            data = self.pvesh_get(f"/nodes/{node}/hardware/pci")
            return data if isinstance(data, list) else []

        return self._cached(f"pci:{node}", 10.0, fetch)

    def node_gpu_presence(self, node: str) -> list[dict[str, Any]]:
        """Detect display-class PCI devices (vendor 10de/1002) on a node."""
        found: list[dict[str, Any]] = []
        for device in self.node_pci(node):
            if not isinstance(device, dict):
                continue
            pci_class = str(device.get("class") or "").lower()
            if not pci_class.startswith(("0x0300", "0x0302", "0x0380")):
                continue
            vendor = str(device.get("vendor") or "").lower()
            if vendor in {"0x10de", "0x1002"}:
                found.append(
                    {
                        "pci_id": device.get("id"),
                        "vendor": "nvidia" if vendor == "0x10de" else "amd",
                        "name": device.get("device_name") or "",
                    }
                )
        return found

    # -- local storage (status helper and template check) --------------
    def storage_status(self) -> list[dict[str, Any]]:
        out = self.run([PVESM, "status"]).stdout
        rows: list[dict[str, Any]] = []
        pattern = re.compile(
            r"^(?P<name>\S+)\s+(?P<type>\S+)\s+(?P<status>\S+)\s+"
            r"(?P<total>\d+)\s+(?P<used>\d+)\s+(?P<avail>\d+)\s+(?P<pct>[\d.]+)%\s*$"
        )
        for line in out.splitlines()[1:]:
            match = pattern.match(line.strip())
            if not match:
                continue
            values = match.groupdict()
            rows.append(
                {
                    "name": values["name"],
                    "type": values["type"],
                    "status": values["status"],
                    "total_kib": int(values["total"]),
                    "used_kib": int(values["used"]),
                    "avail_kib": int(values["avail"]),
                    "used_pct": float(values["pct"]),
                }
            )
        return rows

    def template_exists(self, volid: str, node: str | None = None) -> bool:
        if ":" not in volid:
            return False
        storage, _, name = volid.partition(":")
        if node and not self.is_local(node):
            try:
                content = self.pvesh(
                    "get", f"/nodes/{node}/storage/{storage}/content",
                    {"content": "vztmpl"},
                )
            except PveError:
                return False
            if isinstance(content, list):
                return any(
                    str(item.get("volid") or "") == volid
                    or str(item.get("volid") or "").endswith("/" + name)
                    for item in content
                    if isinstance(item, dict)
                )
            return False
        try:
            out = self.run([PVESM, "list", storage]).stdout
        except PveError:
            return False
        return name in out or volid in out

    def template_name(self, volid: str) -> str:
        return volid.split("/")[-1] if "/" in volid else volid

    def pve_version(self) -> str:
        try:
            proc = self.run([PVE_VERSION], check=False)
            match = re.search(r"pve-manager/([^\s]+)", proc.stdout or "")
            return match.group(1) if match else (proc.stdout or "").strip().splitlines()[0]
        except (PveError, IndexError):
            return "unknown"

"""GPU inventory and attachment planning.

Inventory is discovered dynamically: every candidate path is stat()ed and must
exist as a character (or block) device.  Nothing is hardcoded beyond the list of
*possible* paths in the config; the actual major/minor numbers always come from
the live device node.

Node awareness
--------------
Device nodes can only be inspected on the node mvm runs on.  For other cluster
nodes GPU presence is detected through the cluster API
(``pvesh get /nodes/{node}/hardware/pci``) and attachment uses the configured
device path candidates.  On PVE 9 the config stores only the device *path*
(PVE resolves major/minor on the owning node when the container starts), so a
remote plan is genuine, but its exact cgroup allowlist is only known on that
node.  The plan marks this with ``resolved_on_node=True`` and a warning.

Attachment security is the important part here.  When major/minor are known,
``plan_attach()`` produces an explicit allowlist of character-device major:minor
pairs plus one bind mount per device node.  A wildcard allow (``c *:* rwm`` or
``a``) is a hard error and is never generated.

Implementation note (PVE 9): ``pct create``/``pct set`` validate their options
against the PVE API schema and reject raw ``lxc.mount.entry`` /
``lxc.cgroup2.*`` keys, and /etc/pve is out of this component's write scope.  So
the plan is applied through PVE 9's native ``--devN path=...,mode=...``
passthrough, which internally writes exactly
``lxc.cgroup2.devices.allow = c <major>:<minor> rw`` plus a device-node bind
mount per entry.  The canonical mount.entry/allowlist lines are still produced
here and are printed by every dry run for auditability.

Memory (VRAM) accounting
------------------------
A shared lease can carry a VRAM *reservation* (``mem_mb``).  Reservations are
bookkeeping: the sum over a GPU's holders may not exceed its capacity, so a
create or start that would overcommit is refused, but nothing inside the GPU
enforces the number.  ``usage()`` measures what each container actually holds
(``nvidia-smi`` per-process memory, or amdgpu ``fdinfo``) and attributes the
processes to containers through their cgroup (``/lxc/<vmid>/...``), so an
instance that outgrows its reservation is reported.
"""

from __future__ import annotations

import glob as globmod
import os
import re
import stat
import subprocess
from dataclasses import dataclass, field
from typing import Any

from .config import ConfigError
from .pve import PveError


class GpuError(RuntimeError):
    pass


_ALLOW_LINE_RE = re.compile(r"^[cb] \d+:\d+ rwm?$")


@dataclass
class Device:
    path: str
    kind: str  # 'c' or 'b'
    major: int
    minor: int
    host_mode: int
    mode: str  # octal mode applied inside the container, e.g. '0666'

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "type": self.kind,
            "major": self.major,
            "minor": self.minor,
            "host_mode": oct(self.host_mode),
            "container_mode": self.mode,
        }


@dataclass
class GpuInventory:
    id: str
    vendor: str
    model: str
    devices: list[Device] = field(default_factory=list)
    online: bool = True
    missing: list[str] = field(default_factory=list)
    node: str = ""
    remote: bool = False
    candidate_paths: list[str] = field(default_factory=list)

    @property
    def lease_id(self) -> str:
        return f"{self.node}:{self.id}" if self.node else self.id

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "id": self.id,
            "lease_id": self.lease_id,
            "vendor": self.vendor,
            "model": self.model,
            "online": self.online,
            "remote": self.remote,
            "device_count": len(self.devices),
            "devices": [device.as_dict() for device in self.devices],
            "candidate_paths": list(self.candidate_paths),
            "missing_paths": list(self.missing),
        }


# ---------------------------------------------------------------------------
# discovery helpers
# ---------------------------------------------------------------------------

def _device_from_path(path: str, mode: str) -> Device | None:
    try:
        st = os.stat(path)
    except (FileNotFoundError, PermissionError):
        return None
    if not (stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode)):
        return None
    kind = "c" if stat.S_ISCHR(st.st_mode) else "b"
    return Device(
        path=path,
        kind=kind,
        major=os.major(st.st_rdev),
        minor=os.minor(st.st_rdev),
        host_mode=stat.S_IMODE(st.st_mode),
        mode=mode,
    )


def _sysfs_pci_vendor(dev_path: str) -> str | None:
    """Return the PCI vendor id (lowercase hex) for a /dev/dri node, if known."""
    name = os.path.basename(dev_path)
    base = f"/sys/class/drm/{name}/device"
    for candidate in (f"{base}/vendor", f"{base}/uevent"):
        try:
            with open(candidate, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        if candidate.endswith("vendor"):
            value = text.strip().lower()
            if value.startswith("0x"):
                value = value[2:]
            if value:
                return value
        match = re.search(r"PCI_ID=([0-9A-Fa-f]{4}):", text)
        if match:
            return match.group(1).lower()
    return None


_VENDOR_PCI = {"nvidia": "10de", "amd": "1002"}


def vendor_specs(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    gpu_cfg = cfg.get("gpu") or {}
    vendors = gpu_cfg.get("vendors") or {}
    if not isinstance(vendors, dict) or not vendors:
        raise ConfigError("gpu.vendors must be a non-empty mapping")
    return vendors


def device_mode(cfg: dict[str, Any]) -> str:
    mode = str((cfg.get("gpu") or {}).get("device_mode", "0666"))
    if not re.fullmatch(r"0[0-7]{3}", mode):
        raise ConfigError("gpu.device_mode must be an octal mode such as '0666'")
    return mode


def _read_first(paths: list[str]) -> str | None:
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read().strip()
        except OSError:
            continue
        if text:
            return text
    return None


def _detect_model(vendor: str, spec: dict[str, Any], devices: list[Device]) -> str:
    patterns = spec.get("model_sources") or []
    if vendor == "nvidia":
        for pattern in patterns:
            for path in sorted(globmod.glob(pattern)):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            key, sep, value = line.partition(":")
                            if sep and key.strip().lower() == "model" and value.strip():
                                return value.strip()
                except OSError:
                    continue
    elif vendor == "amd":
        for pattern in patterns:
            for path in sorted(globmod.glob(pattern)):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        text = fh.read().strip()
                except OSError:
                    continue
                if text and text not in {"", "0x0"}:
                    return text.replace("_", " ")
        for device in devices:
            name = os.path.basename(device.path)
            if not name.startswith("card"):
                continue
            uevent = _read_first([f"/sys/class/drm/{name}/device/uevent"])
            if uevent:
                match = re.search(r"PCI_ID=([0-9A-Fa-f:]+)", uevent)
                if match:
                    return f"AMD GPU ({match.group(1)})"
    if devices:
        return f"{vendor.upper()} GPU ({devices[0].major}:{devices[0].minor})"
    return f"{vendor.upper()} GPU"


def discover(cfg: dict[str, Any], node: str = "") -> list[GpuInventory]:
    """Discover GPU device nodes on the local node."""
    vendors = vendor_specs(cfg)
    mode = device_mode(cfg)
    inventory: list[GpuInventory] = []
    seen_ids: set[str] = set()
    for vendor, spec in vendors.items():
        spec = spec or {}
        gpu_id = str(spec.get("id") or f"{vendor}-gpu0")
        if gpu_id in seen_ids:
            raise ConfigError(f"duplicate gpu id in config: {gpu_id}")
        seen_ids.add(gpu_id)

        devices: dict[str, Device] = {}
        missing: list[str] = []
        for candidate in spec.get("candidates") or []:
            device = _device_from_path(str(candidate), mode)
            if device is None:
                missing.append(str(candidate))
            else:
                devices[device.path] = device

        expected_vendor = _VENDOR_PCI.get(vendor) or str(spec.get("pci_vendor") or "")
        for pattern in spec.get("globs") or []:
            for path in sorted(globmod.glob(str(pattern))):
                if path in devices:
                    continue
                device = _device_from_path(path, mode)
                if device is None:
                    continue
                detected = _sysfs_pci_vendor(path)
                if detected is None:
                    if vendor == "nvidia" and os.path.basename(path).startswith("nvidia"):
                        devices[path] = device
                    continue
                if not expected_vendor or detected == expected_vendor:
                    devices[path] = device

        ordered = [devices[key] for key in sorted(devices)]
        inventory.append(
            GpuInventory(
                id=gpu_id,
                vendor=vendor,
                model=_detect_model(vendor, spec, ordered),
                devices=ordered,
                online=bool(ordered),
                missing=missing if ordered else list(missing),
                node=node,
            )
        )
    return inventory


def remote_inventory(cfg: dict[str, Any], node: str, presence: list[dict[str, Any]]) -> list[GpuInventory]:
    """Synthesize per-node GPU entries from PCI presence on a remote node."""
    vendors = vendor_specs(cfg)
    out: list[GpuInventory] = []
    for vendor, spec in vendors.items():
        spec = spec or {}
        matching = [row for row in presence if row.get("vendor") == vendor]
        if not matching:
            continue
        paths = [str(path) for path in (spec.get("remote_candidates")
                                        or spec.get("candidates") or [])]
        model = str(matching[0].get("name") or f"{vendor.upper()} GPU")
        out.append(
            GpuInventory(
                id=str(spec.get("id") or f"{vendor}-gpu0"),
                vendor=vendor,
                model=model,
                devices=[],
                online=True,
                node=node,
                remote=True,
                candidate_paths=paths,
            )
        )
    return out


def inventory_for_node(cfg: dict[str, Any], pve: Any, node: str) -> list[GpuInventory]:
    """The GPUs of one node.

    An unreachable node propagates: an empty list would say "this node has no
    GPU", which is exactly the claim placement must not act on.  Callers that
    probe many nodes and want the reachable ones use :func:`inventory_all`,
    which reports what it could not reach.
    """
    if node == pve.local_node:
        return discover(cfg, node)
    return remote_inventory(cfg, node, pve.node_gpu_presence(node))


def inventory_all(cfg: dict[str, Any], pve: Any,
                  *, unreachable: list[str] | None = None) -> list[GpuInventory]:
    """The GPUs of every node in the cluster.

    A node whose PCI inventory cannot be read is appended to ``unreachable``
    (when the caller passes a list) instead of being reported as GPU-less: a
    node that answers "no GPU" because it could not be asked must never look
    like a placement candidate's hardware.  Without the list the failure
    propagates.
    """
    out: list[GpuInventory] = []
    for node in pve.node_names():
        try:
            out.extend(inventory_for_node(cfg, pve, node))
        except PveError:
            if unreachable is None:
                raise
            unreachable.append(node)
    return out


def resolve(cfg: dict[str, Any], pve: Any, reference: str) -> GpuInventory:
    """Resolve a GPU reference: id, lease id (node:id), or node/id."""
    matches: list[GpuInventory] = []
    needle = str(reference).strip()
    for gpu in inventory_all(cfg, pve):
        if needle in (gpu.id, gpu.lease_id, f"{gpu.node}/{gpu.id}"):
            matches.append(gpu)
    if not matches:
        known = ", ".join(gpu.lease_id for gpu in inventory_all(cfg, pve)) or "none"
        raise GpuError(f"unknown GPU {reference!r} (known: {known})")
    if len(matches) > 1:
        known = ", ".join(gpu.lease_id for gpu in matches)
        raise GpuError(
            f"GPU reference {reference!r} is ambiguous across nodes ({known});"
            " use node:id"
        )
    gpu = matches[0]
    if not gpu.online:
        raise GpuError(f"GPU {gpu.lease_id!r} is not online")
    return gpu


def for_node(cfg: dict[str, Any], pve: Any, node: str, reference: str | None = None) -> GpuInventory:
    """Pick a GPU on a specific node (first online if no reference)."""
    candidates = inventory_for_node(cfg, pve, node)
    if reference and reference not in {"auto", "*"}:
        for gpu in candidates:
            if reference in (gpu.id, gpu.lease_id, f"{gpu.node}/{gpu.id}"):
                if not gpu.online:
                    raise GpuError(f"GPU {gpu.lease_id!r} on {node} is not online")
                return gpu
        raise GpuError(
            f"node {node!r} has no GPU matching {reference!r}"
            f" (available: {', '.join(gpu.id for gpu in candidates) or 'none'})"
        )
    for gpu in candidates:
        if gpu.online:
            return gpu
    raise GpuError(f"node {node!r} has no online GPU")


def first_available(cfg: dict[str, Any], pve: Any) -> GpuInventory:
    for gpu in inventory_all(cfg, pve):
        if gpu.online:
            return gpu
    raise GpuError("no GPU device nodes found on any node")


# ---------------------------------------------------------------------------
# attachment planning
# ---------------------------------------------------------------------------

def assert_allowlist_safe(lines: list[str]) -> None:
    """Reject wildcard device allows.  This is a hard security invariant."""
    for line in lines:
        if not _ALLOW_LINE_RE.match(line):
            raise GpuError(
                f"refusing to emit unsafe device allowlist line: {line!r}"
                " (wildcards such as 'a' or '*:*' are never allowed)"
            )


def plan_attach(gpu: GpuInventory, cfg: dict[str, Any], start_index: int = 0) -> dict[str, Any]:
    """Build the attach plan for one GPU.

    Local GPUs yield mount entries plus a precise per-device cgroup allowlist.
    Remote GPUs yield path-only ``--devN`` options (PVE resolves majors/minors on
    the owning node at container start) and a warning explaining that the
    allowlist is resolved there.
    """
    mode = device_mode(cfg)
    mount_entries: list[str] = []
    allow_lines: list[str] = []
    pct_devs: list[tuple[str, str]] = []
    warnings: list[str] = []
    resolved_on_node = False

    if gpu.remote:
        resolved_on_node = True
        warnings.append(
            f"GPU {gpu.lease_id} is on remote node {gpu.node}: device major/minor"
            " and the exact cgroup2 allowlist are resolved by that node at"
            " container start (path-only --devN)."
        )
        for offset, path in enumerate(gpu.candidate_paths):
            pct_devs.append(
                (f"--dev{start_index + offset}", f"path={path},mode={mode}")
            )
        return {
            "gpu_id": gpu.id,
            "lease_id": gpu.lease_id,
            "node": gpu.node,
            "vendor": gpu.vendor,
            "model": gpu.model,
            "mount_entries": mount_entries,
            "allow_lines": allow_lines,
            "systemd_style": [],
            "pct_devs": pct_devs,
            "warnings": warnings,
            "resolved_on_node": resolved_on_node,
        }

    if not gpu.devices:
        raise GpuError(f"GPU {gpu.lease_id!r} has no usable device nodes")

    for offset, device in enumerate(gpu.devices):
        inner = device.path.lstrip("/")
        mount_entries.append(f"{device.path} {inner} none bind,optional=0,create=file")
        allow_lines.append(f"{device.kind} {device.major}:{device.minor} rwm")
        pct_devs.append(
            (f"--dev{start_index + offset}", f"path={device.path},mode={device.mode}")
        )
        if device.mode not in {"0400", "0444", "0660", "0666"}:
            warnings.append(f"{device.path}: unusual container mode {device.mode}")

    assert_allowlist_safe(allow_lines)
    return {
        "gpu_id": gpu.id,
        "lease_id": gpu.lease_id,
        "node": gpu.node,
        "vendor": gpu.vendor,
        "model": gpu.model,
        "mount_entries": mount_entries,
        "allow_lines": allow_lines,
        "systemd_style": ["lxc.cgroup2.devices.allow: " + line for line in allow_lines],
        "pct_devs": pct_devs,
        "warnings": warnings,
        "resolved_on_node": resolved_on_node,
    }


_DEV_KEY_RE = re.compile(r"^dev(\d+)$")


def dev_entries(conf: dict[str, Any]) -> dict[int, str]:
    """``devN`` passthrough entries of a container config: index -> device path."""
    out: dict[int, str] = {}
    for key, value in conf.items():
        match = _DEV_KEY_RE.match(str(key))
        if not match:
            continue
        text = str(value[0] if isinstance(value, list) else value)
        path = ""
        for part in text.split(","):
            part = part.strip()
            if part.startswith("path="):
                path = part[len("path="):]
            elif "=" not in part and part.startswith("/"):
                path = part
        out[int(match.group(1))] = path
    return out


def next_dev_index(conf: dict[str, Any]) -> int:
    """First ``devN`` index above every one in use (so a block stays contiguous)."""
    used = dev_entries(conf)
    return (max(used) + 1) if used else 0


def is_gpu_device_path(cfg: dict[str, Any], path: str,
                       gpu: GpuInventory | None = None) -> bool:
    """Is ``path`` a GPU device node mvm passes through?

    True for the paths of ``gpu`` (when known) and for anything matching a
    configured vendor's ``candidates`` / ``globs``, so a GPU that is offline or
    gone can still be detached.  Other passthrough devices (``/dev/fuse``,
    ``/dev/net/tun``, ...) never match and are left alone.
    """
    from fnmatch import fnmatch

    if not path:
        return False
    if gpu is not None:
        known = {device.path for device in gpu.devices} | set(gpu.candidate_paths)
        if path in known:
            return True
    for spec in vendor_specs(cfg).values():
        spec = spec or {}
        for pattern in list(spec.get("candidates") or []) + list(spec.get("globs") or []):
            if path == str(pattern) or fnmatch(path, str(pattern)):
                return True
    return False


def lease_mode(cfg: dict[str, Any], requested: str | None = None) -> str:
    """Resolve the lease mode: explicit request, else ``gpu.mode`` from config.

    ``shared`` is refused when the operator turned it off with
    ``gpu.allow_shared: false``.
    """
    gpu_cfg = cfg.get("gpu") or {}
    default = str(gpu_cfg.get("mode", "exclusive")).strip().lower() or "exclusive"
    if default not in {"exclusive", "shared"}:
        raise ConfigError(
            f"gpu.mode must be 'exclusive' or 'shared', got {default!r}"
        )
    mode = (str(requested).strip().lower() if requested else "") or default
    if mode not in {"exclusive", "shared"}:
        raise ConfigError(f"unknown GPU lease mode {requested!r} (use exclusive or shared)")
    if mode == "shared" and not bool(gpu_cfg.get("allow_shared", True)):
        raise ConfigError(
            "gpu.allow_shared is false: this node only hands GPUs out exclusively"
        )
    return mode


def describe(cfg: dict[str, Any], pve: Any,
             leases: dict[str, list[dict[str, Any]]] | None = None,
             owners: dict[tuple[str, int], str] | None = None,
             measure: bool = True) -> list[dict[str, Any]]:
    """All GPUs across all nodes annotated with their lease holders.

    ``owners`` maps ``(node, vmid)`` to an mvm instance name, so measured
    per-process memory can be attributed to instances.  ``measure=False``
    skips the live usage probe (``nvidia-smi`` / fdinfo scan).
    """
    leases = leases or {}
    owners = owners or {}
    default_mode = lease_mode(cfg)
    out: list[dict[str, Any]] = []
    for gpu in inventory_all(cfg, pve):
        entry = gpu.as_dict()
        holders = [dict(row) for row in leases.get(gpu.lease_id) or []]
        exclusive = next((row for row in holders
                          if str(row.get("mode")) == "exclusive"), None)
        entry["leases"] = holders
        # `lease` stays the single exclusive holder for older clients.
        entry["lease"] = exclusive
        entry["mode"] = (exclusive or (holders[0] if holders else {})).get(
            "mode", default_mode)
        if not holders:
            entry["available"] = gpu.online
        elif exclusive is not None:
            entry["available"] = False
        else:
            # Only shared holders: another shared pod may join, an exclusive one
            # may not.
            entry["available"] = gpu.online and default_mode == "shared"
        entry.update(memory_summary(cfg, gpu, holders, owners, measure=measure))
        out.append(entry)
    return out


def memory_summary(cfg: dict[str, Any], gpu: GpuInventory,
                   holders: list[dict[str, Any]],
                   owners: dict[tuple[str, int], str],
                   measure: bool = True) -> dict[str, Any]:
    """VRAM capacity, reservations and measured use for one GPU.

    ``holders`` (lease rows) are annotated in place with ``used_mb`` and a
    ``status``: ``ok``, ``over`` (using more than reserved), ``unreserved``
    (shared without a reservation) or ``exclusive``.
    """
    measured = usage(cfg, gpu) if measure else None
    capacity_mb, capacity_source = capacity(cfg, gpu, measured)
    by_instance: dict[str, int] = {}
    unattributed = 0
    host = 0
    for proc in (measured or {}).get("processes") or []:
        vmid = proc.get("vmid")
        used = int(proc.get("used_mb") or 0)
        if vmid is None:
            host += used
            continue
        name = owners.get((gpu.node, int(vmid)))
        if name is None:
            unattributed += used
            continue
        by_instance[name] = by_instance.get(name, 0) + used
    # Per-instance numbers only mean something when every process could be
    # read; otherwise "no processes seen" is not "uses nothing".
    attributable = bool(measured and measured.get("per_process")
                        and not measured.get("error"))
    reserved = 0
    for row in holders:
        mem_mb = int(row.get("mem_mb") or 0)
        used = by_instance.get(str(row.get("instance")), 0) if attributable else None
        row["mem_mb"] = mem_mb
        row["used_mb"] = used
        if str(row.get("mode")) == "exclusive":
            row["status"] = "exclusive"
        elif mem_mb <= 0:
            row["status"] = "unreserved"
        elif used is not None and used > mem_mb:
            row["status"] = "over"
        else:
            row["status"] = "ok"
        if str(row.get("mode")) == "shared":
            reserved += mem_mb
    # Containers that use the GPU without holding a lease (e.g. a stale one,
    # or a guest mvm does not own) are listed so the numbers add up.
    leased = {str(row.get("instance")) for row in holders}
    exclusive = any(str(row.get("mode")) == "exclusive" for row in holders)
    others = [{"instance": name, "used_mb": used}
              for name, used in sorted(by_instance.items()) if name not in leased]
    memory: dict[str, Any] = {
        "capacity_mb": capacity_mb,
        "capacity_source": capacity_source,
        "reserved_mb": reserved,
        # An exclusive holder takes the whole GPU: nothing is left to reserve
        # until it stops, whatever the shared reservations add up to.
        "reservable_mb": (0 if exclusive else max(capacity_mb - reserved, 0)
                          if capacity_mb is not None else None),
        "usage": None,
    }
    if measured is not None:
        memory["usage"] = {
            "source": measured.get("source"),
            "error": measured.get("error"),
            "total_mb": measured.get("total_mb"),
            "used_mb": measured.get("used_mb"),
            "util_pct": measured.get("util_pct"),
            "per_process": attributable,
            "by_instance": by_instance,
            "unleased": others,
            "unmanaged_mb": unattributed,
            "host_mb": host,
        }
    return memory


# ---------------------------------------------------------------------------
# memory: reservation sizes, capacity and live usage
# ---------------------------------------------------------------------------

_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?$", re.I)
_MEM_FACTOR = {"k": 1 / 1024, "": 1, "m": 1, "g": 1024, "t": 1024 * 1024}


def parse_mem(value: Any, what: str = "GPU memory") -> int:
    """Parse a VRAM size into MiB.

    ``6G``, ``6GiB``, ``1536M`` and ``6144`` (a bare number is MiB) are all
    accepted; ``None``, ``""``, ``0`` and ``none`` mean "no reservation".
    """
    if value is None or isinstance(value, bool):
        if value is True:
            raise ConfigError(f"{what} must be a size such as 6G, not a boolean")
        return 0
    if isinstance(value, (int, float)):
        if value < 0:
            raise ConfigError(f"{what} cannot be negative")
        return int(-(-value // 1))
    text = str(value).strip()
    if not text or text.lower() in {"none", "0"}:
        return 0
    match = _MEM_RE.match(text)
    if not match:
        raise ConfigError(f"{what} {value!r} is not a size (use e.g. 6G or 1536M)")
    number = float(match.group(1)) * _MEM_FACTOR[match.group(2).lower()]
    return int(-(-number // 1))  # round partial MiB up


def format_mem(mb: int | None) -> str:
    """Render MiB compactly: ``6G``, ``1.5G``, ``512M``; ``-`` for unknown."""
    if mb is None:
        return "-"
    mb = int(mb)
    if mb == 0:
        return "0"
    if mb < 1024:
        return f"{mb}M"
    gib = mb / 1024
    return f"{gib:.0f}G" if gib >= 100 or abs(gib - round(gib)) < 0.05 else f"{gib:.1f}G"


def reservation_policy(cfg: dict[str, Any]) -> bool:
    """``gpu.require_reservation``: must a shared lease name its VRAM?"""
    return bool((cfg.get("gpu") or {}).get("require_reservation", False))


_CGROUP_VMID_RE = re.compile(r"/lxc(?:\.payload)?[./](\d+)(?:/|$)")


def vmid_of_pid(pid: int | str, proc_root: str = "/proc") -> int | None:
    """The container a host PID runs in, from its cgroup (``/lxc/<vmid>/``)."""
    try:
        with open(f"{proc_root}/{pid}/cgroup", "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    for line in text.splitlines():
        match = _CGROUP_VMID_RE.search(line.rsplit(":", 1)[-1])
        if match:
            return int(match.group(1))
    return None


def _int_or_none(value: str) -> int | None:
    value = value.strip()
    try:
        return int(float(value))
    except ValueError:
        return None


def parse_nvidia_gpus(text: str) -> list[dict[str, Any]]:
    """Parse ``--query-gpu=uuid,memory.total,memory.used,utilization.gpu``."""
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4 or not parts[0]:
            continue
        rows.append({
            "uuid": parts[0],
            "total_mb": _int_or_none(parts[1]),
            "used_mb": _int_or_none(parts[2]),
            "util_pct": _int_or_none(parts[3]),
        })
    return rows


def nvidia_minor_uuids(proc_root: str = "/proc") -> dict[int, str]:
    """``Device Minor`` -> ``GPU UUID`` from the driver's per-board info files."""
    out: dict[int, str] = {}
    for path in sorted(globmod.glob(f"{proc_root}/driver/nvidia/gpus/*/information")):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        minor = re.search(r"^Device Minor:\s*(\d+)", text, re.M)
        uuid = re.search(r"^GPU UUID:\s*(\S+)", text, re.M)
        if minor and uuid:
            out[int(minor.group(1))] = uuid.group(1)
    return out


def parse_nvidia_apps(text: str) -> list[dict[str, Any]]:
    """Parse ``--query-compute-apps=pid,gpu_uuid,used_memory``."""
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        pid = _int_or_none(parts[0])
        if pid is None:
            continue
        rows.append({"pid": pid, "uuid": parts[1], "used_mb": _int_or_none(parts[2]) or 0})
    return rows


def _run(argv: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              check=True)
    except FileNotFoundError as exc:
        raise GpuError(f"{argv[0]} not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise GpuError(f"{argv[0]} timed out after {timeout:g}s") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip().splitlines()
        raise GpuError(f"{argv[0]} failed: {detail[0] if detail else exc.returncode}") from exc
    return proc.stdout


def _usage_settings(cfg: dict[str, Any]) -> tuple[bool, float]:
    gpu_cfg = cfg.get("gpu") or {}
    return bool(gpu_cfg.get("usage", True)), float(gpu_cfg.get("usage_timeout", 5))


def _nvidia_usage(gpu: GpuInventory, spec: dict[str, Any], timeout: float,
                  runner: Any, proc_root: str) -> dict[str, Any]:
    """Board memory plus per-process compute memory from ``nvidia-smi``.

    Only compute (CUDA) processes are listed per process by the driver;
    graphics-only clients count in the board total but not per instance.
    """
    smi = str(spec.get("smi") or "nvidia-smi")
    gpus = parse_nvidia_gpus(runner(
        [smi, "--query-gpu=uuid,memory.total,memory.used,utilization.gpu",
         "--format=csv,noheader,nounits"], timeout))
    # The inventory entry owns /dev/nvidiaN: only those boards count.  The
    # driver maps each device minor to a board UUID; without that map (an
    # unusual /proc) every board is attributed to this entry.
    minors = {device.minor for device in gpu.devices
              if re.fullmatch(r"/dev/nvidia\d+", device.path)}
    by_minor = nvidia_minor_uuids(proc_root)
    wanted = {by_minor[minor] for minor in minors if minor in by_minor}
    boards = [row for row in gpus if not wanted or row["uuid"] in wanted]
    if not boards:
        raise GpuError("nvidia-smi reports no board for this GPU's device nodes")
    uuids = {row["uuid"] for row in boards}
    apps = parse_nvidia_apps(runner(
        [smi, "--query-compute-apps=pid,gpu_uuid,used_memory",
         "--format=csv,noheader,nounits"], timeout))
    processes = [
        {"pid": app["pid"], "vmid": vmid_of_pid(app["pid"], proc_root),
         "used_mb": app["used_mb"]}
        for app in apps if app["uuid"] in uuids
    ]
    utils = [row["util_pct"] for row in boards if row["util_pct"] is not None]
    return {
        "source": "nvidia-smi",
        "total_mb": sum(row["total_mb"] or 0 for row in boards) or None,
        "used_mb": sum(row["used_mb"] or 0 for row in boards),
        "util_pct": max(utils) if utils else None,
        "processes": processes,
        "per_process": True,
    }


_FDINFO_MEM_RE = re.compile(
    r"^drm-(?:total|memory)-(vram|gtt):\s*(\d+)\s*([KMG]i?B)?\s*$", re.M)
_FDINFO_UNIT = {None: 1 / (1024 * 1024), "KiB": 1 / 1024, "KB": 1 / 1024,
                "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}


def parse_drm_fdinfo(text: str) -> dict[str, Any] | None:
    """Parse one DRM fdinfo file: pdev, client id and per-region MiB."""
    pdev = re.search(r"^drm-pdev:\s*(\S+)", text, re.M)
    client = re.search(r"^drm-client-id:\s*(\d+)", text, re.M)
    if not pdev or not client:
        return None
    regions: dict[str, float] = {}
    for match in _FDINFO_MEM_RE.finditer(text):
        # drm-total-* (newer kernels) and drm-memory-* (older) describe the
        # same thing; keep the larger if a kernel prints both.
        mib = int(match.group(2)) * _FDINFO_UNIT[match.group(3)]
        regions[match.group(1)] = max(regions.get(match.group(1), 0), mib)
    return {"pdev": pdev.group(1), "client": int(client.group(1)), "regions": regions}


def _amd_pci_addresses(gpu: GpuInventory, sysfs_root: str) -> list[str]:
    out: list[str] = []
    for device in gpu.devices:
        name = os.path.basename(device.path)
        if not (name.startswith("card") or name.startswith("renderD")):
            continue
        real = os.path.realpath(f"{sysfs_root}/class/drm/{name}/device")
        address = os.path.basename(real)
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", address) \
                and address not in out:
            out.append(address)
    return out


def _read_int(path: str) -> int | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def _amd_usage(gpu: GpuInventory, spec: dict[str, Any], proc_root: str,
               sysfs_root: str) -> dict[str, Any]:
    addresses = _amd_pci_addresses(gpu, sysfs_root)
    if not addresses:
        raise GpuError("no amdgpu PCI device found for this GPU's device nodes")
    # `unified` (an APU: the GPU allocates system RAM through GTT) counts GTT
    # as GPU memory; `vram` counts the dedicated pool only.
    unified = str(spec.get("memory") or "vram").strip().lower() == "unified"
    regions = ("vram", "gtt") if unified else ("vram",)
    total = used = 0
    busy: list[int] = []
    for address in addresses:
        base = f"{sysfs_root}/bus/pci/devices/{address}"
        for region in regions:
            total += (_read_int(f"{base}/mem_info_{region}_total") or 0)
            used += (_read_int(f"{base}/mem_info_{region}_used") or 0)
        value = _read_int(f"{base}/gpu_busy_percent")
        if value is not None:
            busy.append(value)

    # Per-process figures: only container processes matter (the rest is the
    # host), so the cgroup check runs before the fd scan.
    seen: set[tuple[str, int]] = set()
    per_pid: dict[int, dict[str, Any]] = {}
    # Another user's fdinfo needs root; without it the per-process figures
    # are unknown rather than zero.
    complete = True
    try:
        pids = [entry for entry in os.listdir(proc_root) if entry.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        vmid = vmid_of_pid(pid, proc_root)
        if vmid is None:
            continue
        fdinfo_dir = f"{proc_root}/{pid}/fdinfo"
        try:
            fds = os.listdir(fdinfo_dir)
        except PermissionError:
            complete = False
            continue
        except OSError:
            continue
        for fd in fds:
            try:
                with open(f"{fdinfo_dir}/{fd}", "r", encoding="utf-8",
                          errors="replace") as fh:
                    text = fh.read()
            except PermissionError:
                complete = False
                break
            except OSError:
                continue
            if "drm-client-id" not in text:
                continue
            info = parse_drm_fdinfo(text)
            if not info or info["pdev"] not in addresses:
                continue
            key = (info["pdev"], info["client"])
            if key in seen:  # one client shared by several fds/processes
                continue
            seen.add(key)
            mib = sum(info["regions"].get(region, 0) for region in regions)
            row = per_pid.setdefault(int(pid), {"pid": int(pid), "vmid": vmid,
                                                "used_mb": 0.0})
            row["used_mb"] += mib
    processes = [
        {**row, "used_mb": int(round(row["used_mb"]))}
        for row in per_pid.values() if row["used_mb"] >= 1
    ]
    mib = 1024 * 1024
    return {
        "source": "amdgpu sysfs" + (" (vram+gtt)" if unified else ""),
        "total_mb": total // mib or None,
        "used_mb": used // mib,
        "util_pct": max(busy) if busy else None,
        "processes": processes,
        "per_process": complete,
    }


def usage(cfg: dict[str, Any], gpu: GpuInventory, *, runner: Any = None,
          proc_root: str = "/proc", sysfs_root: str = "/sys") -> dict[str, Any] | None:
    """Measure one GPU's memory now.  ``None`` when it cannot be measured here.

    Never raises: a missing tool or an odd driver becomes ``error`` in the
    result, because usage is advisory and must not break ``gpu list``.
    """
    enabled, timeout = _usage_settings(cfg)
    if not enabled or gpu.remote or not gpu.online:
        return None
    spec = (vendor_specs(cfg).get(gpu.vendor) or {})
    try:
        if gpu.vendor == "nvidia":
            return _nvidia_usage(gpu, spec, timeout, runner or _run, proc_root)
        if gpu.vendor == "amd":
            return _amd_usage(gpu, spec, proc_root, sysfs_root)
    except GpuError as exc:
        return {"source": gpu.vendor, "error": str(exc), "total_mb": None,
                "used_mb": None, "util_pct": None, "processes": [],
                "per_process": False}
    return None


def capacity(cfg: dict[str, Any], gpu: GpuInventory,
             measured: dict[str, Any] | None = None) -> tuple[int | None, str]:
    """The VRAM reservations may add up to, and where the number came from.

    ``gpu.vendors.<vendor>.vram`` in the config wins (it is also the only
    source for a GPU on another node); otherwise the measured total is used.
    """
    spec = vendor_specs(cfg).get(gpu.vendor) or {}
    configured = parse_mem(spec.get("vram"), f"gpu.vendors.{gpu.vendor}.vram")
    if configured:
        return configured, "config"
    if measured is None:
        measured = usage(cfg, gpu)
    total = (measured or {}).get("total_mb")
    if total:
        return int(total), "detected"
    return None, "unknown"


def check_reservation(gpu_id: str, holders: list[dict[str, Any]], instance: str,
                      mode: str, mem_mb: int, capacity_mb: int | None,
                      require: bool = False) -> None:
    """Refuse a lease whose reservation does not fit next to the other holders."""
    if mode != "shared":
        return
    if require and mem_mb <= 0:
        raise GpuError(
            f"GPU {gpu_id}: gpu.require_reservation is on, so a shared lease"
            " must reserve VRAM (pass --gpu-mem, e.g. --gpu-mem 6G)"
        )
    if mem_mb <= 0 or capacity_mb is None:
        return
    others = [row for row in holders if str(row.get("instance")) != str(instance)]
    reserved = sum(int(row.get("mem_mb") or 0) for row in others)
    if reserved + mem_mb > capacity_mb:
        detail = ", ".join(
            f"{row['instance']}={format_mem(int(row.get('mem_mb') or 0))}"
            for row in others if int(row.get("mem_mb") or 0)
        ) or "none"
        raise GpuError(
            f"GPU {gpu_id} has {format_mem(capacity_mb)} of VRAM and"
            f" {format_mem(reserved)} is already reserved ({detail}); asking for"
            f" {format_mem(mem_mb)} would overcommit it (free:"
            f" {format_mem(max(capacity_mb - reserved, 0))})"
        )


def lease_validator(cfg: dict[str, Any], pve: Any, gpu_id: str, instance: str,
                    mode: str, mem_mb: int, capacity_mb: Any = False) -> Any:
    """The reservation check ``Database.acquire_lease`` runs atomically.

    The capacity is looked up here, before the lease transaction, so the
    database is never locked while ``nvidia-smi`` runs.  ``capacity_mb=False``
    means "look it up" (only needed for a shared lease).
    """
    if capacity_mb is False:
        capacity_mb = None
        if mode == "shared":
            try:
                capacity_mb = capacity(cfg, resolve(cfg, pve, gpu_id))[0]
            except (GpuError, ConfigError, RuntimeError):
                # Unknown size: the reservation is recorded but not checked.
                capacity_mb = None
    require = reservation_policy(cfg)

    def validate(holders: list[dict[str, Any]]) -> None:
        check_reservation(gpu_id, holders, instance, mode, int(mem_mb or 0),
                          capacity_mb, require)
    return validate

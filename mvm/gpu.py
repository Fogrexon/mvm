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
"""

from __future__ import annotations

import glob as globmod
import os
import re
import stat
from dataclasses import dataclass, field
from typing import Any

from .config import ConfigError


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
    if node == pve.local_node:
        return discover(cfg, node)
    try:
        presence = pve.node_gpu_presence(node)
    except Exception:  # noqa: BLE001 - a node may be unreachable
        return []
    return remote_inventory(cfg, node, presence)


def inventory_all(cfg: dict[str, Any], pve: Any) -> list[GpuInventory]:
    out: list[GpuInventory] = []
    for node in pve.node_names():
        out.extend(inventory_for_node(cfg, pve, node))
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
             leases: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """All GPUs across all nodes annotated with their lease holders."""
    leases = leases or {}
    default_mode = lease_mode(cfg)
    out: list[dict[str, Any]] = []
    for gpu in inventory_all(cfg, pve):
        entry = gpu.as_dict()
        holders = leases.get(gpu.lease_id) or []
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
        out.append(entry)
    return out

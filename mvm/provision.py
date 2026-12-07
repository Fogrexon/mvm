"""Instance lifecycle orchestration and placement.

``create`` builds a complete plan first (placement, vmid allocation, create argv,
GPU attach plan, volume mounts) and only then executes it.  ``--dry-run`` prints
that plan without touching Proxmox or the database.

Placement picks a node from the cluster pool: every node reported by
``pvesh get /nodes`` (or the explicit ``nodes:`` list) is a candidate.  A node is
eligible when it is online, has enough CPU/memory, the configured rootfs and
template storages, enough disk, and -- when a GPU is requested -- a GPU.  The
winner is the node with the most proportional free capacity.

All lifecycle actions are routed to the node recorded on the instance.  On the
local node ``pct`` is used; on remote nodes the cluster API is used (see
``pve.py``).  ``exec``/``enter`` need ``pct`` and therefore only work on the
local node; for a remote guest mvm refuses with an explicit error instead of
pretending.

Ownership safety: mvm may only destroy guests recorded in its own database, and
it re-checks the live hostname before doing so.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Any, Sequence

from . import __version__
from . import agent as agent_mod

from . import gpu as gpu_mod
from .config import (
    ConfigError,
    configured_nodes,
    instance_name,
    is_managed_name,
    placement_settings,
    template_volid,
    volumes_settings,
    ip_pool_settings,
)
from .db import Database, DbError
from .profiles import get_profile, load_profiles
from .pve import PCT, PVESH, Pve, PveError, shell_join
from .volumes import VolumeError, Volumes, validate_mount_path

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,37}$")
MIB = 1024 * 1024
GIB = 1024 * MIB


class ProvisionError(RuntimeError):
    pass


def validate_instance_name(name: str) -> str:
    if not _NAME_RE.match(name or ""):
        raise ProvisionError(
            f"invalid instance name {name!r}: lowercase letters, digits and '-' only,"
            " max 38 chars, must start with a letter or digit"
        )
    return name


def _bare_ip(value: str | None) -> str:
    """``192.0.2.5/24`` -> ``192.0.2.5``; DHCP/manual/empty stay as-is."""
    text = str(value or "").strip()
    if not text or text in {"dhcp", "manual"}:
        return ""
    return text.split("/", 1)[0]


def _network_opts(cfg: dict[str, Any], ip: str | None) -> tuple[str, list[tuple[str, str]]]:
    net = cfg.get("network") or {}
    bridge = str(net.get("bridge", "vmbr0"))
    firewall = int(net.get("firewall", 0))
    ip_spec = (ip or str(net.get("default_ip") or "dhcp")).strip()
    extra: list[tuple[str, str]] = []

    if ip_spec in {"dhcp", "manual"}:
        ip_value = ip_spec
    else:
        if "/" not in ip_spec:
            raise ProvisionError(f"invalid --ip {ip_spec!r}: expected CIDR such as 10.0.0.5/24")
        ip_value = ip_spec
    nameserver = str(net.get("nameserver") or "")
    if nameserver:
        extra.append(("--nameserver", nameserver))
    parts = [
        "name=eth0",
        f"bridge={bridge}",
        f"ip={ip_value}",
        f"firewall={firewall}",
        "type=veth",
    ]
    if ip_value not in {"dhcp", "manual"} and str(net.get("gateway") or ""):
        parts.append(f"gw={net['gateway']}")
    return ",".join(parts), extra


def _start_argv(node: str, vmid: int, pve: Pve) -> list[str]:
    if pve.is_local(node):
        return [PCT, "start", str(int(vmid))]
    return [PVESH, "create", f"/nodes/{node}/lxc/{int(vmid)}/status/start"]


def _stop_argv(node: str, vmid: int, pve: Pve) -> list[str]:
    if pve.is_local(node):
        return [PCT, "stop", str(int(vmid))]
    return [PVESH, "create", f"/nodes/{node}/lxc/{int(vmid)}/status/stop"]


def _destroy_argv(node: str, vmid: int, pve: Pve, *, purge: bool = False) -> list[str]:
    if pve.is_local(node):
        argv = [PCT, "destroy", str(int(vmid)), "--force"]
        if purge:
            argv.append("--purge")
        return argv
    argv = [PVESH, "delete", f"/nodes/{node}/lxc/{int(vmid)}", "--force", "1"]
    if purge:
        argv.extend(["--purge", "1"])
    return argv


def _create_argv(node: str, vmid: int, template: str,
                 options: Sequence[tuple[str, str]], pve: Pve) -> list[str]:
    if pve.is_local(node):
        argv = [PCT, "create", str(int(vmid)), template]
        for key, value in options:
            argv.extend([key, value])
        return argv
    argv = [PVESH, "create", f"/nodes/{node}/lxc",
            "--vmid", str(int(vmid)), "--ostemplate", template]
    for key, value in options:
        argv.extend([key, value])
    return argv


@dataclass
class NodeCandidate:
    node: str
    status: str
    score: float
    cpu_free_ratio: float
    mem_free_ratio: float
    disk_free_ratio: float
    storage: dict[str, Any] | None
    gpus: list[Any] = field(default_factory=list)
    guests: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "status": self.status,
            "score": round(self.score, 4),
            "cpu_free_ratio": round(self.cpu_free_ratio, 4),
            "mem_free_ratio": round(self.mem_free_ratio, 4),
            "disk_free_ratio": round(self.disk_free_ratio, 4),
            "guests": self.guests,
            "gpus": [
                {"id": gpu.id, "lease_id": gpu.lease_id, "vendor": gpu.vendor,
                 "model": gpu.model}
                for gpu in self.gpus
            ],
            "storage": (self.storage or {}).get("storage"),
            "storage_avail_bytes": (self.storage or {}).get("avail"),
        }


class Provisioner:
    def __init__(self, cfg: dict[str, Any], db: Database, pve: Pve | None = None):
        self.cfg = cfg
        self.db = db
        self.pve = pve or Pve()
        self.volumes = Volumes(cfg, db, self.pve)
        self._migrated = False
        self._migrate_state()

    # -- state migration ----------------------------------------------
    def default_node(self) -> str:
        configured = configured_nodes(self.cfg)
        if configured:
            if self.pve.local_node in configured:
                return self.pve.local_node
            return configured[0]
        return self.pve.local_node

    def _migrate_state(self) -> None:
        """Backfill the node column and normalise GPU lease ids, once.

        A migration that cannot run is an error: the rows keep a node nobody
        chose, and every later read would quietly use that wrong node.  There is
        no "read-only use" that is served well by guessing.
        """
        if self._migrated:
            return
        default = self.default_node()
        if self.db.count_unnoded_rows():
            self.db.backfill_instance_nodes(default)
            self.db.backfill_volume_nodes(default)
        self.db.migrate_gpu_lease_ids(default)
        self._migrated = True

    # -- discovery / placement ----------------------------------------
    def nodes_overview(self) -> dict[str, Any]:
        configured = configured_nodes(self.cfg)
        nodes = self.pve.nodes()
        guests = self.pve.cluster_guests()
        guest_counts: dict[str, int] = {}
        for guest in guests:
            guest_counts[guest["node"]] = guest_counts.get(guest["node"], 0) + 1
        rootfs_storage = str(self.cfg["storage"]["rootfs"])
        # A node whose GPU inventory cannot be read is reported as such rather
        # than shown with no GPUs: "unknown" must not read as "none".
        gpu_unreachable: list[str] = []
        gpus = gpu_mod.inventory_all(self.cfg, self.pve,
                                     unreachable=gpu_unreachable)
        gpus_by_node: dict[str, list[Any]] = {}
        for gpu in gpus:
            gpus_by_node.setdefault(gpu.node, []).append(gpu)
        overview = []
        for row in nodes:
            node = row["node"]
            storage = self.pve.storage_for(node, rootfs_storage)
            node_gpus = gpus_by_node.get(node, [])
            overview.append(
                {
                    **row,
                    "configured": configured is None or node in configured,
                    "placement": (
                        row["status"] == "online"
                        and (configured is None or node in configured)
                    ),
                    "guests": guest_counts.get(node, 0),
                    "rootfs_storage": {
                        "storage": rootfs_storage,
                        "active": bool(storage and storage.get("active")),
                        "avail": int((storage or {}).get("avail") or 0),
                        "total": int((storage or {}).get("total") or 0),
                    },
                    "gpus": [
                        {
                            "id": gpu.id,
                            "lease_id": gpu.lease_id,
                            "vendor": gpu.vendor,
                            "model": gpu.model,
                            "online": gpu.online,
                            "remote": gpu.remote,
                            "detachable": True,
                            "device_count": len(gpu.devices),
                        }
                        for gpu in node_gpus
                    ],
                    "gpu_inventory": (
                        "unreachable" if node in gpu_unreachable else "ok"
                    ),
                    "storages": self.pve.node_storage(node),
                }
            )
        return {
            "local_node": self.pve.local_node,
            "nodes_spec": self.cfg.get("nodes", "auto"),
            "configured_nodes": configured,
            "nodes": overview,
        }

    def _gpu_matches(self, gpu: Any, reference: str | None) -> bool:
        if not reference or reference in {"auto", "*"}:
            return True
        return reference in (
            gpu.id, gpu.lease_id, f"{gpu.node}/{gpu.id}", f"{gpu.node}:{gpu.id}"
        )

    def place(
        self,
        *,
        cores: int,
        memory_mb: int,
        disk_gb: int,
        gpu_reference: str | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        settings = placement_settings(self.cfg)
        configured = configured_nodes(self.cfg)
        nodes = self.pve.nodes()
        if not nodes:
            raise ProvisionError("no Proxmox nodes discovered (is pvesh working?)")
        by_name = {row["node"]: row for row in nodes}
        if configured:
            unknown = [name for name in configured if name not in by_name]
            if unknown and len(unknown) == len(configured):
                raise ProvisionError(
                    f"configured nodes {configured} are not present in the cluster"
                    f" (discovered: {sorted(by_name)})"
                )
        storage_id = str(self.cfg["storage"]["rootfs"])
        templates_storage = str(self.cfg["storage"]["templates"])
        volid = template_volid(self.cfg, template or None)
        guests = self.pve.cluster_guests()
        guest_counts: dict[str, int] = {}
        for guest in guests:
            guest_counts[guest["node"]] = guest_counts.get(guest["node"], 0) + 1
        gpu_required = gpu_reference is not None
        gpus: list[Any] = []
        gpu_unreachable: list[str] = []
        if gpu_required:
            gpus = gpu_mod.inventory_all(self.cfg, self.pve,
                                         unreachable=gpu_unreachable)

        candidates: list[NodeCandidate] = []
        excluded: list[dict[str, Any]] = []
        for row in nodes:
            node = row["node"]
            if configured is not None and node not in configured:
                continue
            reasons: list[str] = []
            if row["status"] != "online":
                reasons.append(f"node is {row['status']}")
            maxcpu = int(row["maxcpu"] or 0)
            if maxcpu and cores > maxcpu:
                reasons.append(f"requests {cores} cores but node has {maxcpu}")
            maxmem = int(row["maxmem"] or 0)
            free_mem = max(maxmem - int(row["mem"] or 0), 0)
            if memory_mb + settings["reserve_mem_mb"] > free_mem // MIB:
                reasons.append(
                    f"insufficient memory: wants {memory_mb} MiB +"
                    f" {settings['reserve_mem_mb']} MiB reserve,"
                    f" {free_mem // MIB} MiB free"
                )
            storage = self.pve.storage_for(node, storage_id)
            if not storage:
                reasons.append(f"storage {storage_id!r} is not available on node")
            else:
                if not storage.get("active", True) or not storage.get("enabled", True):
                    reasons.append(f"storage {storage_id!r} is not active/enabled")
                content = str(storage.get("content") or "")
                if content and not (
                    "rootdir" in content or "images" in content
                ):
                    reasons.append(
                        f"storage {storage_id!r} does not accept container rootfs"
                    )
                avail_gb = int(storage.get("avail") or 0) // GIB
                if disk_gb + settings["reserve_disk_gb"] > avail_gb:
                    reasons.append(
                        f"insufficient disk: wants {disk_gb} GiB +"
                        f" {settings['reserve_disk_gb']} GiB reserve, {avail_gb} GiB free"
                    )
            template_storage = self.pve.storage_for(node, templates_storage)
            if not template_storage:
                reasons.append(f"template storage {templates_storage!r} not on node")
            elif not self.pve.template_exists(volid, node):
                reasons.append(f"template {volid!r} is not available on node")
            node_gpus = [
                gpu for gpu in gpus
                if gpu.node == node and gpu.online and self._gpu_matches(gpu, gpu_reference)
            ]
            if gpu_required and node in gpu_unreachable:
                # Not "no GPU": this node's hardware could not be read at all.
                reasons.append("GPU inventory unreachable")
            elif gpu_required and not node_gpus:
                reasons.append("no matching GPU")
            if reasons:
                excluded.append({"node": node, "reasons": reasons})
                continue
            cpu_free_ratio = max(0.0, 1.0 - min(float(row["cpu"] or 0.0), 1.0))
            mem_free_ratio = (free_mem / maxmem) if maxmem else 0.0
            disk_free_ratio = 0.0
            if storage and int(storage.get("total") or 0):
                disk_free_ratio = int(storage.get("avail") or 0) / int(storage["total"])
            score = (
                settings["cpu"] * cpu_free_ratio
                + settings["mem"] * mem_free_ratio
                + settings["disk"] * disk_free_ratio
            )
            candidates.append(
                NodeCandidate(
                    node=node,
                    status=row["status"],
                    score=score,
                    cpu_free_ratio=cpu_free_ratio,
                    mem_free_ratio=mem_free_ratio,
                    disk_free_ratio=disk_free_ratio,
                    storage=storage,
                    gpus=node_gpus,
                    guests=guest_counts.get(node, 0),
                    details={"row": row, "template_storage": templates_storage},
                )
            )
        candidates.sort(key=lambda candidate: (-candidate.score, candidate.node))
        if not candidates:
            lines = [
                f"{entry['node']}: " + "; ".join(entry["reasons"])
                for entry in excluded
            ] or ["no nodes matched the placement filter"]
            raise ProvisionError(
                "no node can host this instance:\n  " + "\n  ".join(lines)
            )
        return {
            "chosen": candidates[0],
            "candidates": candidates,
            "excluded": excluded,
            "template": volid,
            "gpu_required": gpu_required,
        }

    # -- static IP pool ------------------------------------------------
    def _ip_in_use(self, ip: str) -> bool:
        if ip in self.db.allocated_ips():
            return True
        # Addresses configured on any guest (static net0) are in use too.
        try:
            for guest in self.pve.cluster_guests():
                conf = self.pve.config(guest["node"], int(guest["vmid"]))
                blob = " ".join(
                    str(v) for k, v in conf.items() if str(k).startswith("net")
                )
                # Exact address only: "ip=10.0.0.5" is a prefix of
                # "ip=10.0.0.50/24", which must not count as 10.0.0.5 in use.
                if re.search(rf"(?:^|[ ,])ip={re.escape(ip)}(?:/|,|\s|$)", blob):
                    return True
        except PveError:
            # A guest whose config cannot be read is not the one we need.
            pass
        # Something already answering on the LAN owns the address.
        try:
            proc = self.pve.run(
                ["ping", "-c1", "-W1", ip], check=False, timeout=6
            )
            if getattr(proc, "returncode", 1) == 0:
                return True
        except Exception:  # noqa: BLE001 - an unreachable address is a normal probe result
            pass
        return False

    def allocate_ip(self) -> str:
        """Allocate a free address from network.ip_pool and return it as CIDR."""
        import ipaddress

        pool = ip_pool_settings(self.cfg)
        if not pool:
            raise ProvisionError(
                "network.ip_pool is not configured; set network.ip_pool.start/end"
                " or pass --ip"
            )
        excluded = set(pool["exclude"])
        first = ipaddress.IPv4Address(pool["start"])
        last = ipaddress.IPv4Address(pool["end"])
        ip = first
        while int(ip) <= int(last):
            candidate = str(ip)
            if candidate not in excluded and not self._ip_in_use(candidate):
                return f"{candidate}/{pool['cidr']}"
            ip = ipaddress.IPv4Address(int(ip) + 1)
        raise ProvisionError(
            f"no free address in network.ip_pool {pool['start']}-{pool['end']};"
            " widen the range or free an instance"
        )

    def ip_pool_report(self) -> dict[str, Any]:
        """Usage of the configured pool (allocated / free / total)."""
        import ipaddress

        pool = ip_pool_settings(self.cfg)
        if not pool:
            return {"configured": False}
        first = ipaddress.IPv4Address(pool["start"])
        last = ipaddress.IPv4Address(pool["end"])
        allocated = self.db.allocated_ips()
        addresses = []
        ip = first
        while int(ip) <= int(last):
            cand = str(ip)
            addresses.append({
                "ip": cand,
                "instance": allocated.get(cand, ""),
                "excluded": cand in set(pool["exclude"]),
            })
            ip = ipaddress.IPv4Address(int(ip) + 1)
        used = [a for a in addresses if a["instance"] or a["excluded"]]
        return {
            "configured": True,
            "range": f"{pool['start']}-{pool['end']}",
            "cidr": pool["cidr"],
            "gateway": pool["gateway"],
            "total": len(addresses),
            "used": len(used),
            "free": len(addresses) - len(used),
            "addresses": addresses,
        }

    # -- vmid allocation ----------------------------------------------
    def used_vmids(self) -> set[int]:
        # A create that crashed between reserving and recording would hold
        # its vmid (and address) forever.  Six hours is far beyond any create
        # and beyond a template build, which reserves its clone vmid up front
        # but only creates the clone after provisioning (up to ~70 minutes).
        self.db.clear_stale_reservations(max_age_seconds=6 * 3600)
        used = {int(row["vmid"]) for row in self.db.list_instances()}
        used |= self.db.list_reserved_vmids()
        try:
            used.update(int(guest["vmid"]) for guest in self.pve.cluster_guests())
        except PveError as exc:
            raise ProvisionError(f"cannot list Proxmox guests: {exc}") from exc
        return used

    def allocate_vmid(self) -> int:
        start = int(self.cfg["vmid_pool"]["start"])
        end = int(self.cfg["vmid_pool"]["end"])
        used = self.used_vmids()
        for vmid in range(start, end + 1):
            if vmid not in used:
                return vmid
        raise ProvisionError(
            f"no free vmid in pool {start}-{end}; destroy an instance or widen vmid_pool"
        )

    # -- planning ------------------------------------------------------
    def plan_create(
        self,
        name: str,
        profile_name: str,
        *,
        template: str | None = None,
        volumes: Sequence[tuple[str, str]] = (),
        gpu_id: str | None = None,
        cores: int | None = None,
        memory: int | None = None,
        ip: str | None = None,
        onboot: bool | None = None,
        tags: str | None = None,
        start: bool = True,
        gpu_mode: str | None = None,
        gpu_mem: Any = None,
    ) -> dict[str, Any]:
        validate_instance_name(name)
        hostname = instance_name(self.cfg, name)
        if len(hostname) > 63:
            raise ProvisionError(
                f"hostname {hostname!r} is longer than 63 characters; shorten the name"
            )
        if self.db.get_instance(name):
            raise ProvisionError(f"instance {name!r} already exists (owned by mvm)")
        for guest in self.pve.cluster_guests():
            if guest.get("name") == hostname:
                raise ProvisionError(
                    f"a container named {hostname!r} already exists on node"
                    f" {guest['node']} (vmid {guest['vmid']}) but is not owned by mvm"
                )

        profile = get_profile(self.cfg, profile_name)
        defaults = self.cfg.get("defaults") or {}
        effective_cores = int(cores or profile.cores)
        effective_memory = int(memory or profile.memory_mb)
        if effective_cores <= 0 or effective_memory < 16:
            raise ProvisionError("cores must be > 0 and memory >= 16 MB")
        onboot_value = bool(defaults.get("onboot", 0)) if onboot is None else bool(onboot)
        volid = template_volid(self.cfg, template or None)

        want_gpu = bool(profile.gpu or gpu_id)
        gpu_reference = gpu_id if gpu_id else ("auto" if want_gpu else None)
        requested_mem = gpu_mod.parse_mem(gpu_mem, "--gpu-mem")
        if requested_mem and not want_gpu:
            raise ProvisionError(
                "--gpu-mem reserves VRAM on a GPU; it needs --gpu or a GPU profile"
            )
        gpu_mem_mb = requested_mem or (profile.gpu_mem_mb if want_gpu else 0)
        placement = self.place(
            cores=effective_cores,
            memory_mb=effective_memory,
            disk_gb=int(profile.disk_gb),
            gpu_reference=gpu_reference,
            template=template,
        )
        chosen: NodeCandidate = placement["chosen"]
        node = chosen.node

        gpu_plan: dict[str, Any] | None = None
        resolved_gpu_id: str | None = None
        gpu_capacity: int | None = None
        gpu_warnings: list[str] = []
        gpu_mode = gpu_mod.lease_mode(self.cfg, gpu_mode)
        if want_gpu:
            gpu = chosen.gpus[0] if chosen.gpus else gpu_mod.for_node(
                self.cfg, self.pve, node, gpu_reference
            )
            holders = self.db.list_leases(gpu.lease_id)
            exclusive = next((row for row in holders
                              if str(row.get("mode")) == "exclusive"), None)
            if exclusive is not None:
                raise ProvisionError(
                    f"GPU {gpu.lease_id} is exclusively leased to"
                    f" {exclusive['instance']} (since {exclusive['acquired_at']})"
                )
            if holders and gpu_mode == "exclusive":
                raise ProvisionError(
                    f"GPU {gpu.lease_id} is shared with "
                    + ", ".join(str(row["instance"]) for row in holders)
                    + "; pass --gpu-mode shared (or set gpu.mode: shared)"
                )
            resolved_gpu_id = gpu.lease_id
            gpu_plan = gpu_mod.plan_attach(gpu, self.cfg, start_index=0)
            gpu_capacity, _source = gpu_mod.capacity(self.cfg, gpu)
            try:
                gpu_mod.check_reservation(
                    gpu.lease_id, holders, name, gpu_mode, gpu_mem_mb, gpu_capacity,
                    gpu_mod.reservation_policy(self.cfg),
                )
            except gpu_mod.GpuError as exc:
                raise ProvisionError(str(exc)) from exc
            if gpu_mode == "shared" and not gpu_mem_mb:
                gpu_warnings.append(
                    f"shared lease on {gpu.lease_id} without a VRAM reservation:"
                    " nothing keeps the other holders from using it all"
                    " (pass --gpu-mem, e.g. --gpu-mem 6G)"
                )
            elif gpu_mem_mb and gpu_capacity is None:
                gpu_warnings.append(
                    f"the VRAM size of {gpu.lease_id} is unknown, so the"
                    f" {gpu_mod.format_mem(gpu_mem_mb)} reservation is recorded"
                    f" but not checked (set gpu.vendors.{gpu.vendor}.vram)"
                )

        volume_settings = volumes_settings(self.cfg)
        volume_plan: list[dict[str, Any]] = []
        used_mounts: set[str] = set()
        for index, (volume_name, mount_path) in enumerate(volumes):
            volume = self.db.get_volume(volume_name)
            if not volume:
                raise ProvisionError(f"unknown volume: {volume_name}")
            normalised = validate_mount_path(mount_path)
            if normalised in used_mounts:
                raise ProvisionError(f"duplicate mount path in create request: {normalised}")
            used_mounts.add(normalised)
            if self.db.get_attachment(volume_name, name):
                raise ProvisionError(f"volume {volume_name} is already attached to {name}")
            volume_node = str(volume.get("node") or self.default_node())
            if volume_node != node and not volume_settings["shared"]:
                raise ProvisionError(
                    f"volume {volume_name!r} lives on node {volume_node!r} but the"
                    f" instance was placed on {node!r}; directory volumes are"
                    " node-local. Set volumes_shared: true only for a shared"
                    " filesystem, or target that node explicitly."
                )
            if volume_node == self.pve.local_node and not os.path.isdir(volume["path"]):
                raise ProvisionError(f"volume directory is missing on disk: {volume['path']}")
            volume_plan.append(
                {
                    "volume": volume_name,
                    "host_path": volume["path"],
                    "mount_path": normalised,
                    "node": volume_node,
                    "mp": f"mp{index}",
                }
            )

        # `default_ip: pool` allocates a static address from network.ip_pool so a
        # busy or exhausted DHCP server cannot block provisioning.
        if ip in (None, "") and str((self.cfg.get("network") or {}).get("default_ip", "")).strip() == "pool":
            ip = self.allocate_ip()
        elif ip is not None and str(ip).strip() == "pool":
            ip = self.allocate_ip()
        net0, net_extra = _network_opts(self.cfg, ip)
        features = profile.features or str(defaults.get("features", "nesting=1,keyctl=1"))
        description = (
            f"mvm-managed instance={name} profile={profile_name}"
            f" created_by=mvm node={node} vmid_pool={self.cfg['vmid_pool']['start']}-"
            f"{self.cfg['vmid_pool']['end']}"
        )
        tag_list = tags if tags is not None else f"mvm,{profile_name}"

        options: list[tuple[str, str]] = [
            ("--hostname", hostname),
            ("--cores", str(effective_cores)),
            ("--memory", str(effective_memory)),
            ("--swap", str(int(profile.swap_mb))),
            ("--unprivileged", "1" if profile.unprivileged else "0"),
            ("--features", features),
            ("--rootfs", f"{self.cfg['storage']['rootfs']}:{int(profile.disk_gb)}"),
            ("--net0", net0),
            ("--ostype", str(defaults.get("ostype", "debian"))),
            ("--onboot", "1" if onboot_value else "0"),
            ("--description", description),
        ]
        if tag_list:
            options.append(("--tags", tag_list))
        ssh_keys = str(defaults.get("ssh_public_keys") or "")
        if ssh_keys:
            if not os.path.exists(ssh_keys):
                raise ProvisionError(f"defaults.ssh_public_keys does not exist: {ssh_keys}")
            options.append(("--ssh-public-keys", ssh_keys))
        options.extend(net_extra)
        for volume in volume_plan:
            options.append(
                (f"--{volume['mp']}", f"{volume['host_path']},mp={volume['mount_path']}")
            )
        if gpu_plan:
            options.extend(gpu_plan["pct_devs"])

        vmid = self.allocate_vmid()
        create_argv = _create_argv(node, vmid, volid, options, self.pve)
        commands: list[dict[str, Any]] = [
            {"description": f"create container {vmid} on node {node} from {volid}",
             "argv": create_argv}
        ]
        if start:
            commands.append(
                {"description": f"start container {vmid} on node {node}",
                 "argv": _start_argv(node, vmid, self.pve)}
            )

        warnings: list[str] = list((gpu_plan or {}).get("warnings") or []) + gpu_warnings

        return {
            "name": name,
            "hostname": hostname,
            "vmid": vmid,
            "node": node,
            "placement": {
                "chosen": chosen.as_dict(),
                "candidates": [candidate.as_dict() for candidate in placement["candidates"]],
                "excluded": placement["excluded"],
            },
            "profile": profile.as_dict(),
            "template": volid,
            "cores": effective_cores,
            "memory_mb": effective_memory,
            "swap_mb": int(profile.swap_mb),
            "disk_gb": int(profile.disk_gb),
            "unprivileged": bool(profile.unprivileged),
            "features": features,
            "onboot": onboot_value,
            "start": start,
            "gpu_id": resolved_gpu_id,
            "gpu_mode": gpu_mode if resolved_gpu_id else None,
            "gpu_mem_mb": gpu_mem_mb if resolved_gpu_id else 0,
            "gpu_capacity_mb": gpu_capacity,
            "gpu_plan": gpu_plan,
            "volumes": volume_plan,
            "options": options,
            "commands": commands,
            "warnings": warnings,
            "tags": tag_list,
            "ip": _bare_ip(ip),
        }

    # -- create --------------------------------------------------------
    def _clear_stale_container_dir(self, node: str, vmid: int) -> None:
        """Remove a leftover ``/var/lib/lxc/<vmid>`` from a failed create.

        A create that dies after Proxmox made the directory but before it wrote
        ``/etc/pve/lxc/<vmid>.conf`` leaves that directory behind, and the next
        ``pct create`` for the same vmid fails inside tar ("Error is not
        recoverable").  A live guest always has its config file, so the absence
        of that file proves the directory is debris.
        """
        if not self.pve.is_local(node):
            return
        path = f"/var/lib/lxc/{int(vmid)}"
        if not os.path.isdir(path):
            return
        if os.path.exists(f"/etc/pve/lxc/{int(vmid)}.conf"):
            return
        shutil.rmtree(path, ignore_errors=True)
        self.db.record_op("instance.cleanup", str(vmid), "ok",
                          f"removed stale {path}")

    def create(self, *args: Any, dry_run: bool = False, created_by_token: int = 0,
               **kwargs: Any) -> dict[str, Any]:
        plan = self.plan_create(*args, **kwargs)
        plan["dry_run"] = dry_run
        if dry_run:
            plan["result"] = "dry-run"
            return plan

        node = plan["node"]
        # Atomically claim the vmid so concurrent `create` calls cannot collide.
        vmid = 0
        ip_claim = ""
        for _attempt in range(8):
            candidate = int(plan["vmid"])
            if self.db.reserve_vmid(candidate, plan["name"]):
                # The address is claimed the same way, so two creates drawing
                # from the pool at once cannot both get it (allocate_ip skips
                # claimed addresses, so a re-plan picks the next free one).
                ip_claim = str(plan.get("ip") or "")
                if not ip_claim or self.db.reserve_ip(ip_claim, plan["name"]):
                    vmid = candidate
                    break
                self.db.release_vmid(candidate)
            plan = self.plan_create(*args, **kwargs)
        else:
            raise ProvisionError(
                "could not reserve a vmid and address after 8 attempts (a fixed"
                " --ip already in use, or a full vmid_pool / ip_pool); retry"
            )
        node = plan["node"]
        recorded = False
        container_created = False
        try:
            if plan["gpu_id"]:
                mode = plan["gpu_mode"] or "exclusive"
                try:
                    self.db.acquire_lease(
                        plan["gpu_id"], plan["name"], mode,
                        mem_mb=int(plan.get("gpu_mem_mb") or 0),
                        validate=self._lease_validator(
                            plan["gpu_id"], plan["name"], mode,
                            int(plan.get("gpu_mem_mb") or 0),
                            plan.get("gpu_capacity_mb", False)),
                    )
                except gpu_mod.GpuError as exc:
                    raise ProvisionError(str(exc)) from exc
            for volume in plan["volumes"]:
                if volume["node"] == self.pve.local_node:
                    self.volumes._chown_for_containers(volume["host_path"])
            self.db.record_op(
                "instance.create",
                plan["name"],
                "started",
                f"vmid={vmid} node={node} profile={plan['profile']['name']}"
                f" template={plan['template']}"
                f" argv={shell_join(plan['commands'][0]['argv'])}",
            )
            self._clear_stale_container_dir(node, vmid)
            self.pve.create(node, vmid, plan["template"], plan["options"])
            container_created = True
            # Ownership is recorded immediately after the container exists, so a
            # failed start still leaves mvm able to clean the guest up.
            self.db.insert_instance(
                name=plan["name"],
                vmid=vmid,
                profile=plan["profile"]["name"],
                template=plan["template"],
                gpu_id=plan["gpu_id"],
                gpu_mode=plan["gpu_mode"],
                gpu_mem_mb=int(plan.get("gpu_mem_mb") or 0),
                state="stopped",
                node=node,
                ip=str(plan.get("ip") or ""),
                tags=plan["tags"] or "",
                # Recorded before the agent bootstrap, so the child token can
                # be clamped to the rights of the token that spawned it.
                created_by_token=int(created_by_token or 0),
            )
            recorded = True
            self.db.release_vmid(vmid)
            if ip_claim:
                self.db.release_ip(ip_claim)   # the instance row holds it now
            for volume in plan["volumes"]:
                self.db.insert_attachment(
                    volume=volume["volume"],
                    instance=plan["name"],
                    mount_path=volume["mount_path"],
                )
                self.db.record_op(
                    "volume.attach",
                    volume["volume"],
                    "ok",
                    f"instance={plan['name']} node={node} vmid={vmid}"
                    f" {volume['mp']} {volume['mount_path']} (at create)",
                )
            if plan["gpu_id"]:
                self.db.record_op(
                    "gpu.lease.acquire",
                    plan["gpu_id"],
                    "ok",
                    f"instance={plan['name']} mode={plan['gpu_mode']} node={node}"
                    f" mem={gpu_mod.format_mem(plan.get('gpu_mem_mb') or None)}",
                )
            state = "stopped"
            if plan["start"]:
                try:
                    self.pve.start(node, vmid)
                except PveError as exc:
                    if plan["gpu_id"]:
                        # The instance stays recorded (stopped); the lease
                        # follows the running state, so give the GPU back.
                        self.db.release_lease(plan["gpu_id"], plan["name"])
                        self.db.record_op(
                            "gpu.lease.release", plan["gpu_id"], "ok",
                            f"instance={plan['name']} (start after create failed)",
                        )
                    self.db.record_op(
                        "instance.start",
                        plan["name"],
                        "failed",
                        f"vmid={vmid} node={node} error={exc}",
                    )
                    raise ProvisionError(
                        f"container {plan['name']} was created on {node} (vmid {vmid})"
                        f" but failed to start: {exc}"
                    ) from exc
                state = "running"
                self.db.update_instance_state(plan["name"], state)
                self.db.record_op(
                    "instance.start", plan["name"], "ok", f"vmid={vmid} node={node}"
                )
            if plan["gpu_id"] and state == "stopped":
                # Created but not started (--no-start): the lease follows the
                # running state, so hand the GPU back until someone starts it.
                self.db.release_lease(plan["gpu_id"], plan["name"])
                self.db.record_op(
                    "gpu.lease.release", plan["gpu_id"], "ok",
                    f"instance={plan['name']} created without starting",
                )
            self.db.record_op(
                "instance.create",
                plan["name"],
                "ok",
                f"vmid={vmid} node={node} state={state}",
            )
        except Exception as exc:
            if not recorded and container_created:
                # Never leave a container that mvm does not know about.
                try:
                    self.pve.destroy(node, vmid, force=True)
                    self.db.record_op(
                        "instance.create_rollback", plan["name"], "ok",
                        f"vmid={vmid} node={node} (database write failed)",
                    )
                except PveError as rollback_exc:
                    self.db.record_op(
                        "instance.create_rollback", plan["name"], "failed",
                        f"vmid={vmid} node={node} error={rollback_exc}",
                    )
                    raise ProvisionError(
                        f"could not roll back container {vmid} on {node}:"
                        f" {rollback_exc}"
                    ) from rollback_exc
            if not recorded:
                self.db.release_vmid(vmid)
                if ip_claim:
                    self.db.release_ip(ip_claim)
            if not recorded and plan["gpu_id"]:
                # Only this create's lease: on a shared GPU the other holders
                # keep theirs.
                self.db.release_lease(plan["gpu_id"], plan["name"])
            if isinstance(exc, (ProvisionError, VolumeError, ConfigError)):
                self.db.record_op(
                    "instance.create", plan["name"], "failed",
                    f"vmid={vmid} node={node} error={exc}",
                )
                raise
            self.db.record_op(
                "instance.create", plan["name"], "failed",
                f"vmid={vmid} node={node} error={exc}",
            )
            if isinstance(exc, PveError):
                raise ProvisionError(
                    f"container create failed for {plan['name']} on {node}"
                    f" (vmid {vmid}): {exc}"
                ) from exc
            raise ProvisionError(f"container create failed: {exc}") from exc

        # Every running guest gets a scoped token + the mvm CLI, so an agent
        # inside it can drive the control plane without host-side plumbing.
        plan["agent"] = self._provision_agent(plan["name"])
        plan["result"] = "created"
        return plan

    def _provision_agent(self, name: str) -> dict[str, Any] | None:
        """Bootstrap agent access; a failure is reported, not swallowed.

        The container is already created and running here, so rolling it back
        over an agent hiccup would be worse than leaving it usable and telling
        the caller: the error is recorded in ``operations`` and returned in
        the result as ``agent.error`` (the CLI prints it as a warning).
        """
        try:
            return agent_mod.provision(self.cfg, self.db, name, pve=self.pve)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            message = str(exc)[:300]
            self.db.record_op("token.provision", name, "failed", message)
            return {"error": message}

    # -- destroy -------------------------------------------------------
    def plan_destroy(self, name: str, *, force: bool = False) -> dict[str, Any]:
        inst = self.db.get_instance(name)
        if not inst:
            raise ProvisionError(
                f"refusing to destroy {name!r}: not owned by mvm"
                " (only instances recorded in the mvm database may be destroyed)"
            )
        node = str(inst.get("node") or self.default_node())
        vmid = int(inst["vmid"])
        guest = self.pve.guest(node, vmid)
        if guest and not is_managed_name(self.cfg, str(guest.get("name") or "")):
            raise ProvisionError(
                f"refusing to destroy: vmid {vmid} on {node} currently hosts container"
                f" {guest.get('name')!r}, which is not an mvm-managed guest"
            )
        commands: list[dict[str, Any]] = []
        state = self.pve.status(node, vmid) if guest else "absent"
        if guest and state == "running":
            commands.append(
                {"description": f"stop container {vmid} on {node}",
                 "argv": _stop_argv(node, vmid, self.pve)}
            )
        if guest:
            commands.append(
                {"description": f"destroy container {vmid} on {node}",
                 "argv": _destroy_argv(node, vmid, self.pve, purge=force)}
            )
        return {
            "name": name,
            "vmid": vmid,
            "node": node,
            "instance": inst,
            "gpu_id": inst.get("gpu_id"),
            "attachments": self.db.list_attachments(name),
            "commands": commands,
            "container_present": bool(guest),
        }

    def prune_orphans(self, *, dry_run: bool = True, force: bool = False,
                      include_running: bool = False) -> dict[str, Any]:
        """Destroy mvm-named guests that mvm does not own.

        An "orphan" is a guest whose hostname carries the mvm prefix, that
        lives inside the vmid pool, and that has no row in the instances table
        - typically left behind when the database was restored, reset or lost
        while Proxmox still had the container.  Anything else (infra guests,
        hand-made containers) is never touched.

        ``dry_run`` is the default: the caller has to ask for the deletion.
        Running orphans are only stopped and destroyed with ``include_running``,
        because a running guest may still be in use by something mvm cannot see.
        """
        from .reconcile import Reconciler  # local import: reconcile imports us

        report = Reconciler(self.cfg, self.db, self.pve).run(fix=False)
        candidates: list[dict[str, Any]] = []
        destroyed: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for entry in report.get("pve_only") or []:
            if entry.get("classification") != "mvm-orphan":
                continue
            item = {
                "vmid": int(entry["vmid"]),
                "name": entry.get("name"),
                "node": entry.get("node"),
                "status": entry.get("status"),
                "action": "destroy",
            }
            candidates.append(item)
            if str(entry.get("status")) == "running" and not include_running:
                item["action"] = "skipped (running; --include-running)"
                skipped.append(item)
                continue
            if dry_run:
                item["action"] = "would destroy"
                continue
            node = str(entry.get("node") or self.pve.local_node)
            vmid = int(entry["vmid"])
            try:
                if str(entry.get("status")) == "running":
                    self.pve.stop(node, vmid, force=True)
                self.pve.destroy(node, vmid, force=True)
            except PveError as exc:
                item["error"] = str(exc)
                self.db.record_op("instance.prune", str(vmid), "failed",
                                  f"name={entry.get('name')} node={node} error={exc}")
                skipped.append(item)
                continue
            item["action"] = "destroyed"
            destroyed.append(item)
            self.db.record_op("instance.prune", str(vmid), "ok",
                              f"name={entry.get('name')} node={node}"
                              " (mvm orphan, not in the database)")
        return {
            "dry_run": dry_run,
            "orphans": candidates,
            "destroyed": destroyed,
            "skipped": skipped,
        }

    def destroy(self, name: str, *, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        plan = self.plan_destroy(name, force=force)
        plan["dry_run"] = dry_run
        if dry_run:
            plan["result"] = "dry-run"
            return plan
        node = plan["node"]
        vmid = int(plan["vmid"])
        guest = self.pve.guest(node, vmid)
        try:
            if guest and str(guest.get("status")) == "running":
                self.pve.stop(node, vmid, force=True)
            if guest:
                self.pve.destroy(node, vmid, force=True, purge=force)
        except PveError as exc:
            self.db.record_op(
                "instance.destroy", name, "failed", f"vmid={vmid} node={node} error={exc}"
            )
            raise ProvisionError(
                f"failed to destroy {name} (vmid {vmid} on {node}): {exc}"
            ) from exc
        released = self.db.release_leases_for_instance(name)
        # Internal listeners point at a guest that is about to disappear.
        self.db.delete_exposures_for_instance(name)
        self.db.delete_attachments_for_instance(name)
        # Tokens belong to the guest that held them; a destroyed instance must
        # not leave a usable credential behind (its name may be reused later).
        # Detached too, so a new instance under this name never inherits
        # authority over the children this one spawned.
        self.db.detach_tokens(name)
        self.db.delete_instance(name)
        self.sync_names()
        self.db.record_op(
            "instance.destroy",
            name,
            "ok",
            f"vmid={vmid} node={node} gpu_leases_released={released} purge={force}"
            f" container_present={guest is not None}",
        )
        plan["result"] = "destroyed"
        return plan

    # -- power / exec --------------------------------------------------
    def _owned(self, name: str) -> dict[str, Any]:
        inst = self.db.get_instance(name)
        if not inst:
            raise ProvisionError(f"unknown instance: {name} (not owned by mvm)")
        if not inst.get("node"):
            inst["node"] = self.default_node()
        return inst

    def refresh_guest_cli(self) -> dict[str, Any]:
        """Bring the bundled CLI in every running guest up to this version.

        ``skipped`` lists guests this node cannot reach (not local, not
        running).  A guest that *should* have been refreshed but failed is
        reported in ``failed`` so reconcile exits non-zero instead of hiding
        a broken upgrade behind an empty ``updated`` list.
        """
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        for inst in self.db.list_instances():
            name = str(inst.get("name") or "")
            node = str(inst.get("node") or self.pve.local_node)
            if not self.pve.is_local(node):
                skipped.append({"name": name, "reason": "not on this node"})
                continue
            if self.pve.status(node, int(inst["vmid"])) != "running":
                skipped.append({"name": name, "reason": "not running"})
                continue
            result = agent_mod.ensure_cli(self.cfg, name, db=self.db, pve=self.pve)
            if result is None:
                continue
            if result.get("error"):
                failed.append({"name": name, "error": str(result["error"])})
            else:
                updated.append({"name": name, "was": result.get("was"),
                                "now": result.get("version") or __version__})
        return {"updated": updated, "skipped": skipped, "failed": failed,
                "version": __version__}

    def guest_names(self) -> dict[str, str]:
        """name -> address for every running instance."""
        from .dns import Hosts

        return Hosts(self.cfg, self.db, self.pve).entries()

    def sync_names(self, name: str | None = None) -> dict[str, Any]:
        """Refresh the managed /etc/hosts block (one guest, or all of them).

        A guest whose block could not be written is reported in ``skipped`` by
        ``Hosts.sync``; a failure that stops the whole sync propagates instead
        of being reshaped into an empty success.
        """
        from .dns import Hosts

        return Hosts(self.cfg, self.db, self.pve).sync(
            names=[name] if name else None)

    def set_gpu_mode(self, name: str, mode: str) -> dict[str, Any]:
        """Change an instance's GPU lease mode (shared <-> exclusive).

        The instance row records the mode for future starts; if it currently
        holds a lease, the lease row is updated in place (refused when another
        exclusive holder exists, or when going exclusive while shared holders
        remain).
        """
        inst = self._owned(name)
        gpu_id = str(inst.get("gpu_id") or "")
        if not gpu_id:
            raise ProvisionError(f"{name} has no GPU attached")
        mode = gpu_mod.lease_mode(self.cfg, mode)
        if self.db.has_lease(gpu_id, name):
            mem_mb = int(inst.get("gpu_mem_mb") or 0)
            try:
                self.db.set_lease_mode(
                    gpu_id, name, mode,
                    validate=self._lease_validator(gpu_id, name, mode, mem_mb),
                )
            except (DbError, gpu_mod.GpuError) as exc:
                raise ProvisionError(str(exc)) from exc
        self.db.update_instance_gpu_mode(name, mode)
        self.db.record_op("gpu.lease.mode", gpu_id, "ok",
                          f"instance={name} mode={mode}")
        return {
            "instance": name,
            "gpu_id": gpu_id,
            "mode": mode,
            "leases": self.db.list_leases(gpu_id),
        }

    def _lease_validator(self, gpu_id: str, instance: str, mode: str, mem_mb: int,
                         capacity_mb: int | None | bool = False) -> Any:
        """See gpu.lease_validator: the check acquire_lease runs atomically."""
        return gpu_mod.lease_validator(self.cfg, self.pve, gpu_id, instance, mode,
                                       mem_mb, capacity_mb)

    def set_gpu_mem(self, name: str, mem: Any) -> dict[str, Any]:
        """Change an instance's VRAM reservation (``0`` drops it).

        A running instance's lease is updated at once, refused when the new
        size no longer fits beside the other holders; a stopped one only
        records it for its next start.
        """
        inst = self._owned(name)
        gpu_id = str(inst.get("gpu_id") or "")
        if not gpu_id:
            raise ProvisionError(f"{name} has no GPU attached")
        mem_mb = gpu_mod.parse_mem(mem, "GPU memory")
        lease = self.db.get_instance_lease(gpu_id, name)
        if lease is not None:
            mode = str(lease.get("mode") or "exclusive")
            try:
                self.db.acquire_lease(
                    gpu_id, name, mode, mem_mb=mem_mb,
                    validate=self._lease_validator(gpu_id, name, mode, mem_mb),
                )
            except (DbError, gpu_mod.GpuError) as exc:
                raise ProvisionError(str(exc)) from exc
        self.db.update_instance_gpu_mem(name, mem_mb)
        self.db.record_op("gpu.lease.mem", gpu_id, "ok",
                          f"instance={name} mem={gpu_mod.format_mem(mem_mb or None)}")
        return {
            "instance": name,
            "gpu_id": gpu_id,
            "mem_mb": mem_mb,
            "leased": lease is not None,
            "leases": self.db.list_leases(gpu_id),
        }

    def _require_stopped(self, inst: dict[str, Any], what: str) -> tuple[str, int]:
        """Refuse unless Proxmox reports the container as stopped.

        Device passthrough is part of the container config and is only applied
        at start, and a running guest may have the device open, so GPUs are
        attached and detached only while it is down.
        """
        name = str(inst["name"])
        node, vmid = str(inst["node"]), int(inst["vmid"])
        try:
            state = self.pve.status(node, vmid)
        except PveError as exc:
            raise ProvisionError(
                f"cannot {what} {name}: its state is unknown ({exc})") from exc
        if state != "stopped":
            raise ProvisionError(
                f"cannot {what} {name} while it is {state or 'unknown'};"
                f" stop it first (mvm stop {name})"
            )
        return node, vmid

    def attach_gpu(self, name: str, gpu: str | None = None, *,
                   mode: str | None = None, mem: Any = None) -> dict[str, Any]:
        """Give a *stopped* instance a GPU (``gpu``: id, node:id, or auto).

        The GPU's device nodes are added as ``devN`` entries after any the
        container already has.  No lease is taken here: the lease follows the
        running state, so ``start`` takes it (and refuses then if the GPU is
        exclusively held by someone else).
        """
        inst = self._owned(name)
        if inst.get("gpu_id"):
            raise ProvisionError(
                f"{name} already has GPU {inst['gpu_id']};"
                f" detach it first (mvm gpu detach {name})"
            )
        node, vmid = self._require_stopped(inst, "attach a GPU to")
        reference = str(gpu).strip() if gpu not in (None, "", True) else "auto"
        lease_mode = gpu_mod.lease_mode(self.cfg, mode)
        mem_mb = gpu_mod.parse_mem(mem, "GPU memory") if mem not in (None, "") else 0
        try:
            device = gpu_mod.for_node(self.cfg, self.pve, node, reference)
            capacity, _source = gpu_mod.capacity(self.cfg, device)
            if mem_mb and capacity is not None and mem_mb > capacity:
                raise gpu_mod.GpuError(
                    f"--gpu-mem {gpu_mod.format_mem(mem_mb)} exceeds the"
                    f" {gpu_mod.format_mem(capacity)} of {device.lease_id}")
            conf = self.pve.config(node, vmid)
            plan = gpu_mod.plan_attach(device, self.cfg,
                                       start_index=gpu_mod.next_dev_index(conf))
        except gpu_mod.GpuError as exc:
            raise ProvisionError(f"cannot attach a GPU to {name}: {exc}") from exc
        warnings: list[str] = list(plan.get("warnings") or [])
        if lease_mode == "shared" and not mem_mb and gpu_mod.reservation_policy(self.cfg):
            raise ProvisionError(
                "gpu.require_reservation is set: a shared GPU needs --gpu-mem")
        # Only advice: whoever holds the GPU now may have let it go by start,
        # which is where the lease is taken and these rules are enforced.
        holders = [row for row in self.db.list_leases(device.lease_id)
                   if str(row.get("instance")) != name]
        busy = [row for row in holders
                if lease_mode == "exclusive" or str(row.get("mode")) == "exclusive"]
        if busy:
            warnings.append(
                f"{device.lease_id} is held by "
                + ", ".join(f"{row['instance']} ({row['mode']})" for row in busy)
                + f"; {name} will not start until that lease is released")
        try:
            gpu_mod.check_reservation(device.lease_id, holders, name,
                                      lease_mode, mem_mb, capacity, False)
        except gpu_mod.GpuError as exc:
            warnings.append(f"{exc}; {name} will not start until that changes")
        try:
            self.pve.set(node, vmid, plan["pct_devs"])
        except PveError as exc:
            self.db.record_op("gpu.attach", device.lease_id, "failed",
                              f"instance={name} error={exc}")
            raise ProvisionError(f"failed to attach {device.lease_id} to {name}: {exc}") from exc
        self.db.update_instance_gpu(name, device.lease_id, lease_mode)
        self.db.update_instance_gpu_mem(name, mem_mb)
        devs = [key.lstrip("-") for key, _value in plan["pct_devs"]]
        self.db.record_op("gpu.attach", device.lease_id, "ok",
                          f"instance={name} vmid={vmid} node={node} mode={lease_mode}"
                          f" mem={gpu_mod.format_mem(mem_mb or None)}"
                          f" devs={','.join(devs)}")
        return {
            "instance": name,
            "gpu_id": device.lease_id,
            "vendor": device.vendor,
            "model": device.model,
            "mode": lease_mode,
            "mem_mb": mem_mb,
            "devices": [value for _key, value in plan["pct_devs"]],
            "dev_keys": devs,
            "warnings": warnings,
        }

    def detach_gpu(self, name: str) -> dict[str, Any]:
        """Take the GPU away from a *stopped* instance.

        Removes the GPU's ``devN`` entries (other passthrough devices stay),
        clears the instance's GPU, mode and VRAM reservation, and drops any
        lease it still holds.
        """
        inst = self._owned(name)
        gpu_id = str(inst.get("gpu_id") or "")
        node, vmid = self._require_stopped(inst, "detach the GPU from")
        conf = self.pve.config(node, vmid)
        device: gpu_mod.GpuInventory | None = None
        if gpu_id:
            try:
                device = gpu_mod.for_node(self.cfg, self.pve, node,
                                          gpu_id.split(":", 1)[-1])
            except gpu_mod.GpuError:
                device = None   # offline or gone: the vendor patterns still match
        remove = [
            f"dev{index}"
            for index, path in sorted(gpu_mod.dev_entries(conf).items())
            if gpu_mod.is_gpu_device_path(self.cfg, path, device)
        ]
        if not gpu_id and not remove:
            raise ProvisionError(f"{name} has no GPU attached")
        if remove:
            try:
                self.pve.set(node, vmid, [], delete=remove)
            except PveError as exc:
                self.db.record_op("gpu.detach", gpu_id or name, "failed",
                                  f"instance={name} error={exc}")
                raise ProvisionError(
                    f"failed to detach the GPU from {name}: {exc}") from exc
        released = self.db.release_leases_for_instance(name)
        self.db.update_instance_gpu(name, None, None)
        self.db.update_instance_gpu_mem(name, 0)
        self.db.record_op("gpu.detach", gpu_id or name, "ok",
                          f"instance={name} vmid={vmid} node={node}"
                          f" removed={','.join(remove) or '-'}"
                          f" leases_released={released}")
        return {
            "instance": name,
            "gpu_id": gpu_id or None,
            "removed": remove,
            "leases_released": released,
        }

    def _reacquire_gpu_lease(self, name: str,
                             inst: dict[str, Any]) -> tuple[str | None, bool]:
        """Take back the GPU lease that ``stop()`` released.

        The lease follows the *running* state: a stopped guest must not park a
        GPU, otherwise one parked instance blocks every other GPU instance.
        Starting therefore re-takes the lease, or refuses with a clear error
        when someone else got it in the meantime.

        Returns ``(gpu_id, acquired)``: ``acquired`` is True only when this
        call took the lease, so a failed start rolls back just that and never
        a lease the (already running) instance held before.
        """
        gpu_id = str(inst.get("gpu_id") or "")
        if not gpu_id:
            return None, False
        if self.db.has_lease(gpu_id, name):
            return gpu_id, False
        lease = self.db.get_lease(gpu_id)
        if lease is not None:
            raise ProvisionError(
                f"cannot start {name}: GPU {gpu_id} is exclusively leased to"
                f" {lease['instance']} (since {lease.get('acquired_at')});"
                " stop or destroy that instance first"
            )
        mode = gpu_mod.lease_mode(self.cfg, inst.get("gpu_mode"))
        mem_mb = int(inst.get("gpu_mem_mb") or 0)
        try:
            self.db.acquire_lease(
                gpu_id, name, mode, mem_mb=mem_mb,
                validate=self._lease_validator(gpu_id, name, mode, mem_mb),
            )
        except (DbError, gpu_mod.GpuError) as exc:
            raise ProvisionError(f"cannot start {name}: {exc}") from exc
        self.db.record_op(
            "gpu.lease.acquire", gpu_id, "ok", f"instance={name} (on start)"
        )
        return gpu_id, True

    def _rollback_lease(self, gpu_id: str | None, acquired: bool, name: str,
                        why: str) -> None:
        if gpu_id and acquired:
            self.db.release_lease(gpu_id, name)
            self.db.record_op("gpu.lease.release", gpu_id, "ok",
                              f"instance={name} ({why}, lease rolled back)")

    def start(self, name: str) -> dict[str, Any]:
        inst = self._owned(name)
        node, vmid = str(inst["node"]), int(inst["vmid"])
        gpu_id, acquired = self._reacquire_gpu_lease(name, inst)
        try:
            self.pve.start(node, vmid)
        except PveError as exc:
            # A lease this start took is rolled back unconditionally (a later
            # status probe is not evidence that the start succeeded), and so is
            # a stale one on an instance recorded as stopped.  The lease of an
            # instance recorded as running stays: `start` on a running guest
            # fails in pct, but the guest is still using its GPU.
            self._rollback_lease(
                gpu_id, acquired or str(inst.get("state")) != "running",
                name, "start failed")
            self.db.record_op("instance.start", name, "failed", f"node={node} {exc}")
            raise ProvisionError(f"failed to start {name}: {exc}") from exc
        self.db.update_instance_state(name, "running")
        self.db.record_op("instance.start", name, "ok", f"vmid={vmid} node={node}")
        agent = self._provision_agent(name)
        self.sync_names()
        return {"name": name, "vmid": vmid, "node": node, "state": "running",
                "gpu_id": gpu_id, "agent": agent}

    def stop(self, name: str) -> dict[str, Any]:
        inst = self._owned(name)
        node, vmid = str(inst["node"]), int(inst["vmid"])
        try:
            self.pve.stop(node, vmid)
        except PveError as exc:
            self.db.record_op("instance.stop", name, "failed", f"node={node} {exc}")
            raise ProvisionError(f"failed to stop {name}: {exc}") from exc
        self.db.update_instance_state(name, "stopped")
        # A stopped guest cannot use the GPU, so holding the lease only blocks
        # other instances.  start() takes it back before booting.
        released = self.db.release_leases_for_instance(name)
        if released:
            self.db.record_op(
                "gpu.lease.release", name, "ok",
                f"released on stop ({released} lease(s)); start() re-acquires",
            )
        self.db.record_op(
            "instance.stop", name, "ok",
            f"vmid={vmid} node={node} gpu_leases_released={released}",
        )
        # A stopped instance has no address, so it leaves the others' names.
        self.sync_names()
        return {"name": name, "vmid": vmid, "node": node, "state": "stopped",
                "gpu_leases_released": released}

    def restart(self, name: str) -> dict[str, Any]:
        inst = self._owned(name)
        node, vmid = str(inst["node"]), int(inst["vmid"])
        # A reboot keeps the container and its GPU devices, but a lease held
        # by someone else is still a refusal.
        gpu_id, acquired = self._reacquire_gpu_lease(name, inst)
        try:
            self.pve.reboot(node, vmid)
        except PveError as exc:
            self._rollback_lease(gpu_id, acquired, name, "restart failed")
            self.db.record_op("instance.restart", name, "failed", f"node={node} {exc}")
            raise ProvisionError(f"failed to restart {name}: {exc}") from exc
        self.db.update_instance_state(name, "running")
        self.db.record_op("instance.restart", name, "ok", f"vmid={vmid} node={node}")
        return {"name": name, "vmid": vmid, "node": node, "state": "running",
                "gpu_id": gpu_id}

    # -- guest resolution (managed + infra) ---------------------------
    def resolve_guest(self, reference: str) -> dict[str, Any]:
        """Resolve an mvm instance name or any Proxmox guest (vmid/hostname)."""
        ref = str(reference).strip()
        if not ref:
            raise ProvisionError("empty guest reference")
        inst = self.db.get_instance(ref)
        if inst:
            return {
                "kind": "managed",
                "node": str(inst.get("node") or self.default_node()),
                "vmid": int(inst["vmid"]),
                "name": inst["name"],
                "instance": inst,
                "state": str(inst.get("state") or "unknown"),
            }
        matches = self.pve.find_guest(ref)
        if not matches:
            raise ProvisionError(
                f"unknown guest {ref!r}: not an mvm instance and not a Proxmox"
                " guest name or VMID"
            )
        if len(matches) > 1:
            listing = ", ".join(
                f"{guest['vmid']} ({guest['name']}@{guest['node']})" for guest in matches
            )
            raise ProvisionError(
                f"guest reference {ref!r} is ambiguous across nodes: {listing};"
                " use the VMID instead"
            )
        guest = matches[0]
        if guest["type"] != "lxc":
            raise ProvisionError(
                f"guest {ref!r} is a QEMU VM (vmid {guest['vmid']}); mvm uses pct"
                " and only supports LXC containers"
            )
        owned = self.db.get_instance_by_vmid(int(guest["vmid"]))
        if owned and str(owned.get("node") or self.default_node()) == guest["node"]:
            return {
                "kind": "managed",
                "node": guest["node"],
                "vmid": int(guest["vmid"]),
                "name": owned["name"],
                "instance": owned,
                "state": str(guest.get("status") or owned.get("state")),
            }
        return {
            "kind": "infra",
            "node": guest["node"],
            "vmid": int(guest["vmid"]),
            "name": guest.get("name") or "",
            "instance": None,
            "state": str(guest.get("status") or "unknown"),
        }

    @staticmethod
    def _require_instance(reference: str, guest: dict[str, Any]) -> None:
        """Outward exec/enter/logs never reach containers mvm does not own."""
        if guest.get("kind") != "managed":
            raise ProvisionError(
                f"guest {reference!r} is not an mvm instance;"
                " unmanaged Proxmox guests are out of scope"
            )

    def exec(self, reference: str, command: Sequence[str], *, timeout: int = 120,
             stdin: bytes | None = None) -> dict[str, Any]:
        guest = self.resolve_guest(reference)
        self._require_instance(reference, guest)
        if stdin is None:
            result = self.pve.exec(guest["node"], guest["vmid"], command,
                                   timeout=timeout)
        else:
            result = self.pve.exec(guest["node"], guest["vmid"], command,
                                   timeout=timeout, stdin=stdin)
        label = f"{guest['name'] or guest['vmid']}@{guest['node']}"
        self.db.record_op(
            "guest.exec",
            label,
            "ok" if result["success"] else "failed",
            f"kind={guest['kind']} vmid={result['vmid']} rc={result['returncode']}"
            f" argv={shell_join(command)}",
        )
        result["kind"] = guest["kind"]
        result["name"] = guest["name"]
        return result

    def enter(self, reference: str) -> int:
        guest = self.resolve_guest(reference)
        self._require_instance(reference, guest)
        label = f"{guest['name'] or guest['vmid']}@{guest['node']}"
        self.db.record_op(
            "guest.enter", label, "ok", f"kind={guest['kind']} vmid={guest['vmid']}"
        )
        return self.pve.enter(guest["node"], guest["vmid"])

    def logs(self, reference: str, lines: int = 100) -> dict[str, Any]:
        guest = self.resolve_guest(reference)
        self._require_instance(reference, guest)
        return {
            "name": guest["name"],
            "vmid": guest["vmid"],
            "node": guest["node"],
            "kind": guest["kind"],
            "log": self.pve.journal(guest["node"], guest["vmid"], lines),
        }

    def shell(self, name: str) -> int:
        return self.enter(name)

    # -- read views ----------------------------------------------------
    def status(self, name: str) -> dict[str, Any]:
        inst = self._owned(name)
        node, vmid = str(inst["node"]), int(inst["vmid"])
        guest = self.pve.guest(node, vmid)
        return {
            "name": name,
            "vmid": vmid,
            "node": node,
            "db_state": inst["state"],
            "live": guest,
            "state": guest["status"] if guest else "missing",
        }

    def inspect(self, name: str) -> dict[str, Any]:
        inst = self._owned(name)
        node, vmid = str(inst["node"]), int(inst["vmid"])
        guest = self.pve.guest(node, vmid)
        config: dict[str, Any] | str
        try:
            config = self.pve.config(node, vmid) if guest else {}
        except PveError as exc:
            config = f"<unavailable: {exc}>"
        gpu_id = str(inst.get("gpu_id") or "")
        lease = self.db.get_instance_lease(gpu_id, name) if gpu_id else None
        return {
            "instance": inst,
            "node": node,
            "live": guest,
            "state": guest["status"] if guest else "missing",
            "config": config,
            "gpu_lease": lease,
            "gpu_leases": self.db.list_leases(gpu_id) if gpu_id else [],
            "volumes": self.db.list_attachments(name),
        }

    def list_instances(self) -> list[dict[str, Any]]:
        try:
            live = {guest["vmid"]: guest for guest in self.pve.cluster_guests()}
            live_error = None
        except PveError as exc:
            live = {}
            live_error = str(exc)
        rows = []
        for inst in self.db.list_instances():
            node = str(inst.get("node") or self.default_node())
            guest = live.get(int(inst["vmid"]))
            entry = dict(inst)
            entry["node"] = node
            entry["live"] = guest
            entry["state"] = guest["status"] if guest else inst["state"]
            gpu_id = str(inst.get("gpu_id") or "")
            entry["gpu_lease"] = (
                self.db.get_instance_lease(gpu_id, inst["name"]) if gpu_id else None
            )
            rows.append(entry)
        return rows

    def profiles(self) -> list[dict[str, Any]]:
        profiles = load_profiles(self.cfg)
        return [profiles[name].as_dict() for name in sorted(profiles)]

    # -- inventory -----------------------------------------------------
    def gpus(self, measure: bool = True) -> dict[str, Any]:
        leases: dict[str, list[dict[str, Any]]] = {}
        for lease in self.db.list_leases():
            leases.setdefault(str(lease["gpu_id"]), []).append(lease)
        default = self.default_node()
        owners = {
            (str(inst.get("node") or default), int(inst["vmid"])): str(inst["name"])
            for inst in self.db.list_instances()
        }
        return {
            "mode": gpu_mod.lease_mode(self.cfg),
            "allow_shared": bool((self.cfg.get("gpu") or {}).get("allow_shared", True)),
            "require_reservation": gpu_mod.reservation_policy(self.cfg),
            "gpus": gpu_mod.describe(self.cfg, self.pve, leases, owners, measure=measure),
        }


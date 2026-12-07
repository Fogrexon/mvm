"""Persistent volumes.

A volume is a plain directory under ``volumes_root``.  It is independent of any
instance and survives instance destruction.  Attachment uses a PVE ``mp[n]``
mount point pointing at the directory; PVE renders that as an
``lxc.mount.entry`` bind mount when the container starts (raw lxc.* keys cannot
be set through pct on PVE 9, and /etc/pve is outside this component's write
scope).

Node locality
-------------
Directory volumes live on one node's filesystem (``volumes_root``).  Attaching
one to a container on another node is refused unless ``volumes_shared: true``
declares that the root is a shared filesystem mounted at the same path on every
node.  mvm never copies or moves data.

Ergonomics
----------
``attach`` takes the instance positionally and defaults the mount path to
``/workspace``.  Attaching a volume that is already attached elsewhere detaches
it first (the "move the volume" flow).  PVE cannot hot-remove a container mount
point, so attaching/detaching on a running instance stops the container, applies
the change and starts it again.  If the start fails the config change is rolled
back and the container restarted, then the error is raised loudly.  Use
``--no-restart`` to refuse instead of cycling a running container.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any

from . import gpu as gpu_mod
from .config import volumes_settings
from .db import Database, DbError
from .pve import Pve, PveError, shell_join

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_MOUNT_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


class VolumeError(RuntimeError):
    pass


def validate_name(name: str) -> str:
    if not _NAME_RE.match(name or ""):
        raise VolumeError(
            f"invalid volume name {name!r}: use lowercase letters, digits, '-' or '_'"
            " (max 63 chars, must start with a letter or digit)"
        )
    return name


def validate_mount_path(path: str) -> str:
    if not path or not _MOUNT_PATH_RE.match(path):
        raise VolumeError(f"invalid mount path {path!r}: must be an absolute path")
    normalised = os.path.normpath(path)
    if normalised in {"/", "/dev", "/proc", "/sys"} or normalised.startswith(
        ("/dev/", "/proc/", "/sys/")
    ):
        raise VolumeError(f"refusing to mount a volume at {path!r}")
    return normalised


def _usable_uid_gid(cfg: dict[str, Any]) -> tuple[int, int]:
    settings = volumes_settings(cfg)
    return settings["uid"], settings["gid"]


class Volumes:
    def __init__(self, cfg: dict[str, Any], db: Database, pve: Pve):
        self.cfg = cfg
        self.db = db
        self.pve = pve
        self.settings = volumes_settings(cfg)

    # -- helpers -------------------------------------------------------
    def owner_node(self) -> str:
        """Node that physically holds the volumes root."""
        return self.settings["node"] or self.pve.local_node

    def shared(self) -> bool:
        return bool(self.settings["shared"])

    def default_mount(self) -> str:
        return self.settings["default_mount"]

    def _root(self) -> str:
        root = str(self.settings["root"])
        if not os.path.isdir(root):
            raise VolumeError(
                f"volumes root does not exist: {root}"
                " (create it or fix volumes_root in config)"
            )
        return root

    def _path(self, name: str) -> str:
        return os.path.join(str(self.settings["root"]), name)

    def _volume_row(self, name: str) -> dict[str, Any]:
        volume = self.db.get_volume(name)
        if not volume:
            raise VolumeError(f"unknown volume: {name}")
        return volume

    def _instance(self, name: str) -> dict[str, Any]:
        inst = self.db.get_instance(name)
        if not inst:
            raise VolumeError(
                f"unknown instance: {name} (volume attachment requires an"
                " mvm-managed instance)"
            )
        if not inst.get("node"):
            inst["node"] = self.owner_node()
        return inst

    def _node_of(self, volume: dict[str, Any]) -> str:
        return str(volume.get("node") or self.owner_node())

    @staticmethod
    def _under(root: str, path: str) -> bool:
        """True when ``path`` is ``root`` or lives inside it (after realpath)."""
        try:
            return os.path.commonpath(
                [os.path.realpath(root), os.path.realpath(path)]
            ) == os.path.realpath(root)
        except ValueError:
            return False

    def _adopt_roots(self) -> list[str]:
        roots = [str(self.settings["root"])]
        roots.extend(str(r) for r in self.settings.get("extra_roots") or [])
        return roots

    def _managed(self, path: str) -> bool:
        """A path mvm created and therefore may chown/delete."""
        return self._under(str(self.settings["root"]), path)

    def _check_cross_node(self, volume: dict[str, Any], inst: dict[str, Any]) -> None:
        volume_node = self._node_of(volume)
        inst_node = str(inst.get("node") or self.owner_node())
        if volume_node == inst_node:
            return
        if self.shared():
            return
        raise VolumeError(
            f"volume {volume['name']!r} lives on node {volume_node!r} but instance"
            f" {inst['name']!r} is on node {inst_node!r}; directory volumes are"
            " node-local. Set volumes_shared: true only when volumes_root is a"
            " shared filesystem mounted at the same path on both nodes. mvm will"
            " not move or copy volume data."
        )

    def _chown_for_containers(self, path: str) -> None:
        if not self._managed(path):
            # Registered host data (volumes_extra_roots) keeps its ownership:
            # mvm must not rewrite a dataset the operator shares with the host.
            return
        uid, gid = _usable_uid_gid(self.cfg)
        try:
            os.chown(path, uid, gid)
        except PermissionError:
            raise VolumeError(f"cannot chown {path} to {uid}:{gid}; run as root") from None
        except OSError as exc:
            raise VolumeError(f"cannot chown {path}: {exc}") from exc

    # -- create / list / inspect / remove ------------------------------
    def create(self, name: str) -> dict[str, Any]:
        validate_name(name)
        if self.db.get_volume(name):
            raise VolumeError(f"volume already exists in database: {name}")
        root = self._root()
        path = os.path.join(root, name)
        if os.path.exists(path):
            raise VolumeError(
                f"directory already exists but is not a managed volume: {path}"
            )
        try:
            os.makedirs(path, mode=0o755)
        except OSError as exc:
            raise VolumeError(f"cannot create volume directory {path}: {exc}") from exc
        self._chown_for_containers(path)
        node = self.owner_node()
        self.db.insert_volume(name=name, path=path, node=node)
        self.db.record_op("volume.create", name, "ok", f"path={path} node={node}")
        return {
            "name": name,
            "path": path,
            "node": node,
            "shared": self.shared(),
            "created": True,
        }

    def adopt(self, source: str, *, name: str = "") -> dict[str, Any]:
        """Register an EXISTING directory as a managed volume (no data is copied).

        Intended for data extracted from a retired container that should become
        attachable again. Ownership inside the directory is left untouched.
        """
        root = os.path.realpath(self._root())
        adopt_roots = [os.path.realpath(r) for r in self._adopt_roots()]
        candidate = source
        if not os.path.isabs(candidate):
            candidate = os.path.join(root, candidate)
        path = os.path.realpath(candidate)
        if not any(self._under(allowed, path) for allowed in adopt_roots):
            raise VolumeError(
                "refusing to adopt a path outside the allowed roots"
                f" ({', '.join(adopt_roots)}): {path}"
            )
        if path in adopt_roots:
            # The root holds every volume: adopting it would let one attachment
            # reach all of them, and `volume rm --force` would wipe them all.
            raise VolumeError(f"refusing to adopt a volumes root itself: {path}")
        if not os.path.isdir(path):
            raise VolumeError(f"not a directory: {path}")
        vol_name = validate_name(name or os.path.basename(path))
        if self.db.get_volume(vol_name):
            raise VolumeError(f"volume already exists in database: {vol_name}")
        for existing in self.db.list_volumes():
            other = os.path.realpath(existing["path"])
            if other == path:
                raise VolumeError(
                    f"path already registered as volume '{existing['name']}'"
                )
            if self._under(path, other) or self._under(other, path):
                # Nested volumes alias each other's data (and removing the
                # outer one deletes the inner one).
                raise VolumeError(
                    f"{path} overlaps volume '{existing['name']}' ({other})"
                )
        node = self.owner_node()
        self.db.insert_volume(name=vol_name, path=path, node=node)
        self.db.record_op("volume.adopt", vol_name, "ok", f"path={path} node={node}")
        return {
            "name": vol_name,
            "path": path,
            "node": node,
            "shared": self.shared(),
            "adopted": True,
        }

    def list(self) -> list[dict[str, Any]]:
        attached: dict[str, list[dict[str, str]]] = {}
        for row in self.db.list_attachments():
            attached.setdefault(row["volume"], []).append(
                {"instance": row["instance"], "mount_path": row["mount_path"]}
            )
        out = []
        for volume in self.db.list_volumes():
            entry = dict(volume)
            entry["node"] = self._node_of(volume)
            entry["exists"] = os.path.isdir(volume["path"])
            entry["attachments"] = attached.get(volume["name"], [])
            entry["attached_to"] = [a["instance"] for a in entry["attachments"]]
            entry["mount_path"] = (
                entry["attachments"][0]["mount_path"] if entry["attachments"] else ""
            )
            entry["shared"] = self.shared()
            out.append(entry)
        return out

    def get(self, name: str) -> dict[str, Any]:
        volume = dict(self._volume_row(name))
        volume["node"] = self._node_of(volume)
        volume["exists"] = os.path.isdir(volume["path"])
        volume["shared"] = self.shared()
        volume["attachments"] = self.db.list_attachments_for_volume(name)
        return volume

    def inspect(self, name: str) -> dict[str, Any]:
        volume = self.get(name)
        volume["disk_usage_bytes"] = self._disk_usage(volume["path"])
        if os.path.isdir(volume["path"]):
            try:
                usage = shutil.disk_usage(volume["path"])
                volume["filesystem"] = {
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                }
            except OSError:
                volume["filesystem"] = None
        else:
            volume["filesystem"] = None
        volume["mounts"] = [
            {"instance": row["instance"], "mount_path": row["mount_path"]}
            for row in volume["attachments"]
        ]
        return volume

    def _disk_usage(self, path: str) -> int:
        if not os.path.isdir(path):
            return 0
        try:
            proc = subprocess.run(
                ["du", "-sb", "--", path], capture_output=True, text=True, timeout=20
            )
            if proc.returncode == 0:
                return int(proc.stdout.split()[0])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path):
            for filename in filenames:
                try:
                    total += os.lstat(os.path.join(dirpath, filename)).st_size
                except OSError:
                    continue
        return total

    def remove(self, name: str, *, force: bool = False, keep_directory: bool = False) -> dict[str, Any]:
        volume = self.get(name)
        if volume["attachments"]:
            attached = ", ".join(
                f"{row['instance']}:{row['mount_path']}" for row in volume["attachments"]
            )
            raise VolumeError(f"volume {name} is attached ({attached}); detach it first")
        path = volume["path"]
        removed_directory = False
        managed = self._managed(path)
        # Never delete a root itself, even if an older release let it be adopted.
        is_root = os.path.realpath(path) in {
            os.path.realpath(r) for r in self._adopt_roots()}
        if not keep_directory and managed and not is_root and os.path.isdir(path):
            if os.listdir(path) and not force:
                raise VolumeError(
                    f"volume directory {path} is not empty; re-run with --force to delete data"
                )
            try:
                shutil.rmtree(path)
                removed_directory = True
            except OSError as exc:
                raise VolumeError(f"cannot remove {path}: {exc}") from exc
        self.db.delete_volume(name)
        self.db.record_op(
            "volume.remove",
            name,
            "ok",
            f"path={path} node={volume['node']}"
            f" directory_removed={removed_directory}"
            f" managed={managed}",
        )
        return {
            "name": name,
            "removed": True,
            "directory_removed": removed_directory,
            "managed": managed,
        }

    # -- attach / detach ----------------------------------------------
    def _find_mp(self, node: str, vmid: int, host_path: str,
                 mount_path: str | None = None) -> tuple[str, str] | None:
        conf = self.pve.config(node, vmid)
        for key, raw in conf.items():
            if not re.fullmatch(r"mp\d+", str(key)):
                continue
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                text = str(value)
                parts = text.split(",")
                if parts[0] != host_path:
                    continue
                if mount_path and f"mp={mount_path}" not in parts[1:]:
                    continue
                return str(key), text
        return None

    def _free_mp_slot(self, node: str, vmid: int) -> str:
        conf = self.pve.config(node, vmid)
        for index in range(0, 32):
            if f"mp{index}" not in conf:
                return f"mp{index}"
        raise VolumeError(f"container {vmid} on {node} has no free mount point (mp0..mp31)")

    def _reacquire_gpu_lease(self, inst: dict[str, Any]) -> str | None:
        """Take back the GPU lease that an auto-stop released.

        The lease follows the *running* state (see Provisioner.stop).  A
        stop/apply/start cycle must therefore give the lease back on the stop
        and take it again before booting, exactly like Provisioner.start().
        """
        gpu_id = str(inst.get("gpu_id") or "")
        if not gpu_id:
            return None
        name = str(inst["name"])
        if self.db.has_lease(gpu_id, name):
            return gpu_id
        # The instance gets back the lease it had, reservation included, under
        # the same rules as Provisioner.start(): another exclusive holder, or a
        # reservation that no longer fits, is a refusal.
        mode = gpu_mod.lease_mode(self.cfg, inst.get("gpu_mode"))
        mem_mb = int(inst.get("gpu_mem_mb") or 0)
        try:
            self.db.acquire_lease(
                gpu_id, name, mode, mem_mb=mem_mb,
                validate=gpu_mod.lease_validator(self.cfg, self.pve, gpu_id, name,
                                                 mode, mem_mb),
            )
        except (DbError, gpu_mod.GpuError) as exc:
            raise VolumeError(f"cannot restart {name}: {exc}") from exc
        self.db.record_op(
            "gpu.lease.acquire", gpu_id, "ok", f"instance={name} (on auto-start)"
        )
        return gpu_id

    def _cycle(self, inst: dict[str, Any], *, what: str, apply, rollback,
               no_restart: bool) -> dict[str, Any]:
        """Run apply() on the container, cycling it if it is running."""
        node = str(inst.get("node") or self.owner_node())
        vmid = int(inst["vmid"])
        state = self.pve.status(node, vmid)
        if state != "running":
            apply()
            return {
                "instance": inst["name"],
                "node": node,
                "vmid": vmid,
                "restarted": False,
                "state": "stopped",
            }
        if no_restart:
            raise VolumeError(
                f"{what} requires stopping {inst['name']} (vmid {vmid} on {node})"
                " because PVE cannot hot-apply mount points; re-run without"
                " --no-restart to stop/apply/start automatically"
            )
        self.pve.stop(node, vmid)
        self.db.update_instance_state(inst["name"], "stopped")
        # A stopped guest cannot use the GPU: hand the lease back, start()
        # takes it again before booting (same rule as Provisioner.stop/start).
        released = self.db.release_leases_for_instance(inst["name"])
        if released:
            self.db.record_op(
                "gpu.lease.release", inst["name"], "ok",
                f"released on auto-stop for {what} ({released} lease(s))",
            )
        self.db.record_op(
            "instance.stop", inst["name"], "ok",
            f"auto-stop on {node} for {what}"
            + (f" gpu_leases_released={released}" if released else ""),
        )
        try:
            apply()
        except Exception:
            # Config was not changed (or the call failed atomically): bring the
            # container back up before propagating the error.
            try:
                self._reacquire_gpu_lease(inst)
                self.pve.start(node, vmid)
                self.db.update_instance_state(inst["name"], "running")
            except (PveError, VolumeError):
                pass
            raise
        self._reacquire_gpu_lease(inst)
        try:
            self.pve.start(node, vmid)
        except PveError as start_exc:
            self.db.release_leases_for_instance(inst["name"])
            try:
                rollback()
            except Exception as rollback_exc:  # noqa: BLE001
                raise VolumeError(
                    f"{what}: {inst['name']} failed to start ({start_exc}) and the"
                    f" config rollback also failed ({rollback_exc}); the container"
                    " is left stopped and needs manual attention"
                ) from start_exc
            try:
                self._reacquire_gpu_lease(inst)
                self.pve.start(node, vmid)
            except (PveError, VolumeError) as second_exc:
                raise VolumeError(
                    f"{what}: {inst['name']} failed to start ({start_exc}); config"
                    f" was rolled back but the restart also failed ({second_exc})"
                ) from start_exc
            self.db.update_instance_state(inst["name"], "running")
            raise VolumeError(
                f"{what}: {inst['name']} failed to start with the new config"
                f" ({start_exc}); the config was rolled back and the container was"
                " restarted"
            ) from start_exc
        self.db.update_instance_state(inst["name"], "running")
        self.db.record_op(
            "instance.start", inst["name"], "ok", f"auto-start on {node} after {what}"
        )
        return {
            "instance": inst["name"],
            "node": node,
            "vmid": vmid,
            "restarted": True,
            "state": "running",
        }

    def attach(self, name: str, instance: str, mount_path: str | None = None,
               *, no_restart: bool = False, shared: bool = False) -> dict[str, Any]:
        validate_name(name)
        volume = self.get(name)
        if not volume["exists"]:
            raise VolumeError(f"volume directory is missing on disk: {volume['path']}")
        inst = self._instance(instance)
        self._check_cross_node(volume, inst)
        target_mount = validate_mount_path(mount_path or self.default_mount())

        existing = [
            row for row in self.db.list_attachments_for_volume(name)
            if row["instance"] != instance
        ]
        if self.db.get_attachment(name, instance):
            raise VolumeError(f"volume {name} is already attached to {instance}")
        moved_from: list[dict[str, Any]] = []
        if shared:
            # Shared mode: leave any other attachments in place; several
            # containers mount the same host directory at once.
            moved_from = []
        else:
            for row in existing:
                # Move semantics: detach from the previous instance(s) first.
                moved_from.append(self.detach(name, row["instance"], no_restart=no_restart))

        self._chown_for_containers(volume["path"])
        node = str(inst.get("node") or self.owner_node())
        vmid = int(inst["vmid"])
        conf = self.pve.config(node, vmid)
        for key, raw in conf.items():
            if not re.fullmatch(r"mp\d+", str(key)):
                continue
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                if f"mp={target_mount}" in str(value).split(","):
                    raise VolumeError(
                        f"mount path {target_mount} is already used by {key} on"
                        f" {instance}; detach that volume first or choose another"
                        " --path"
                    )
        slot = self._free_mp_slot(node, vmid)
        option = f"{volume['path']},mp={target_mount}"
        argv = ["pct", "set", str(vmid), f"--{slot}", option] if self.pve.is_local(node) else [
            "pvesh", "set", f"/nodes/{node}/lxc/{vmid}/config", f"--{slot}", option,
        ]
        cycle = self._cycle(
            inst,
            what=f"attach volume {name} at {target_mount}",
            apply=lambda: self.pve.set(node, vmid, [(f"--{slot}", option)]),
            rollback=lambda: self.pve.set(node, vmid, [], delete=[slot]),
            no_restart=no_restart,
        )
        self.db.insert_attachment(
            volume=name, instance=instance, mount_path=target_mount, shared=shared
        )
        self.db.record_op(
            "volume.attach",
            name,
            "ok",
            f"instance={instance} node={node} vmid={vmid} {slot} {target_mount}"
            f" restarted={cycle['restarted']} argv={shell_join(argv)}",
        )
        return {
            "volume": name,
            "instance": instance,
            "node": node,
            "vmid": vmid,
            "mount_path": target_mount,
            "mp": slot,
            "restarted": cycle["restarted"],
            "moved_from": moved_from,
            "shared": shared,
            "pct": {"mp": slot, "host_path": volume["path"]},
        }

    def detach(self, name: str, instance: str | None = None,
               *, no_restart: bool = False) -> dict[str, Any]:
        volume = self.get(name)
        attachments = self.db.list_attachments_for_volume(name)
        if not attachments:
            raise VolumeError(f"volume {name} is not attached to any instance")
        if instance:
            if not self.db.get_attachment(name, instance):
                raise VolumeError(f"volume {name} is not attached to {instance}")
            target = [row for row in attachments if row["instance"] == instance][0]
        elif len(attachments) == 1:
            target = attachments[0]
        else:
            owners = ", ".join(row["instance"] for row in attachments)
            raise VolumeError(
                f"volume {name} is attached to multiple instances ({owners});"
                " specify which one to detach"
            )
        inst = self._instance(target["instance"])
        self._check_cross_node(volume, inst)
        node = str(inst.get("node") or self.owner_node())
        vmid = int(inst["vmid"])
        found = self._find_mp(node, vmid, volume["path"], target["mount_path"])
        if not found:
            raise VolumeError(
                f"volume {name} is recorded as attached to {inst['name']} but no"
                f" matching mp entry exists on {node} (vmid {vmid}); run reconcile"
            )
        slot, raw_value = found
        cycle = self._cycle(
            inst,
            what=f"detach volume {name}",
            apply=lambda: self.pve.set(node, vmid, [], delete=[slot]),
            rollback=lambda: self.pve.set(node, vmid, [(f"--{slot}", raw_value)]),
            no_restart=no_restart,
        )
        self.db.delete_attachment(name, target["instance"])
        self.db.record_op(
            "volume.detach",
            name,
            "ok",
            f"instance={target['instance']} node={node} vmid={vmid} {slot}"
            f" restarted={cycle['restarted']}",
        )
        return {
            "volume": name,
            "instance": target["instance"],
            "node": node,
            "vmid": vmid,
            "mount_path": target["mount_path"],
            "mp": slot,
            "restarted": cycle["restarted"],
            "detached": True,
        }

    # -- compatibility helpers ----------------------------------------
    def _volume_path(self, name: str) -> str:
        return self._path(name)

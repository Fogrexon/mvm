"""Cua Spaces: one Space == one Proxmox LXC.

A Space is created from the template container of an image digest (see
``images.py``) as a linked clone, gets the cua ``env-token`` it must present to
``cua-spacesd`` before the guest boots, and is reported ready once
``cua-spacesd`` answers on the guest's IP.

Ownership follows the same rules as instances: a Space must be recorded in the
database to be destroyed, VMIDs come from ``vmid_pool`` and are claimed
atomically, and every mutation is appended to ``operations``.

v1 is local-node only: cloning, ``pct mount`` and ``pct exec`` have no remote
API equivalent, so a Space is placed on the node mvm runs on.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import socket
import subprocess
import time
from typing import Any, Sequence

from .config import spaces_settings, volumes_settings
from .db import Database
from .images import ImageError, Images
from .pve import PCT, Pve, PveError, shell_join

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,37}$")
# Proxmox locks the template container while it clones from it, so parallel
# `create` calls must take turns.  One clone takes about a second, so a lock is
# cheaper than spreading copies of the template around.
CLONE_LOCK_PATH = "/var/lock/mvm-space-clone.lock"
MIB = 1024 * 1024


class SpaceError(RuntimeError):
    pass


class SpaceNotFound(SpaceError):
    """No such Space in the mvm database (the provider maps this to not_found)."""


def validate_space_name(name: str) -> str:
    if not _NAME_RE.match(name or ""):
        raise SpaceError(
            f"invalid space name {name!r}: lowercase letters, digits and '-' only,"
            " max 38 chars, must start with a letter or digit"
        )
    return name


class Spaces:
    def __init__(self, cfg: dict[str, Any], db: Database, pve: Pve,
                 images: Images | None = None, log: Any = None):
        self.cfg = cfg
        self.db = db
        self.pve = pve
        self.settings = spaces_settings(cfg)
        self.images = images or Images(cfg, db, pve)
        self.log = log or (lambda _message: None)

    # -- helpers -------------------------------------------------------
    def _hostname(self, name: str) -> str:
        return f"{self.settings['hostname_prefix']}{name}"

    def _port(self) -> int:
        return int(self.settings["spacesd_port"])

    def _endpoints(self, host: str | None) -> dict[str, Any] | None:
        if not host:
            return None
        return {"host": host, "ports": {str(self._port()): self._port()}}

    @contextlib.contextmanager
    def _clone_lock(self):
        directory = os.path.dirname(CLONE_LOCK_PATH)
        os.makedirs(directory, exist_ok=True)
        handle = os.open(CLONE_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)

    def _clone_space(self, template_vmid: int, vmid: int, hostname: str) -> None:
        """Clone the template, one at a time, and wait out a Proxmox lock."""
        deadline = time.time() + 240
        while True:
            try:
                with self._clone_lock():
                    try:
                        self.pve.run(
                            [PCT, "clone", str(template_vmid), str(vmid),
                             "--hostname", hostname, "--full", "0"],
                            timeout=300,
                        )
                        return
                    except PveError as exc:
                        if "Linked clone" in str(exc):
                            self.log("linked clone unavailable; copying the"
                                     " template in full")
                            self.pve.run(
                                [PCT, "clone", str(template_vmid), str(vmid),
                                 "--hostname", hostname, "--full", "1"],
                                timeout=900,
                            )
                            return
                        raise
            except PveError as exc:
                if "locked" not in str(exc).lower():
                    raise
                if time.time() > deadline:
                    raise SpaceError(
                        f"template {template_vmid} stayed locked for 4 minutes;"
                        f" another operation holds it: {exc}"
                    ) from exc
                time.sleep(1.0)

    # -- host directories mounted into the Space -----------------------
    def _volume_root(self) -> str:
        return str(volumes_settings(self.cfg)["root"])

    def _volume_path(self, volume: str) -> str:
        return os.path.join(self._volume_root(), volume)

    def _prepare_volume(self, volume: str, *, create: bool = True) -> str:
        """Resolve the host directory and give it the unprivileged mapping.

        ``create=False`` (attaching to an existing Space) refuses a name that
        does not exist instead of silently making an empty directory.
        """
        registered = self.db.get_volume(volume)
        path = str(registered["path"]) if registered else self._volume_path(volume)
        if create:
            os.makedirs(path, exist_ok=True)
        elif not os.path.isdir(path):
            raise SpaceError(
                f"no volume directory {path}: create it with `mvm volume create"
                f" {volume}` or `mvm space create --volume {volume}` first"
            )
        settings = volumes_settings(self.cfg)
        try:
            os.chown(path, int(settings["uid"]), int(settings["gid"]))
        except OSError as exc:
            self.log(f"chown {path} failed: {exc}")
        return path

    def _free_mp_slot(self, vmid: int) -> str:
        conf = self.pve.config(self.pve.local_node, int(vmid))
        for index in range(32):
            if f"mp{index}" not in conf:
                return f"mp{index}"
        raise SpaceError(
            f"space guest {vmid} has no free mount point (mp0..mp31)")

    def _attach_mp(self, vmid: int, host_path: str, mount_path: str, *,
                   ro: bool = False) -> str:
        slot = self._free_mp_slot(vmid)
        option = f"{host_path},mp={mount_path}" + (",ro=1" if ro else "")
        self.pve.set(self.pve.local_node, int(vmid), [(f"--{slot}", option)])
        return slot

    def _requested_volumes(self, name: str,
                           volumes: Sequence[Any] | None) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = []
        for item in volumes or []:
            if isinstance(item, str):
                volume, _, mount = item.partition(":")
                items.append((volume, mount or str(self.settings["volume_mount"])))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                items.append((str(item[0]), str(item[1])))
        if not items and self.settings["volume_per_space"]:
            items.append((f"spaces/{name}", str(self.settings["volume_mount"])))
        return items

    def _used_vmids(self) -> set[int]:
        used: set[int] = set()
        used.update(int(row["vmid"]) for row in self.db.list_instances())
        used.update(int(row["vmid"]) for row in self.db.list_spaces())
        used.update(self.db.list_reserved_vmids())
        used.update(self.db.list_template_vmids())
        try:
            used.update(int(g["vmid"]) for g in self.pve.cluster_guests())
        except PveError:
            pass
        return used

    def _allocate_vmid(self, name: str) -> int:
        start = int(self.cfg["vmid_pool"]["start"])
        end = int(self.cfg["vmid_pool"]["end"])
        for vmid in range(start, end + 1):
            if vmid in self._used_vmids():
                continue
            if self.db.reserve_vmid(vmid, f"space:{name}"):
                return vmid
        raise SpaceError(
            f"no free vmid in pool {start}-{end}; destroy an instance or space,"
            " or widen vmid_pool"
        )

    @staticmethod
    def _tcp_ready(host: str, port: int, timeout: float = 2.0) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _guest_ip(self, vmid: int) -> str | None:
        try:
            proc = self.pve.run(
                [PCT, "exec", str(int(vmid)), "--", "ip", "-4", "-o", "addr",
                 "show", "dev", "eth0"],
                check=False, timeout=20,
            )
        except PveError:
            return None
        match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", proc.stdout or "")
        return match.group(1) if match else None

    def _write_token(self, vmid: int, token: str) -> None:
        """Put the spacesd token in the guest *before* it boots.

        ``pct exec`` needs a running guest, and the token must exist before
        ``cua-spacesd`` starts, so the stopped rootfs is mounted and the file is
        written with the unprivileged mapping applied (guest uid/gid 1000 ->
        host 100000+1000).
        """
        mount_path = f"/var/lib/lxc/{int(vmid)}/rootfs"
        mounted_here = False
        try:
            self.pve.run([PCT, "mount", str(int(vmid))], timeout=120)
            mounted_here = True
        except PveError:
            mounted_here = False
        try:
            if not os.path.isdir(os.path.join(mount_path, "etc")):
                raise SpaceError(
                    f"cannot write the spacesd token: {mount_path} is not a"
                    " mounted container rootfs"
                )
            cua_dir = os.path.join(mount_path, "etc", "cua")
            os.makedirs(cua_dir, exist_ok=True)
            os.chmod(cua_dir, 0o755)
            target = os.path.join(cua_dir, "env-token")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(token + "\n")
            os.chmod(target, 0o600)
            uid = 100000 + int(self.settings["desktop_uid"])
            gid = 100000 + int(self.settings["desktop_uid"])
            try:
                os.chown(target, uid, gid)
            except OSError:
                pass
        finally:
            if mounted_here:
                self.pve.run([PCT, "unmount", str(int(vmid))], check=False)
            try:
                os.chmod(f"/var/lib/lxc/{int(vmid)}", 0o755)
            except OSError:
                pass

    def _kick_dhcp(self, vmid: int) -> None:
        """Ask the guest to retry DHCP after a crowded simultaneous boot."""
        try:
            self.pve.exec(self.pve.local_node, int(vmid),
                          ["systemctl", "restart", "systemd-networkd"],
                          timeout=30)
        except PveError as exc:
            self.log(f"space guest {vmid}: DHCP retry failed: {exc}")

    def _wait_ready(self, vmid: int, deadline: float) -> str:
        last_error = ""
        next_kick = time.time() + 20
        kicks = 0
        no_ip_since: float | None = None
        while time.time() < deadline:
            try:
                status = self.pve.status(self.pve.local_node, vmid)
            except PveError as exc:
                last_error = str(exc)
                status = "unknown"
            if status == "running":
                ip = self._guest_ip(vmid)
                if ip and self._tcp_ready(ip, self._port()):
                    return ip
                last_error = f"spacesd not answering yet (ip={ip or '-'})"
                # Many guests booting at once can lose the DHCP race; nudge
                # systemd-networkd a couple of times instead of giving up.
                if not ip:
                    if no_ip_since is None:
                        no_ip_since = time.time()
                    elif kicks >= 3 and time.time() - no_ip_since > 60:
                        raise SpaceError(
                            f"space guest {vmid} got no DHCP address after"
                            " 3 retries (60s). The DHCP pool may be exhausted"
                            " or firewalled; check the DHCP server, or give"
                            " spaces a static address."
                        )
                else:
                    no_ip_since = None
                if not ip and kicks < 3 and time.time() >= next_kick:
                    self.log(f"space guest {vmid}: no IP yet, retrying DHCP")
                    self._kick_dhcp(vmid)
                    kicks += 1
                    next_kick = time.time() + 20
            time.sleep(2)
        raise SpaceError(
            f"space guest {vmid} did not become ready in time: {last_error}"
        )

    # -- storage lineage -----------------------------------------------
    def _thin_usage(self) -> dict[str, dict[str, Any]]:
        """Per-LV thin usage: how much a clone really costs.

        One ``lvs`` call for the whole node; a Space cloned from a template only
        stores its own writes, so "16G" is a ceiling, not a cost.
        """
        try:
            proc = self.pve.run(
                ["lvs", "--noheadings", "--separator", ",",
                 "-o", "lv_name,lv_size,data_percent,origin"],
                check=False, timeout=30,
            )
        except PveError:
            return {}
        usage: dict[str, dict[str, Any]] = {}
        for line in (proc.stdout or "").splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 4:
                continue
            name = parts[0]
            size = parts[1].rstrip("gG")
            try:
                used_percent = float(parts[2] or 0)
            except ValueError:
                used_percent = 0.0
            try:
                size_gb = float(size)
            except ValueError:
                size_gb = 0.0
            usage[name] = {
                "lv": name,
                "size_gb": round(size_gb, 1),
                "used_percent": round(used_percent, 1),
                "used_gb": round(size_gb * used_percent / 100.0, 2),
                "origin": parts[3] or "",
            }
        return usage

    @staticmethod
    def _rootfs_of(node: str, vmid: int, pve: Pve) -> dict[str, Any] | None:
        """Rootfs volume id, storage and the LV name behind it (from the config)."""
        try:
            conf = pve.config(node, int(vmid))
        except PveError:
            return None
        raw = conf.get("rootfs")
        if not isinstance(raw, str) or ":" not in raw:
            return None
        volid, _, options = raw.partition(",")
        storage, _, volume = volid.partition(":")
        lv = volume.split("/")[-1] if "/" in volume else volume
        size = ""
        for part in options.split(","):
            if part.startswith("size="):
                size = part.split("=", 1)[1]
        return {"volid": volid, "storage": storage, "lv": lv, "size": size}

    # -- views ---------------------------------------------------------
    def _row_to_view(self, row: dict[str, Any], *, live_status: str | None = None,
                     ) -> dict[str, Any]:
        endpoints = None
        if row.get("endpoints"):
            try:
                endpoints = json.loads(row["endpoints"])
            except (TypeError, ValueError):
                endpoints = None
        return {
            "name": row["name"],
            "status": live_status or row["status"],
            "vmid": int(row["vmid"]),
            "node": row["node"],
            "hostname": row.get("hostname") or "",
            "image": {
                "reference": row["image_ref"],
                "digest": row["image_digest"],
                "os": "linux",
                "arch": "amd64",
                "spacesd": True,
            },
            "cpus": int(row["cpus"]),
            "memory_mb": int(row["memory_mb"]),
            "disk_gb": int(row["disk_gb"]) if row.get("disk_gb") else None,
            "endpoints": endpoints,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "error": row.get("error") or "",
            "template": self._template_view(row),
            "rootfs": self._rootfs_view(row),
            "volumes": [
                {"volume": item["volume"], "mount_path": item["mount_path"]}
                for item in self.db.list_space_volumes(row["name"])
            ],
            "published": bool(row.get("published")),
            "relay": (
                {
                    "space": row.get("relay_ref") or "",
                    "url": row.get("relay_url") or "",
                }
                if row.get("relay_ref")
                else None
            ),
        }

    def _template_view(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """The template container this Space was cloned from."""
        vmid = row.get("template_vmid")
        if not vmid:
            return None
        image = self.db.get_space_image_by_template(int(vmid)) or {}
        rootfs = self._rootfs_of(str(row["node"]), int(vmid), self.pve) or {}
        usage = self._thin_usage().get(rootfs.get("lv", ""), {})
        return {
            "vmid": int(vmid),
            "image_digest": image.get("digest") or row.get("image_digest") or "",
            "image_reference": image.get("reference") or row.get("image_ref") or "",
            "storage": rootfs.get("storage") or "",
            "lv": rootfs.get("lv") or "",
            "size": rootfs.get("size") or "",
            "used_gb": usage.get("used_gb"),
            "known": bool(image),
        }

    def _rootfs_view(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """This Space's own disk: storage, LV, and how much it really uses."""
        rootfs = self._rootfs_of(str(row["node"]), int(row["vmid"]), self.pve)
        if not rootfs:
            return None
        usage = self._thin_usage().get(rootfs["lv"], {})
        return {
            **rootfs,
            "used_percent": usage.get("used_percent"),
            "used_gb": usage.get("used_gb"),
            "origin": usage.get("origin") or "",
            "linked": bool(usage.get("origin")),
        }

    def _live_status(self, row: dict[str, Any]) -> str | None:
        try:
            return self.pve.status(str(row["node"]), int(row["vmid"]))
        except PveError:
            return None

    def list(self) -> list[dict[str, Any]]:
        rows = self.db.list_spaces()
        return [self._row_to_view(row, live_status=self._live_status(row))
                for row in rows]

    def get(self, name: str) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        view = self._row_to_view(row, live_status=self._live_status(row))
        if not view["endpoints"] and view["status"] == "running":
            ip = self._guest_ip(int(row["vmid"]))
            view["endpoints"] = self._endpoints(ip)
        return view

    def endpoint(self, name: str) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        endpoints = self._endpoints(self._guest_ip(int(row["vmid"])))
        if not endpoints:
            raise SpaceError(f"space {name} has no reachable endpoint yet")
        return endpoints

    # -- lifecycle -----------------------------------------------------
    def create(
        self,
        name: str,
        *,
        image: str | None = None,
        cpus: int | None = None,
        memory_mb: int | None = None,
        disk_gb: int | None = None,
        env: dict[str, str] | None = None,
        volumes: Sequence[Any] | None = None,
        ports: Sequence[int] | None = None,
        ready_timeout_secs: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        validate_space_name(name)
        settings = self.settings
        if not settings["enabled"]:
            raise SpaceError("spaces.enabled is false in the mvm config")
        if self.db.get_space(name):
            raise SpaceError(f"space {name!r} already exists (owned by mvm)")
        hostname = self._hostname(name)
        for guest in self.pve.cluster_guests():
            if guest.get("name") == hostname:
                raise SpaceError(
                    f"a container named {hostname!r} already exists on node"
                    f" {guest['node']} (vmid {guest['vmid']})"
                )

        effective_cpus = int(cpus or settings["default_cpus"])
        effective_memory = int(memory_mb or settings["default_memory_mb"])
        effective_disk = int(disk_gb or settings["default_disk_gb"])
        if effective_cpus < 1 or effective_cpus > int(settings["max_cpus"]):
            raise SpaceError(
                f"cpus must be 1..{settings['max_cpus']}, got {effective_cpus}"
            )
        if (effective_memory < 256
                or effective_memory > int(settings["max_memory_mb"])):
            raise SpaceError(
                f"memory_mb must be 256..{settings['max_memory_mb']},"
                f" got {effective_memory}"
            )
        port = self._port()
        requested_ports = [int(p) for p in (ports or [port])]
        if requested_ports and port not in requested_ports:
            raise SpaceError(
                f"this runtime publishes only cua-spacesd's port {port};"
                f" got {requested_ports}"
            )

        node = self.pve.local_node
        timeout = int(ready_timeout_secs or settings["ready_timeout_secs"])

        if dry_run:
            # A dry run must not pull or convert an image: report the image that
            # would be used and whether its template already exists.
            reference = (image or settings["default_image"]).strip()
            known = self.db.get_space_image_by_reference(reference)
            planned_template = (known or {}).get("template_vmid", "<built on create>")
            return {
                "dry_run": True,
                "name": name,
                "hostname": hostname,
                "node": node,
                "image": reference,
                "image_digest": (known or {}).get("digest", "<resolved on create>"),
                "template_vmid": planned_template,
                "cpus": effective_cpus,
                "memory_mb": effective_memory,
                "disk_gb": effective_disk,
                "start": True,
                "commands": [
                    shell_join([PCT, "clone", str(planned_template), "<vmid>",
                                "--hostname", hostname, "--full", "0"])
                    + "      # linked clone (falls back to --full 1)",
                    shell_join([PCT, "set", "<vmid>", "--cores",
                                str(effective_cpus), "--memory",
                                str(effective_memory), "--swap", "0"]),
                    (shell_join([PCT, "set", "<vmid>", "--nameserver",
                                 str(settings["nameserver"])])
                     if settings.get("nameserver") else
                     "# no spaces.nameserver configured (guest inherits the host"
                     " resolv.conf)"),
                    *[shell_join([PCT, "set", "<vmid>", "--mp0",
                                  f"{self._volume_path(v)},{'mp='}{m}"])
                      for v, m in self._requested_volumes(name, volumes)],
                    shell_join([PCT, "mount", "<vmid>"]),
                    "# write /etc/cua/env-token (0600, chown 100000+uid)",
                    shell_join([PCT, "unmount", "<vmid>"]),
                    shell_join([PCT, "start", "<vmid>"]),
                    f"# wait up to {timeout}s for {port}/tcp on the guest IP",
                ],
            }

        image_row = self.images.ensure(image)
        token = str((env or {}).get("CUA_ENV_TOKEN") or "") or secrets.token_hex(32)
        template_vmid = int(image_row["template_vmid"])
        vmid = self._allocate_vmid(name)
        try:
            # A template container created with `pct template` is backed by
            # base-<vmid>-disk-0 and clones are linked (~1s, no disk copy).
            # Proxmox locks the template for the duration of a clone, so this
            # serializes concurrent creates and waits out other locks.
            self._clone_space(int(template_vmid), int(vmid), hostname)
            # Record ownership *before* configuring/booting, so a crash or a
            # service restart can never leave a booted container unowned.
            self.db.insert_space(
                name=name,
                vmid=vmid,
                node=node,
                hostname=hostname,
                image_ref=str(image_row["reference"]),
                image_digest=str(image_row["digest"]),
                template_vmid=template_vmid,
                cpus=effective_cpus,
                memory_mb=effective_memory,
                disk_gb=effective_disk,
                status="provisioning",
            )
            self.pve.set(node, vmid, [
                ("--cores", str(effective_cpus)),
                ("--memory", str(effective_memory)),
                ("--swap", "0"),
                ("--features", "nesting=1,keyctl=1"),
                ("--onboot", "0"),
                ("--description",
                 f"mvm cua space name={name} image={image_row['reference']}"
                 f" digest={image_row['digest']}"),
            ])
            nameserver = str(settings.get("nameserver") or "")
            if nameserver or settings.get("searchdomain"):
                extra = []
                if nameserver:
                    extra.extend(["--nameserver", nameserver])
                if settings.get("searchdomain"):
                    extra.extend(["--searchdomain", str(settings["searchdomain"])])
                try:
                    self.pve.run([PCT, "set", str(vmid), *extra], timeout=120)
                except PveError as exc:
                    self.log(f"nameserver set skipped: {exc}")
            attached: list[dict[str, Any]] = []
            for volume, mount in self._requested_volumes(name, volumes):
                path = self._prepare_volume(volume)
                slot = self._attach_mp(vmid, path, mount)
                self.db.insert_space_volume(space=name, volume=volume,
                                            mount_path=mount)
                attached.append({"volume": volume, "mount_path": mount,
                                 "mp": slot})
            if attached:
                self.log(f"space {name}: mounted "
                         + ", ".join(f"{a['volume']}->{a['mount_path']}"
                                     for a in attached))
            if effective_disk > int(settings["template_disk_gb"]):
                try:
                    self.pve.run(
                        [PCT, "resize", str(vmid), "rootfs", f"{effective_disk}G"],
                        timeout=300,
                    )
                except PveError as exc:
                    self.log(f"resize skipped: {exc}")
            self._write_token(vmid, token)
            # `pct mount` leaves /var/lib/lxc/<vmid> at 0700, and an
            # unprivileged LXC cannot start from a directory its mapped root
            # cannot traverse: make it world-searchable before booting.
            try:
                os.chmod(f"/var/lib/lxc/{int(vmid)}", 0o755)
            except OSError as exc:
                self.log(f"chmod /var/lib/lxc/{vmid} failed: {exc}")
            self.pve.start(node, vmid)
            deadline = time.time() + timeout
            ip = self._wait_ready(vmid, deadline)
            endpoints = self._endpoints(ip)
            self.db.update_space(name, status="running",
                                 endpoints=json.dumps(endpoints) if endpoints else "",
                                 error="")
            self.db.record_op(
                "space-create", name, "ok",
                f"vmid={vmid} node={node} image={image_row['digest']}",
            )
            row = self.db.get_space(name)
            assert row is not None
            return self._row_to_view(row, live_status="running")
        except Exception as exc:  # noqa: BLE001 - keep ownership, then re-raise
            row = self.db.get_space(name)
            if row:
                self.db.update_space(name, status="error",
                                     error=str(exc)[:2000])
                self.db.record_op("space-create", name, "error",
                                  f"vmid={vmid} {exc}")
            raise
        finally:
            if not self.db.get_space(name):
                self.db.release_vmid(vmid)

    def start(self, name: str) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        self.pve.start(str(row["node"]), int(row["vmid"]))
        deadline = time.time() + int(self.settings["ready_timeout_secs"])
        try:
            ip = self._wait_ready(int(row["vmid"]), deadline)
        except SpaceError:
            ip = None
        endpoints = self._endpoints(ip)
        self.db.update_space(name, status="running",
                             endpoints=json.dumps(endpoints) if endpoints else "")
        try:
            action = self._autogrow_one(row)
            if action:
                self.log(f"space {name}: autogrow {action['from_gb']}G"
                         f" -> {action['to_gb']}G (used {action['used_percent']}%)")
        except (SpaceError, PveError) as exc:
            self.log(f"space {name}: autogrow skipped: {exc}")
        if row.get("published"):
            # The relay drops a Space's tunnel when it stops; publish it again.
            try:
                self._publish(name, row, republish=True)
            except (SpaceError, OSError, ValueError, subprocess.SubprocessError) as exc:
                self.log(f"space {name}: relay republish failed: {exc}")
        return self.get(name)

    def stop(self, name: str) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        self.pve.stop(str(row["node"]), int(row["vmid"]))
        self.db.update_space(name, status="stopped")
        return self.get(name)

    def delete(self, name: str, *, force: bool = True) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        node = str(row["node"])
        vmid = int(row["vmid"])
        try:
            status = self.pve.status(node, vmid)
            if status == "running":
                self.pve.stop(node, vmid)
        except PveError:
            pass
        self.pve.destroy(node, vmid, force=force)
        volumes = self.db.list_space_volumes(name)
        if not self.settings["volume_keep_on_delete"]:
            for item in volumes:
                volume = str(item["volume"])
                if not volume.startswith("spaces/"):
                    continue  # never delete a hand-made volume automatically
                path = self._volume_path(volume)
                try:
                    if os.path.isdir(path) and not os.listdir(path):
                        os.rmdir(path)
                except OSError as exc:
                    self.log(f"space {name}: cannot remove {path}: {exc}")
        self.db.delete_space_volumes(name)
        self.db.delete_space(name)
        self.db.release_vmid(vmid)
        self.db.record_op("space-delete", name, "ok", f"vmid={vmid} node={node}")
        return {"name": name, "vmid": vmid, "deleted": True}

    # -- disk growth ---------------------------------------------------
    def _guest_usage(self, vmid: int) -> dict[str, Any] | None:
        """`df -kP /` inside the guest (POSIX output, no locale surprises)."""
        result = self.pve.exec(self.pve.local_node, int(vmid),
                               ["df", "-kP", "/"], timeout=30)
        if result.get("returncode") != 0:
            return None
        lines = [line for line in (result.get("stdout") or "").splitlines()
                 if line.strip()]
        if len(lines) < 2:
            return None
        parts = lines[-1].split()
        if len(parts) < 6:
            return None
        try:
            return {
                "size_kb": int(parts[1]),
                "used_kb": int(parts[2]),
                "avail_kb": int(parts[3]),
                "used_percent": int(str(parts[4]).rstrip("%")),
            }
        except ValueError:
            return None

    def resize(self, name: str, *, disk_gb: int | None = None,
               grow_gb: int | None = None, dry_run: bool = False) -> dict[str, Any]:
        """Grow a Space's rootfs. Growth is online and takes about a second."""
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        current = int(row.get("disk_gb") or self.settings["template_disk_gb"])
        if disk_gb is not None:
            target = int(disk_gb)
        elif grow_gb:
            target = current + int(grow_gb)
        else:
            raise SpaceError("resize needs --disk <GB> or --grow <GB>")
        if target <= current:
            raise SpaceError(
                f"space {name} is {current}G; a Space disk cannot shrink"
                f" (asked for {target}G)"
            )
        if target > int(self.settings["max_disk_gb"]):
            raise SpaceError(
                f"{target}G is above spaces.max_disk_gb="
                f"{self.settings['max_disk_gb']}G; raise it in the mvm config first"
            )
        status = self.pve.status(str(row["node"]), int(row["vmid"]))
        if dry_run:
            return {"dry_run": True, "name": name, "vmid": int(row["vmid"]),
                    "status": status, "from_gb": current, "to_gb": target}
        self.pve.run(
            [PCT, "resize", str(int(row["vmid"])), "rootfs", f"{target}G"],
            timeout=600,
        )
        self.db.update_space(name, disk_gb=target)
        self.db.record_op("space-resize", name, "ok",
                          f"rootfs {current}G->{target}G (status={status})")
        return self.get(name)

    def _autogrow_one(self, row: dict[str, Any], *, dry_run: bool = False
                      ) -> dict[str, Any] | None:
        settings = self.settings["autogrow"]
        if self.pve.status(str(row["node"]), int(row["vmid"])) != "running":
            return None
        usage = self._guest_usage(int(row["vmid"]))
        if not usage:
            return None
        threshold = 100 - int(settings["min_free_percent"])
        if usage["used_percent"] < threshold:
            return None
        current = int(row.get("disk_gb") or self.settings["template_disk_gb"])
        target = min(current + int(settings["step_gb"]),
                     int(self.settings["max_disk_gb"]))
        if target <= current:
            return None
        action = {
            "name": row["name"],
            "from_gb": current,
            "to_gb": target,
            "used_percent": usage["used_percent"],
            "avail_kb": usage["avail_kb"],
        }
        if dry_run:
            return action
        self.resize(str(row["name"]), disk_gb=target)
        return action

    def autogrow(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Grow every running Space whose free space dropped below the threshold."""
        actions: list[dict[str, Any]] = []
        for row in self.db.list_spaces():
            try:
                action = self._autogrow_one(row, dry_run=dry_run)
            except (SpaceError, PveError) as exc:
                self.log(f"autogrow {row['name']}: {exc}")
                continue
            if action:
                actions.append(action)
        return {"dry_run": dry_run, "actions": actions,
                "min_free_percent": int(self.settings["autogrow"]["min_free_percent"]),
                "step_gb": int(self.settings["autogrow"]["step_gb"])}

    # -- Cua relay publication -----------------------------------------
    def _cua(self, argv: Sequence[str], *, env: dict[str, str] | None = None,
             timeout: int = 180) -> subprocess.CompletedProcess[str]:
        """Run the `cua` CLI as the user who owns the Cua session (~/.cua)."""
        user = str(self.settings.get("cua_user") or "")
        if not user:
            raise SpaceError(
                "publishing a Space needs `spaces.cua_user` in the mvm config"
                " (the user whose ~/.cua is signed in to Cua)"
            )
        if os.geteuid() != 0:
            raise SpaceError("publishing a Space needs root (mvm runs as root here)")
        binary = str(self.settings.get("cua_bin") or "cua")
        command = [
            "runuser", "-u", user, "--", "env",
            f"HOME=/home/{user}",
            f"PATH=/home/{user}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        ]
        for key, value in (env or {}).items():
            command.append(f"{key}={value}")
        command.extend([binary, *[str(part) for part in argv]])
        try:
            proc = subprocess.run(command, capture_output=True, text=True,
                                  timeout=timeout)
        except FileNotFoundError as exc:
            raise SpaceError(f"cannot run {binary!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise SpaceError(f"cua {argv[0]} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-1500:]
            raise SpaceError(f"cua {' '.join(str(a) for a in argv)} failed: {detail}")
        return proc

    def _read_guest_token(self, vmid: int) -> str:
        result = self.pve.exec(self.pve.local_node, int(vmid),
                               ["cat", "/etc/cua/env-token"], timeout=30)
        token = (result.get("stdout") or "").strip()
        if result.get("returncode") != 0 or not token:
            raise SpaceError(
                f"cannot read the spacesd token from space guest {vmid}:"
                f" {(result.get('stderr') or '').strip()[:300]}"
            )
        return token

    def _publish(self, name: str, row: dict[str, Any], *,
                 republish: bool = False) -> dict[str, Any]:
        vmid = int(row["vmid"])
        ip = self._guest_ip(vmid)
        if not ip:
            raise SpaceError(f"space {name} has no guest IP yet")
        token = self._read_guest_token(vmid)
        port = self._port()
        address = f"{ip}:{port}"
        # A restarted Space came back with a new relay tunnel: drop the old
        # record first so the relay does not keep an offline entry.
        old_ref = str(row.get("relay_ref") or "")
        if republish and old_ref:
            try:
                self._cua(["spaces", "relay-unregister", old_ref], timeout=60)
            except SpaceError:
                pass
        self._cua(["spaces", "add", address, "--name", name, "--json"],
                  env={"CUA_ENV_TOKEN": token})
        proc = self._cua(["spaces", "relay-register", "--json",
                          f"direct:{address}"], timeout=180)
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise SpaceError(f"cannot parse relay-register output: {exc}") from exc
        relay_ref = str(payload.get("relay_space") or "")
        relay_url = str(payload.get("url") or "")
        if not relay_ref:
            raise SpaceError("relay-register did not return a relay Space id")
        self.db.set_space_publish(name, published=True, relay_ref=relay_ref,
                                  relay_url=relay_url)
        self.db.record_op("space-publish", name, "ok",
                          f"{relay_ref} {relay_url} address={address}")
        return {
            "name": name,
            "address": address,
            "relay_space": relay_ref,
            "url": relay_url,
            "online": bool(payload.get("online", True)),
        }

    def publish(self, name: str) -> dict[str, Any]:
        """Publish a Space to the Cua relay so other signed-in devices can open it."""
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        status = self.pve.status(str(row["node"]), int(row["vmid"]))
        if status != "running":
            raise SpaceError(
                f"space {name} is {status}; start it before publishing"
                " (the token and the desktop are read from the running guest)"
            )
        return self._publish(name, row)

    def unpublish(self, name: str) -> dict[str, Any]:
        """Take a Space off the Cua relay (it keeps running locally)."""
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        relay_ref = str(row.get("relay_ref") or "")
        if relay_ref:
            try:
                self._cua(["spaces", "relay-unregister", relay_ref], timeout=60)
            except SpaceError as exc:
                self.log(f"space {name}: relay-unregister failed: {exc}")
        self.db.set_space_publish(name, published=False, relay_ref="",
                                  relay_url="")
        self.db.record_op("space-unpublish", name, "ok", relay_ref)
        return {"name": name, "relay_space": relay_ref, "unpublished": True}

    # -- volumes of a running/stopped Space ----------------------------
    def attach_volume(self, name: str, volume: str,
                      mount_path: str | None = None, *, read_only: bool = False,
                      no_restart: bool = False) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        mount = mount_path or str(self.settings["volume_mount"])
        path = self._prepare_volume(volume, create=False)
        node = str(row["node"])
        vmid = int(row["vmid"])
        state = self.pve.status(node, vmid)
        if state == "running":
            if no_restart:
                raise SpaceError(
                    f"space {name} is running; a container mount cannot be added"
                    " live. Stop it first or drop --no-restart"
                )
            self.pve.stop(node, vmid)
            try:
                slot = self._attach_mp(vmid, path, mount, ro=read_only)
            except Exception:
                self.pve.start(node, vmid)
                raise
            self.pve.start(node, vmid)
            ip = self._wait_ready(vmid, time.time()
                                  + int(self.settings["ready_timeout_secs"]))
            endpoints = self._endpoints(ip)
            self.db.update_space(name, status="running",
                                 endpoints=json.dumps(endpoints) if endpoints else "")
        else:
            slot = self._attach_mp(vmid, path, mount, ro=read_only)
        self.db.insert_space_volume(space=name, volume=volume, mount_path=mount)
        self.db.record_op("space-volume.attach", name, "ok",
                          f"{volume} -> {mount} ({slot})")
        result = self.get(name)
        result["attached"] = {"volume": volume, "mount_path": mount, "mp": slot}
        return result

    def detach_volume(self, name: str, volume: str, *,
                      no_restart: bool = False) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        node = str(row["node"])
        vmid = int(row["vmid"])
        conf = self.pve.config(node, vmid)
        slot = None
        for key, raw in conf.items():
            if not re.fullmatch(r"mp\d+", str(key)):
                continue
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                if str(value).startswith(self._volume_path(volume) + ","):
                    slot = str(key)
                    break
        if slot is None:
            raise SpaceError(f"space {name} has no mount for volume {volume}")
        state = self.pve.status(node, vmid)
        if state == "running":
            if no_restart:
                raise SpaceError(
                    f"space {name} is running; stop it first or drop --no-restart")
            self.pve.stop(node, vmid)
            try:
                self.pve.set(node, vmid, [], delete=[slot])
            except Exception:
                self.pve.start(node, vmid)
                raise
            self.pve.start(node, vmid)
            ip = self._wait_ready(vmid, time.time()
                                  + int(self.settings["ready_timeout_secs"]))
            endpoints = self._endpoints(ip)
            self.db.update_space(name, status="running",
                                 endpoints=json.dumps(endpoints) if endpoints else "")
        else:
            self.pve.set(node, vmid, [], delete=[slot])
        self.db.delete_space_volume(name, volume)
        self.db.record_op("space-volume.detach", name, "ok", f"{volume} ({slot})")
        return self.get(name)

    # -- guest commands ------------------------------------------------
    def exec(self, name: str, argv: Sequence[str], *,
             env: dict[str, str] | None = None, timeout: int = 120,
             user: str | None = None) -> dict[str, Any]:
        row = self.db.get_space(name)
        if not row:
            raise SpaceNotFound(f"no such space: {name}")
        node = str(row["node"])
        argument = [str(part) for part in argv]
        if env:
            argument = ["env", *[f"{key}={value}" for key, value in env.items()],
                        *argument]
        if user:
            argument = ["runuser", "-u", str(user), "--", *argument]
        result = self.pve.exec(node, int(row["vmid"]), argument, timeout=timeout)
        return result

"""Server-side baking of built-in LXC templates.

``mvm-api`` already runs as root, so an operator using the unix socket (uid
auth) can build a template without sudo on the command line.  Only templates
shipped under ``/opt/mvm/templates/<name>/`` can be used; custom provision
scripts are deliberately not accepted here.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from .pve import PCT, PveError

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*\.tar\.zst$")
BUILTIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class TemplateError(RuntimeError):
    """A template build request was refused or failed."""

    def __init__(self, status: int, message: str, code: str = "invalid_argument"):
        super().__init__(message)
        self.status = status
        self.code = code


class Templates:
    """Template cache view and the single-flight bake operation."""

    # X/LXC cloning is a host-global operation: two bakes at once would fight
    # over VMIDs and the template cache.
    _lock = threading.Lock()

    def __init__(self, cfg: dict[str, Any], db: Any, pve: Any):
        self.cfg = cfg
        self.db = db
        self.pve = pve
        self.cache = Path(str(cfg.get("template_cache_dir")
                              or "/var/lib/vz/template/cache"))
        self.builtin = Path(str(cfg.get("builtin_templates_dir")
                                or "/opt/mvm/templates"))

    def list(self) -> dict[str, Any]:
        rows = []
        if self.cache.is_dir():
            for path in sorted(self.cache.glob("*.tar.zst")):
                if path.is_file():
                    rows.append({
                        "name": path.name,
                        "path": str(path),
                        "size_bytes": path.stat().st_size,
                    })
        return {"templates": rows}

    def _used_vmids(self) -> set[int]:
        # Same rule as Provisioner.used_vmids(): a VMID is taken when an mvm
        # instance, a reservation, or a live Proxmox guest uses it.  Kept here
        # (rather than importing Provisioner) so a bake never triggers that
        # class's state-migration side effects.
        used = {int(row["vmid"]) for row in self.db.list_instances()}
        used |= {int(vmid) for vmid in self.db.list_reserved_vmids()}
        try:
            guests = self.pve.cluster_guests()
        except PveError as exc:
            raise TemplateError(
                502, f"cannot list Proxmox guests: {exc}") from exc
        used.update(int(guest["vmid"]) for guest in guests)
        return used

    def _wait_running(self, node: str, vmid: int, timeout: int) -> None:
        """Wait until the guest reports running; fail loudly on timeout."""
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            if self.pve.status(node, vmid) == "running":
                return
            _time.sleep(2)
        raise TemplateError(
            500, f"bake container {vmid} did not boot within {timeout}s")

    def _wait_network(self, node: str, vmid: int, timeout: int) -> None:
        """Wait until the guest resolves package mirrors (provision runs apt)."""
        self.pve.exec(node, vmid, ["sh", "-c",
            "until getent hosts deb.debian.org >/dev/null 2>&1; do sleep 3; done",
            ], timeout=timeout)

    def _reserve(self, label: str) -> int:
        pool = self.cfg["vmid_pool"]
        used = self._used_vmids()
        for vmid in range(int(pool["start"]), int(pool["end"]) + 1):
            if vmid in used:
                continue
            if self.db.reserve_vmid(vmid, label):
                return vmid
        raise TemplateError(500, "no free VMID in the pool for a template build")

    def build(self, name: Any, template: Any) -> dict[str, Any]:
        """Bake one built-in template into ``<cache>/<name>``."""
        name = str(name or "")
        template = str(template or "")
        if not NAME_RE.fullmatch(name):
            raise TemplateError(400, f"invalid template name: {name!r}")
        if not BUILTIN_RE.fullmatch(template):
            raise TemplateError(400, f"invalid builtin template: {template!r}")
        source = self.builtin / template
        if not source.is_dir():
            raise TemplateError(404, f"no such builtin template: {template!r}")
        for needed in ("provision.sh", "cleanup.sh"):
            if not (source / needed).is_file():
                raise TemplateError(400,
                                    f"builtin template {template!r} has no {needed}")
        dest = self.cache / name
        if dest.parent.resolve() != self.cache.resolve():
            raise TemplateError(400, "template path escapes the cache directory")
        self.cache.mkdir(parents=True, exist_ok=True)

        node = str(self.pve.local_node)
        with self._lock:
            bake = clone = 0
            created: list[int] = []
            try:
                bake = self._reserve(f"template-bake:{name}")
                clone = self._reserve(f"template-clone:{name}")
                options = [
                    ("-cores", "2"),
                    ("-memory", "2048"),
                    ("-swap", "512"),
                    ("-rootfs", f"{self.cfg['storage']['rootfs']}:8"),
                    ("-unprivileged", "1"),
                    ("-features", "nesting=1,keyctl=1"),
                    ("-net0", f"name=eth0,bridge={self.cfg['network']['bridge']},ip=dhcp"),
                ]
                self.pve.create(node, bake, self.cfg["template"], options)
                created.append(bake)
                # pct push/exec need a running guest; a fresh create is not
                # up yet, so start it here and wait instead of assuming.
                self.pve.start(node, bake)
                self._wait_running(node, bake, timeout=120)
                self._wait_network(node, bake, timeout=300)
                self.pve.run([
                    PCT, "push", str(bake), str(source) + "/", "/opt/mvm-template/",
                ])
                self.pve.exec(node, bake,
                              ["bash", "/opt/mvm-template/provision.sh"],
                              timeout=1800)
                self.pve.exec(node, bake,
                              ["bash", "/opt/mvm-template/cleanup.sh"],
                              timeout=600)
                self.pve.run([
                    PCT, "clone", str(bake), str(clone), "--full", "1",
                    "--hostname", f"tpl-{name[:-8][:32]}",
                ])
                created.append(clone)
                self.pve.start(node, clone)
                archive = (
                    "tar -C / --numeric-owner --acls --xattrs -cf - "
                    "--exclude=./proc --exclude=./sys --exclude=./dev "
                    "--exclude=./run --exclude=./tmp --exclude=./var/log/journal . "
                    "| zstd -q -19 -o /tmp/mvm-template.tar.zst"
                )
                self.pve.exec(node, clone, ["sh", "-c", archive], timeout=1800)
                self.pve.run([
                    PCT, "pull", str(clone), "/tmp/mvm-template.tar.zst", str(dest),
                ])
                return {
                    "name": name,
                    "path": str(dest),
                    "size_bytes": dest.stat().st_size,
                    "bake_vmid": bake,
                    "clone_vmid": clone,
                }
            finally:
                for vmid in (clone, bake):
                    if not vmid:
                        continue
                    try:
                        if vmid in created:
                            self.pve.destroy(node, vmid, force=True, purge=True)
                    finally:
                        self.db.release_vmid(vmid)

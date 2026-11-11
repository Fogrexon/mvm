"""OCI image -> Proxmox LXC template containers (Cua Spaces).

A Cua Space runs the canonical cua desktop image (Ubuntu 24.04 + XFCE +
``cua-spacesd``).  Proxmox boots an LXC from a rootfs tarball, so an image is
converted once per digest and kept as a **template container** that every Space
is linked-cloned from.

Pipeline (no container engine, no daemon -- only the static ``crane`` binary)::

    crane digest  <ref>                     pin
    crane config  <ref>                     os / arch / entrypoint / env
    crane export  <ref> -  | tar -x         flattened rootfs
    prepare                                 systemd units for desktop + spacesd
    tar -c | zstd                           local:vztmpl/cua-<os>-<digest12>.tar.zst
    pct create --template 1                 template container (vmid 940-949)

Everything here needs root (it writes to the template cache and runs ``pct``);
the API service is the intended caller.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Sequence

from .db import Database, DbError
from .pve import PCT, Pve, PveError, shell_join

MIB = 1024 * 1024

# Boot steps that replace the container-image entrypoint when the image runs
# under systemd instead (the image's entrypoint does the same preparation by
# hand because a plain container has no logind/tmpfiles).
# The cua desktop image already ships everything a *VM* (systemd) boot needs:
# /usr/lib/systemd/system/cua-desktop.service, cua-spacesd.service, cua-audio,
# cua-volume-helper and friends, plus the drop-in that selects Xvfb.  The
# container image instead starts supervisord from its entrypoint, so converting
# it to an LXC means: enable the systemd units, mask supervisord, give the
# machine a fresh machine-id.

# Written per Space (see spaces.py) and read by cua-spacesd's ExecStartPre.
TOKEN_DIR = "etc/cua"
TOKEN_NAME = "env-token"

# The container variant starts the desktop through supervisord; that must not
# run as well as the systemd units.
MASKED_UNITS = ("supervisor.service",)

# Environment the image's entrypoint would have provided to the desktop.
# HOME must not be copied from the image: the desktop runs as the desktop
# user, and an inherited HOME=/root makes the session fail to start.
DESKTOP_ENV_KEYS = ("DISPLAY=", "CUA_X_SERVER=", "CUA_AUDIO=", "LANG=",
                    "LC_ALL=", "TZ=")

# cua-spacesd polls for the desktop only at start: wait for the X display so a
# fresh boot does not leave the Space without its desktop provider.
SPACESD_WAIT_DROPIN = """[Service]
ExecStartPre=/bin/sh -c 'for i in $(seq 1 90); do DISPLAY=:1 xdpyinfo >/dev/null 2>&1 && exit 0; sleep 1; done; exit 0'
"""

_TEMPLATE_CACHE = "/var/lib/vz/template/cache"


class ImageError(RuntimeError):
    """An OCI image could not be turned into an LXC template."""


def _require_root(action: str) -> None:
    if os.geteuid() != 0:
        raise ImageError(
            f"{action} needs root (it writes the template cache and runs pct);"
            " use the mvm API service or run mvm with sudo"
        )


def _run(argv: Sequence[str], *, timeout: int = 3600,
         input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            [str(part) for part in argv],
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
        )
    except FileNotFoundError as exc:
        raise ImageError(f"command not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ImageError(
            f"command timed out after {timeout}s: {shell_join(argv)}"
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-2000:]
        raise ImageError(
            f"command failed ({proc.returncode}): {shell_join(argv)}: {detail}"
        )
    return proc


def digest_short(digest: str) -> str:
    return str(digest).split(":")[-1][:12]


class Images:
    """Per-digest OCI -> LXC template container cache."""

    def __init__(self, cfg: dict[str, Any], db: Database, pve: Pve,
                 log: Any = None):
        from .config import spaces_settings

        self.cfg = cfg
        self.db = db
        self.pve = pve
        self.settings = spaces_settings(cfg)
        self.log = log or (lambda _message: None)

    # -- inventory -----------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        """Every converted image, with the template it lives in and its cost.

        An image is a *template container*: a stopped container definition plus
        one rootfs volume that Spaces are linked-cloned from. Listing it next to
        the Spaces it backs is what makes the lineage visible.
        """
        spaces = self.db.list_spaces()
        usage = self._thin_usage()
        rows: list[dict[str, Any]] = []
        for row in self.db.list_space_images():
            item = dict(row)
            item["template_present"] = self._template_present(item)
            item["short_digest"] = str(item["digest"]).split(":")[-1][:12]
            item["spaces"] = [
                space["name"] for space in spaces
                if space.get("image_digest") == item["digest"]
            ]
            item["space_count"] = len(item["spaces"])
            rootfs = self._template_rootfs(item)
            item["rootfs"] = rootfs
            if rootfs:
                used = usage.get(rootfs["lv"], {})
                item["used_gb"] = used.get("used_gb")
                item["used_percent"] = used.get("used_percent")
            rows.append(item)
        return rows

    def _template_rootfs(self, row: dict[str, Any]) -> dict[str, Any] | None:
        try:
            conf = self.pve.config(str(row["node"]), int(row["template_vmid"]))
        except PveError:
            return None
        raw = conf.get("rootfs")
        if not isinstance(raw, str) or ":" not in raw:
            return None
        volid, _, options = raw.partition(",")
        storage, _, volume = volid.partition(":")
        size = ""
        for part in options.split(","):
            if part.startswith("size="):
                size = part.split("=", 1)[1]
        return {
            "volid": volid,
            "storage": storage,
            "lv": volume.split("/")[-1] if "/" in volume else volume,
            "size": size,
            "template": bool(conf.get("template")),
        }

    def _thin_usage(self) -> dict[str, dict[str, Any]]:
        """Per-LV thin usage (one ``lvs`` call for the node)."""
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
            try:
                size_gb = float(parts[1].rstrip("gG"))
            except ValueError:
                size_gb = 0.0
            try:
                used_percent = float(parts[2] or 0)
            except ValueError:
                used_percent = 0.0
            usage[parts[0]] = {
                "size_gb": round(size_gb, 1),
                "used_percent": round(used_percent, 1),
                "used_gb": round(size_gb * used_percent / 100.0, 2),
                "origin": parts[3] or "",
            }
        return usage

    def inspect(self, reference: str) -> dict[str, Any] | None:
        row = self.db.get_space_image_by_reference(reference)
        if row is None:
            return None
        row["template_present"] = self._template_present(row)
        return row

    def _template_present(self, row: dict[str, Any]) -> bool:
        try:
            config = self.pve.config(str(row["node"]), int(row["template_vmid"]))
        except PveError:
            return False
        return bool(config) and str(config.get("template", "")).startswith("1")

    # -- crane ---------------------------------------------------------
    def _crane(self) -> str:
        crane = self.settings["crane"]
        if os.path.isfile(crane) and os.access(crane, os.X_OK):
            return crane
        found = shutil.which("crane")
        if found:
            return found
        raise ImageError(
            f"crane (go-containerregistry) not found at {crane} or on PATH;"
            " install the static binary to convert OCI images"
        )

    def digest(self, reference: str) -> str:
        proc = _run([self._crane(), "digest", reference], timeout=300)
        digest = (proc.stdout or "").strip()
        if not digest.startswith("sha256:"):
            raise ImageError(f"unexpected digest output for {reference!r}: {digest!r}")
        return digest

    def image_config(self, reference: str) -> dict[str, Any]:
        proc = _run([self._crane(), "config", reference], timeout=300)
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise ImageError(f"cannot parse crane config for {reference!r}: {exc}") from exc
        if not isinstance(data, dict):
            raise ImageError(f"unexpected crane config for {reference!r}")
        return data

    # -- ensure / build ------------------------------------------------
    def ensure(self, reference: str | None = None) -> dict[str, Any]:
        """Return the template record for ``reference``, building it if needed."""
        _require_root("converting an OCI image to an LXC template")
        reference = (reference or self.settings["default_image"]).strip()
        if not reference:
            raise ImageError("no image reference given")
        if not self.settings["enabled"]:
            raise ImageError("spaces.enabled is false in the mvm config")
        digest = self.digest(reference)
        row = self.db.get_space_image(digest)
        if row and self._template_present(row):
            return row
        return self.build(reference, digest=digest)

    def build(self, reference: str, *, digest: str | None = None,
              force: bool = False) -> dict[str, Any]:
        _require_root("converting an OCI image to an LXC template")
        settings = self.settings
        digest = digest or self.digest(reference)
        existing = self.db.get_space_image(digest)
        if existing and self._template_present(existing) and not force:
            return existing
        if force and existing:
            in_use = [s["name"] for s in self.db.list_spaces()
                      if s["image_digest"] == digest]
            if in_use:
                raise ImageError(
                    "cannot rebuild an image that running spaces were cloned"
                    " from: " + ", ".join(in_use)
                )
            # Replace the old template container instead of leaking it.
            try:
                self.pve.destroy(str(existing["node"]),
                                 int(existing["template_vmid"]), force=True)
            except PveError:
                pass
            self.db.delete_space_image(digest)

        config = self.image_config(reference)
        os_name = str(config.get("os") or "linux")
        arch = str(config.get("architecture") or "amd64")
        span = digest_short(digest)
        cache_dir = str(settings["cache_dir"])
        os.makedirs(cache_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="build-", dir=cache_dir)
        rootfs = os.path.join(work, "rootfs")
        os.makedirs(rootfs)
        self.log(f"image {reference} digest {digest} -> rootfs {rootfs}")
        try:
            self._export(reference, rootfs)
            self._prepare_rootfs(rootfs, config, settings)
            tarball = self._pack(rootfs, os_name, arch, span)
            volid = self._template_volid(tarball)
            template_vmid = self._allocate_template_vmid()
            self._create_template(template_vmid, volid, reference, digest)
            if self.db.get_space_image(digest):
                self.db.delete_space_image(digest)
            self.db.insert_space_image(
                digest=digest,
                reference=reference,
                template_vmid=template_vmid,
                node=self.pve.local_node,
                os_name=os_name,
                arch=arch,
                spacesd=True,
                template_volid=volid,
                config_json=json.dumps(config),
            )
            row = self.db.get_space_image(digest)
            assert row is not None
            return row
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # -- build steps ---------------------------------------------------
    def _export(self, reference: str, rootfs: str) -> None:
        crane = self._crane()
        self.log("exporting rootfs (this is the slow part; no progress bar)")
        export = subprocess.Popen(
            [crane, "export", reference, "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert export.stdout is not None
        untar = subprocess.Popen(
            ["tar", "-x", "-C", rootfs, "--numeric-owner", "--xattrs", "-f", "-"],
            stdin=export.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        export.stdout.close()
        _, tar_err = untar.communicate()
        _, export_err = export.communicate()
        if untar.returncode != 0:
            raise ImageError(
                "extracting the image rootfs failed: "
                + (tar_err or b"").decode("utf-8", "replace")[-2000:]
            )
        if export.returncode != 0:
            raise ImageError(
                "crane export failed: "
                + (export_err or b"").decode("utf-8", "replace")[-2000:]
            )
        if not os.listdir(rootfs):
            raise ImageError(f"image {reference!r} exported an empty rootfs")

    def _prepare_rootfs(self, rootfs: str, config: dict[str, Any],
                        settings: dict[str, Any]) -> None:
        image_config = config.get("config") or {}
        image_env = [str(item) for item in (image_config.get("Env") or [])]

        def path(*parts: str) -> str:
            return os.path.join(rootfs, *parts)

        # Fresh machine identity per container; systemd generates one at boot
        # when this file is empty.
        machine_id = path("etc", "machine-id")
        os.makedirs(os.path.dirname(machine_id), exist_ok=True)
        self._write(machine_id, "", 0o444)

        # The image's systemd units live in /usr/lib/systemd/system but are not
        # enabled (the container variant does not use them).  Enabling a unit is
        # exactly the symlink `systemctl enable` creates.
        # The image names the units the systemd (VM) variant needs.
        vm_units_file = path("etc", "cua-image", "vm-units")
        wanted: list[str] = []
        if os.path.isfile(vm_units_file):
            wanted = [line.strip() for line in self._read(vm_units_file).splitlines()
                      if line.strip() and not line.startswith("#")]
        if not wanted:
            wanted = ["cua-desktop.service", "cua-audio.service",
                      "cua-env-token-sync.service", "cua-volume-helper.service",
                      "cua-spacesd.service"]
        # DHCP comes from systemd-networkd (PVE writes the .network file for
        # an Ubuntu ostype container, but only presets it), and dbus.socket is
        # a static unit that cannot be enabled with `systemctl enable`.
        wanted.append("systemd-networkd.service")
        wants_root = path("etc", "systemd", "system")
        os.makedirs(wants_root, exist_ok=True)
        enabled = [name for name in wanted if self._enable_unit(rootfs, name)]
        sockets = os.path.join(wants_root, "sockets.target.wants")
        if not os.path.lexists(os.path.join(sockets, "dbus.socket")):
            os.makedirs(sockets, exist_ok=True)
            os.symlink("/usr/lib/systemd/system/dbus.socket",
                       os.path.join(sockets, "dbus.socket"))

        # Mask what the container variant would run instead.
        for unit in MASKED_UNITS:
            for target in ("multi-user.target", "graphical.target"):
                stray = os.path.join(wants_root, f"{target}.wants", unit)
                if os.path.lexists(stray):
                    os.unlink(stray)
            mask = os.path.join(wants_root, unit)
            if not os.path.lexists(mask):
                os.symlink("/dev/null", mask)

        # /etc/cua holds the spacesd env-token (written per Space) and the
        # desktop environment the image's entrypoint used to set.
        cua_dir = path("etc", "cua")
        os.makedirs(cua_dir, exist_ok=True)
        os.chmod(cua_dir, 0o755)
        env_lines = [item for item in image_env
                     if item.startswith(DESKTOP_ENV_KEYS)]
        if env_lines:
            self._write(path("etc", "cua", "desktop.env"),
                        "\n".join(env_lines) + "\n", 0o644)

        # Make cua-spacesd wait for :1 instead of racing the desktop.
        dropin = path("etc", "systemd", "system", "cua-spacesd.service.d")
        os.makedirs(dropin, exist_ok=True)
        self._write(os.path.join(dropin, "wait-for-desktop.conf"),
                    SPACESD_WAIT_DROPIN, 0o644)

        # A boot marker that also proves the conversion touched the rootfs.
        self._write(
            path("etc", "cua", "image.json"),
            json.dumps({"reference": image_config.get("config", {}).get("Labels", {}),
                        "enabled_units": enabled}, sort_keys=True) + "\n",
            0o644,
        )

    @staticmethod
    def _enable_unit(rootfs: str, name: str) -> bool:
        """Create the symlinks `systemctl enable <name>` would (no systemctl)."""
        source = None
        for base in ("usr/lib/systemd/system", "lib/systemd/system",
                     "etc/systemd/system"):
            candidate = os.path.join(rootfs, base, name)
            if os.path.isfile(candidate):
                source = candidate
                break
        if source is None:
            return False
        text = Images._read(source)
        targets = set(re.findall(r"^WantedBy=(\S+)$", text, re.MULTILINE))
        if not targets:
            return False
        root = os.path.join(rootfs, "etc", "systemd", "system")
        for target in sorted(targets):
            wants = os.path.join(root, f"{target}.wants")
            os.makedirs(wants, exist_ok=True)
            link = os.path.join(wants, name)
            if not os.path.lexists(link):
                os.symlink(f"/usr/lib/systemd/system/{name}", link)
        return True

    @staticmethod
    def _read(target: str) -> str:
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return ""

    @staticmethod
    def _write(target: str, content: str, mode: int) -> None:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(target, mode)

    def _pack(self, rootfs: str, os_name: str, arch: str, span: str) -> str:
        cache = self._template_cache_dir()
        os.makedirs(cache, exist_ok=True)
        name = f"cua-{os_name}-{arch}-{span}.tar.zst"
        target = os.path.join(cache, name)
        self.log(f"packing rootfs -> {target}")
        tar = subprocess.Popen(
            ["tar", "-C", rootfs, "--numeric-owner", "--xattrs", "-cf", "-", "."],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert tar.stdout is not None
        zstd = subprocess.Popen(
            ["zstd", "-q", "-3", "-T0", "-f", "-o", target],
            stdin=tar.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        tar.stdout.close()
        _, zstd_err = zstd.communicate()
        _, tar_err = tar.communicate()
        if tar.returncode != 0:
            raise ImageError(
                "packing the rootfs failed: "
                + (tar_err or b"").decode("utf-8", "replace")[-2000:]
            )
        if zstd.returncode != 0:
            raise ImageError(
                "compressing the rootfs failed: "
                + (zstd_err or b"").decode("utf-8", "replace")[-2000:]
            )
        return name

    def _template_cache_dir(self) -> str:
        storage = str(self.settings["template_storage"])
        try:
            data = self.pve.pvesh("get", f"/storage/{storage}")
        except PveError:
            data = None
        if isinstance(data, dict) and data.get("path"):
            return os.path.join(str(data["path"]), "template", "cache")
        if storage == "local":
            return _TEMPLATE_CACHE
        return _TEMPLATE_CACHE

    def _template_volid(self, tarball: str) -> str:
        return f"{self.settings['template_storage']}:vztmpl/{tarball}"

    def _allocate_template_vmid(self) -> int:
        start = int(self.settings["template_vmid_start"])
        end = int(self.settings["template_vmid_end"])
        used = self.db.list_template_vmids()
        live = {guest["vmid"] for guest in self.pve.list_guests(self.pve.local_node)}
        for vmid in range(start, end + 1):
            if vmid in used or vmid in live:
                continue
            return vmid
        raise ImageError(
            f"no free template vmid in {start}-{end}; destroy an unused template"
            " container or widen spaces.template_vmid_start/end"
        )

    def _create_template(self, vmid: int, volid: str, reference: str,
                         digest: str) -> None:
        settings = self.settings
        os_name = "ubuntu"
        options = [
            ("--unprivileged", "1"),
            ("--features", "nesting=1,keyctl=1"),
            ("--rootfs", f"{settings['template_rootfs_storage']}:"
                         f"{int(settings['template_disk_gb'])}"),
            ("--ostype", os_name),
            ("--hostname", "cua-template"),
            ("--cores", "2"),
            ("--memory", "2048"),
            ("--swap", "0"),
            ("--onboot", "0"),
            ("--net0", "name=eth0,bridge=vmbr0,ip=dhcp"),
            ("--description",
             f"mvm space template image={reference} digest={digest}"),
        ]
        self.log(f"creating template container {vmid} from {volid}")
        # `pct create --template 1` only sets the flag; it leaves the volume as
        # vm-<vmid>-disk-0, which Proxmox cannot linked-clone.  `pct template`
        # is what renames it to base-<vmid>-disk-0 and makes clones cheap.
        self.pve.create(self.pve.local_node, vmid, volid, options)
        self.pve.run([PCT, "template", str(int(vmid))], timeout=300)
        # The tarball is kept: `pct create` reads it once, and keeping it costs
        # disk but makes a template rebuild possible without a re-export.
        self.db.record_op(
            "space-image-build",
            reference,
            "ok",
            f"template_vmid={vmid} digest={digest} volid={volid}",
        )

    # -- removal -------------------------------------------------------
    def remove(self, digest: str, *, keep_template: bool = False) -> dict[str, Any]:
        _require_root("removing a space template image")
        row = self.db.get_space_image(digest)
        if not row:
            raise ImageError(f"no space image with digest {digest}")
        spaces = [s for s in self.db.list_spaces() if s["image_digest"] == digest]
        if spaces:
            raise ImageError(
                "image is used by spaces: " + ", ".join(s["name"] for s in spaces)
            )
        destroyed = False
        if not keep_template:
            try:
                self.pve.destroy(str(row["node"]), int(row["template_vmid"]),
                                 force=True)
                destroyed = True
            except PveError as exc:
                raise ImageError(
                    f"cannot destroy template container {row['template_vmid']}: {exc}"
                ) from exc
        self.db.delete_space_image(digest)
        return {"digest": digest, "template_destroyed": destroyed}

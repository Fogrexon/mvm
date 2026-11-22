"""Configuration loading for mvm.

The canonical config lives at /etc/mvm/config.yaml.  The defaults below are
merged underneath whatever the file provides, so a partial config is valid and
future keys keep working.

Node configuration supports three forms:

* ``nodes: auto`` (default) - discover the placement pool from
  ``pvesh get /nodes``.
* ``nodes: [pve-a, pve-b]`` - explicit placement pool.
* ``node: pve-a`` - legacy single-node alias, equivalent to ``nodes: [pve-a]``
  with discovery disabled.

Multi-provider configuration (``providers:``) adds remote mvm control planes
next to the implicit local one::

    providers:
      - name: local          # implicit; may be omitted
      - name: vps1
        url: https://vps1.example.ts.net:8787
        token_file: /etc/mvm/providers/vps1.token   # 0600, one token per remote
        verify_tls: true     # false for a self-signed certificate
        timeout: 10

The local provider always exists and never carries a ``url``: it keeps using
the direct backend / local REST API.  Remote providers are only ever reached
over HTTP by :mod:`mvm.providers`.
"""

from __future__ import annotations

import copy
import os
import re
import secrets
from typing import Any
from urllib.parse import urlsplit

import yaml

DEFAULT_CONFIG_PATH = "/etc/mvm/config.yaml"

#: Provider names end up on the command line (``mvm list --provider NAME``) and
#: in API payloads, so they are restricted to a boring, unambiguous alphabet.
PROVIDER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
LOCAL_PROVIDER_NAME = "local"
DEFAULT_PROVIDER_TOKEN_DIR = "/etc/mvm/providers"
PROVIDER_TIMEOUT_DEFAULT = 10
PROVIDER_TIMEOUT_MAX = 120

DEFAULTS: dict[str, Any] = {
    # Node placement pool. "auto" discovers every node in the cluster; a list
    # restricts placement.  ``node:`` (legacy alias) means that single node.
    "nodes": "auto",
    "node": "",
    "db_path": "/var/lib/mvm/mvm.db",
    "token_file": "/etc/mvm/token",
    # Federated providers: other mvm instances this control plane may talk to.
    # The local provider is implicit and always present; see providers_settings.
    "providers": [],
    # api: CLI talks to mvm-api (unix socket first, then TCP + token).  Only
    #      root falls back to direct operation when the API is down.
    # direct: CLI always operates locally (requires root).
    "mode": "api",
    "api": {
        "host": "127.0.0.1",
        "port": 8787,
        "max_body_bytes": 1048576,
        # Local operator access without a shared secret: the API also listens
        # on this unix socket.  The kernel reports the caller's uid
        # (SO_PEERCRED); root is always the operator, and so is every user
        # listed in socket_operators_file (one name or uid per line) or in one
        # of socket_groups.  Empty string disables the socket.
        "socket": "/run/mvm/mvm.sock",
        # The file `mvm operator add USER` writes (see `mvm operator ls`).
        "socket_operators_file": "/etc/mvm/operators",
        # Optional extra groups; empty by default, so no group has to exist.
        "socket_groups": [],
        # Connectable by any local user on purpose: authorisation happens per
        # request against the operators file, so a newly added operator works
        # immediately instead of after their next login.  Set 0660 to gate the
        # connection itself (then only root and socket_groups get in).
        "socket_mode": "0666",
        # Extra address the API also listens on, so containers can reach it
        # (the bridge IP on the host). The admin token still only works from
        # wherever the caller already had it; agent tokens are scoped.
        "agent_host": "",
        # Default actions handed to a token issued without --actions.
        "agent_actions": ["inspect", "exec", "start", "stop", "restart", "logs"],
        # Bootstrap agent access on create/start: a scoped self token plus the
        # `mvm` CLI inside the guest (see mvm.agent).
        "auto_agent": True,
        # User inside the guest that owns the credential; empty = detect the
        # first regular user (UID 1000-65533), falling back to root.
        "agent_user": "",
        # Where `mvm token issue --install` writes the credential inside a guest.
        "agent_token_path": "/etc/mvm/agent-token",
        "agent_env_path": "/etc/mvm/agent.env",
        # A pod spawned by a token inherits that token's rights (clamped, never
        # more, and never its targets). False = spawned pods start with
        # `agent_actions` only, so nothing they spawn can spawn again.
        "child_inherit": True,
        # Caps for tokens allowed to spawn child instances.
        "spawn": {
            "allowed_profiles": ["lightweight", "standard"],
            "max_children_cap": 4,
            "max_cores": 8,
            "max_memory_mb": 16384,
            "name_prefix": True,
            # Hardware grants are off by default. `allow_gpu` lets a token that
            # was issued with --spawn-gpu request one GPU lease; `allowed_volumes`
            # is the hard cap for --spawn-volume. Both are intersected with the
            # token's own grant, so config alone never widens a token.
            "allow_gpu": False,
            "allowed_volumes": [],
        },
    },
    "storage": {
        "rootfs": "local-lvm",
        "templates": "local",
        "backups": "pve-backup",
    },
    "template": "local:vztmpl/mvm-base.tar.zst",
    "template_name": "mvm-base.tar.zst",
    "vmid_pool": {"start": 350, "end": 399},
    "instance_prefix": "mvm-",
    "volumes_root": "/var/lib/mvm/volumes",
    # Extra host directories that may be registered as volumes with
    # `mvm volume adopt` (e.g. a big data disk outside volumes_root). Paths here
    # are never chowned and are never deleted by `mvm volume remove`.
    "volumes_extra_roots": [],
    # Node that physically owns the volumes root.  Empty = the local node mvm
    # runs on.  Set this when volumes_root is a shared filesystem.
    "volume_node": "",
    # Directory volumes are node-local.  Set true when volumes_root is a shared
    # filesystem mounted at the same path on every node; cross-node attach is
    # refused otherwise.
    "volumes_shared": False,
    "volume_default_mount": "/workspace",
    # unprivileged containers map CT root -> host uid 100000 by default.
    "volume_uid": 100000,
    "volume_gid": 100000,
    "network": {
        "bridge": "vmbr0",
        # dhcp | manual | pool | a CIDR such as 10.0.0.5/24
        "default_ip": "dhcp",
        "gateway": "",
        "nameserver": "",
        "firewall": 0,
        # Used when default_ip is "pool": mvm assigns a free static address.
        "cidr": 24,
        "ip_pool": {"start": "", "end": "", "exclude": []},
    },
    "defaults": {
        "ostype": "debian",
        "swap_mb": 512,
        "features": "nesting=1,keyctl=1",
        "onboot": 0,
        "start": True,
        "ssh_public_keys": "",
    },
    "placement": {
        "reserve_mem_mb": 512,
        "reserve_disk_gb": 2,
        "weights": {"cpu": 0.5, "mem": 0.3, "disk": 0.2},
    },
    "gpu": {
        # exclusive: one instance at a time (default). shared: many at once.
        "mode": "exclusive",
        "device_mode": "0666",
        "vendors": {
            "nvidia": {
                "id": "nvidia-gpu0",
                "candidates": [
                    "/dev/nvidia0",
                    "/dev/nvidiactl",
                    "/dev/nvidia-uvm",
                    "/dev/nvidia-uvm-tools",
                    "/dev/nvidia-modeset",
                ],
                "globs": ["/dev/nvidia-caps/*", "/dev/dri/card*", "/dev/dri/renderD*"],
                "model_sources": ["/proc/driver/nvidia/gpus/*/information"],
                "pci_vendor": "10de",
            },
            "amd": {
                "id": "amd-igpu0",
                "candidates": ["/dev/kfd"],
                "globs": ["/dev/dri/card*", "/dev/dri/renderD*"],
                "model_sources": ["/sys/class/drm/card*/device/product_name"],
                "pci_vendor": "1002",
            },
        },
    },
    "profiles": {
        "lightweight": {
            "description": "Small always-on services",
            "cores": 2,
            "memory_mb": 2048,
            "swap_mb": 512,
            "disk_gb": 8,
            "gpu": False,
            "unprivileged": True,
            "features": "nesting=1,keyctl=1",
        },
        "standard": {
            "description": "General purpose development container",
            "cores": 4,
            "memory_mb": 8192,
            "swap_mb": 512,
            "disk_gb": 20,
            "gpu": False,
            "unprivileged": True,
            "features": "nesting=1,keyctl=1",
        },
        "heavy": {
            "description": "CPU heavy workloads",
            "cores": 8,
            "memory_mb": 24576,
            "swap_mb": 1024,
            "disk_gb": 40,
            "gpu": False,
            "unprivileged": True,
            "features": "nesting=1,keyctl=1",
        },
        "gpu": {
            "description": "GPU workload (one GPU lease)",
            "cores": 8,
            "memory_mb": 24576,
            "swap_mb": 1024,
            "disk_gb": 40,
            "gpu": True,
            "unprivileged": True,
            "features": "nesting=1,keyctl=1",
        },
        "xl": {
            "description": "Very large workloads",
            "cores": 16,
            "memory_mb": 49152,
            "swap_mb": 2048,
            "disk_gb": 80,
            "gpu": False,
            "unprivileged": True,
            "features": "nesting=1,keyctl=1",
        },
    },
    # Cua Spaces: a Space is one unprivileged LXC booted from a per-image
    # template container (linked clone).  cua-spacesd runs inside the guest and
    # is reached on `spacesd_port`; mvm only owns the Proxmox side.
    # Publishing a container port onto a tailnet port via `tailscale serve`
    # (see mvm/ports.py).
    "ports": {
        "enabled": True,
        # Default transport when `mvm port map` is called without --mode.
        "mode": "https",
        # Tailnet ports auto-allocated when --as is omitted.
        "range": [10000, 10999],
        # "auto" derives the node's MagicDNS name from `tailscale status`.
        "tailnet_host": "auto",
        "binary": "/usr/bin/tailscale",
        "use_sudo": False,
        "timeout": 60,
    },
    "spaces": {
        "enabled": True,
        "default_image": "ghcr.io/trycua/linux:24.04",
        "images": [
            {
                "reference": "ghcr.io/trycua/linux:24.04",
                "title": "Cua Linux 24.04 (Ubuntu desktop)",
                "default": True,
            }
        ],
        # Storage for the rootfs tarball and for the template container.
        "template_storage": "local",
        "template_rootfs_storage": "local-lvm",
        # Template containers live outside the instance vmid pool.
        "template_vmid_start": 940,
        "template_vmid_end": 949,
        "template_disk_gb": 16,
        # Per-Space defaults and limits.
        "default_cpus": 4,
        "default_memory_mb": 8192,
        "default_disk_gb": 16,
        "max_cpus": 16,
        "max_memory_mb": 49152,
        # Spaces are thin-provisioned: start small and grow online (about one
        # second) when the guest actually needs it.  Shrinking is not possible.
        "max_disk_gb": 64,
        "autogrow": {
            "min_free_percent": 15,
            "step_gb": 8,
        },
        "desktop_user": "cua",
        "desktop_uid": 1000,
        "spacesd_port": 3211,
        "ready_timeout_secs": 600,
        # OCI -> LXC conversion workspace and the static crane binary.
        "cache_dir": "/var/lib/mvm/images",
        "crane": "/usr/local/bin/crane",
        "hostname_prefix": "cua-",
        # DNS for the guest.  PVE copies the host's /etc/resolv.conf into a new
        # container; on a host that uses Tailscale MagicDNS that points at
        # 100.100.100.100, which a guest cannot reach, so set the LAN resolver
        # here (empty = inherit the host, i.e. broken DNS on such a host).
        "nameserver": "",
        "searchdomain": "",
        # Publishing a Space to the Cua relay (so other signed-in devices can
        # open it) is done by the `cua` CLI of the user who owns ~/.cua: mvm
        # calls it as that user. Empty = publishing is unavailable.
        # Per-Space persistent storage: the Space is disposable, its data is
        # not.  Each Space gets <volumes_root>/spaces/<name> mounted at
        # volume_mount (a plain host directory, like mvm volumes).
        "volume_per_space": True,
        "volume_mount": "/workspace",
        "volume_keep_on_delete": True,
        "cua_user": "",
        "cua_bin": "cua",
    },
}

CONFIG_PATH_ENV = "MVM_CONFIG"

#: Where a non-root user's own configuration and state live.  The system-wide
#: ``/etc/mvm`` deployment used by root on a Proxmox node is unaffected.
HOME_CONFIG_ENV = "XDG_CONFIG_HOME"
HOME_DATA_ENV = "XDG_DATA_HOME"


class ConfigError(RuntimeError):
    pass


def _xdg_dir(env: str, fallback: tuple[str, ...]) -> str:
    """Resolve an XDG base directory, honouring ``$<env>`` when it is set."""
    value = os.environ.get(env, "").strip()
    if value:
        return value
    return os.path.join(os.path.expanduser("~"), *fallback)


def home_config_path() -> str:
    """Per-user config file: ``$XDG_CONFIG_HOME/mvm/config.yaml``."""
    return os.path.join(_xdg_dir(HOME_CONFIG_ENV, (".config",)), "mvm", "config.yaml")


def home_data_path(*parts: str) -> str:
    """Per-user data path: ``$XDG_DATA_HOME/mvm/<parts>``."""
    return os.path.join(_xdg_dir(HOME_DATA_ENV, (".local", "share")), "mvm", *parts)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def default_config_path() -> str:
    """Resolve the config file to read.

    Precedence: ``$MVM_CONFIG`` > ``/etc/mvm/config.yaml`` >
    ``$XDG_CONFIG_HOME/mvm/config.yaml`` > ``/etc/mvm/config.yaml`` (returned
    even when absent, so error messages keep pointing at the canonical
    location).

    The XDG step is what lets ``import mvm`` work on a machine that is not a
    Proxmox node and therefore has no ``/etc/mvm`` -- and lets a single
    installation serve both root and a non-root user.
    """
    override = os.environ.get(CONFIG_PATH_ENV, "").strip()
    if override:
        return override
    if os.path.exists(DEFAULT_CONFIG_PATH) and os.access(DEFAULT_CONFIG_PATH, os.R_OK):
        return DEFAULT_CONFIG_PATH
    home = home_config_path()
    if os.path.exists(home) and os.access(home, os.R_OK):
        return home
    # Nothing readable: a non-root user gets their own (possibly absent) file
    # so that the library works out of the box; root keeps the canonical path
    # in error messages.
    if os.geteuid() != 0:
        return home
    return DEFAULT_CONFIG_PATH


def default_db_path() -> str:
    """Resolve the SQLite registry location.

    A Proxmox deployment keeps ``/var/lib/mvm/mvm.db`` (root-owned, shared by
    the CLI, the API and the panel).  Everywhere else -- another host, a
    non-root user, a test run -- fall back to ``$XDG_DATA_HOME/mvm/mvm.db`` so
    that the library never requires system-wide setup.
    """
    system = str(DEFAULTS["db_path"])
    directory = os.path.dirname(system)
    if os.path.isdir(directory) and os.access(directory, os.W_OK):
        return system
    if os.geteuid() == 0:
        # Root owns the deployment and may create /var/lib/mvm on first use.
        return system
    return home_data_path("mvm.db")


def load_config(path: str | None = None) -> dict[str, Any]:
    """Load and normalize configuration.

    A missing file is not fatal for read-only commands such as ``--help`` or
    ``profile list``: defaults are returned.  Callers that need a real config
    should call :func:`require_config_file` first.
    """
    path = path or default_config_path()
    data: dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = yaml.safe_load(fh) or {}
        except OSError as exc:
            raise ConfigError(f"cannot read config {path}: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"config {path} must be a YAML mapping")
        data = loaded
    cfg = _deep_merge(DEFAULTS, data)
    # Legacy single-node alias: node: X means nodes: [X] and no discovery.
    if "nodes" not in data and data.get("node"):
        cfg["nodes"] = [str(data["node"])]
    elif "nodes" not in data and not data.get("node"):
        cfg["nodes"] = "auto"
    if not cfg.get("node"):
        cfg["node"] = ""
    # Only resolve the fallback when the user did not pin a path themselves.
    if not data.get("db_path"):
        cfg["db_path"] = default_db_path()
    cfg["_path"] = path
    return cfg


def require_config_file(path: str | None = None) -> str:
    path = path or default_config_path()
    if not os.path.exists(path):
        raise ConfigError(
            f"configuration file not found: {path} (install one at {DEFAULT_CONFIG_PATH})"
        )
    return path


def configured_nodes(cfg: dict[str, Any]) -> list[str] | None:
    """Return the explicit placement pool, or None for auto-discovery."""
    spec = cfg.get("nodes", "auto")
    if spec is None:
        return None
    if isinstance(spec, str):
        text = spec.strip()
        if not text or text.lower() == "auto":
            return None
        return [text]
    if isinstance(spec, (list, tuple)):
        nodes = [str(item).strip() for item in spec if str(item).strip()]
        if not nodes:
            raise ConfigError("nodes list is empty (use 'auto' or list at least one node)")
        return nodes
    raise ConfigError("nodes must be 'auto', a node name, or a list of node names")


def vmid_pool(cfg: dict[str, Any]) -> tuple[int, int]:
    pool = cfg.get("vmid_pool") or {}
    try:
        start = int(pool.get("start"))
        end = int(pool.get("end"))
    except (TypeError, ValueError) as exc:
        raise ConfigError("vmid_pool.start and vmid_pool.end must be integers") from exc
    if not (100 <= start <= end <= 999999999):
        raise ConfigError(f"invalid vmid pool range {start}-{end}")
    return start, end


def instance_name(cfg: dict[str, Any], name: str) -> str:
    """Proxmox hostname for an mvm instance name."""
    return f"{cfg.get('instance_prefix', 'mvm-')}{name}"


def is_managed_name(cfg: dict[str, Any], hostname: str) -> bool:
    prefix = cfg.get("instance_prefix", "mvm-")
    return bool(hostname) and hostname.startswith(prefix)


def storage_rootfs(cfg: dict[str, Any]) -> str:
    return cfg["storage"]["rootfs"]


def template_volid(cfg: dict[str, Any], template: str | None = None) -> str:
    if template:
        if ":" in template:
            return template
        return f"{cfg['storage']['templates']}:vztmpl/{template}"
    return cfg["template"]


def volumes_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    roots = [str(r) for r in (cfg.get("volumes_extra_roots") or []) if str(r)]
    return {
        "root": str(cfg.get("volumes_root") or "/var/lib/mvm/volumes"),
        "extra_roots": roots,
        "node": str(cfg.get("volume_node") or ""),
        "shared": bool(cfg.get("volumes_shared", False)),
        "default_mount": str(cfg.get("volume_default_mount") or "/workspace"),
        "uid": int(cfg.get("volume_uid", 100000)),
        "gid": int(cfg.get("volume_gid", 100000)),
    }


def placement_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    placement = cfg.get("placement") or {}
    weights = placement.get("weights") or {}
    try:
        w_cpu = float(weights.get("cpu", 0.5))
        w_mem = float(weights.get("mem", 0.3))
        w_disk = float(weights.get("disk", 0.2))
    except (TypeError, ValueError) as exc:
        raise ConfigError("placement.weights values must be numbers") from exc
    total = w_cpu + w_mem + w_disk
    if total <= 0:
        raise ConfigError("placement.weights must sum to a positive number")
    return {
        "reserve_mem_mb": int(placement.get("reserve_mem_mb", 512)),
        "reserve_disk_gb": int(placement.get("reserve_disk_gb", 2)),
        "cpu": w_cpu / total,
        "mem": w_mem / total,
        "disk": w_disk / total,
    }


def ensure_token_file(path: str) -> str:
    """Return the API bearer token, creating it (mode 0600) on first use."""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    token = secrets.token_hex(32)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def read_token_file(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError:
        return None
    return token or None


SOCKET_PATH_ENV = "MVM_SOCKET"
OPERATORS_FILE_DEFAULT = "/etc/mvm/operators"


def socket_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """The operator socket: ``{"path", "groups", "mode", "operators"}``.

    ``path`` is ``""`` when the socket is disabled.  ``$MVM_SOCKET`` overrides
    the path for clients (handy for tests and non-standard installs).
    """
    api_cfg = cfg.get("api") or {}
    path = os.environ.get(SOCKET_PATH_ENV)
    if path is None:
        path = api_cfg.get("socket", "/run/mvm/mvm.sock")
    path = str(path or "").strip()
    groups = api_cfg.get("socket_groups")
    if groups is None:
        groups = []
    elif isinstance(groups, str):
        groups = [part for part in groups.replace(",", " ").split() if part]
    # `socket_group` (singular) is the older key; still accepted.
    legacy = str(api_cfg.get("socket_group") or "").strip()
    if legacy and legacy not in groups:
        groups = [*groups, legacy]
    groups = [str(item).strip() for item in groups if str(item).strip()]
    raw_mode = api_cfg.get("socket_mode", "0666")
    try:
        mode = int(str(raw_mode), 8) if not isinstance(raw_mode, int) else int(raw_mode)
    except ValueError as exc:
        raise ConfigError(f"api.socket_mode must be an octal mode such as '0666',"
                          f" got {raw_mode!r}") from exc
    if not 0o600 <= mode <= 0o777:
        raise ConfigError(f"api.socket_mode {raw_mode!r} is not a useful socket mode")
    if path and not os.path.isabs(path):
        raise ConfigError(f"api.socket must be an absolute path, got {path!r}")
    operators = str(api_cfg.get("socket_operators_file",
                                OPERATORS_FILE_DEFAULT) or "").strip()
    return {"path": path, "groups": groups, "mode": mode, "operators": operators}


def operators_file(cfg: dict[str, Any]) -> str:
    """Where the list of operators (one user name or uid per line) lives."""
    return socket_settings(cfg)["operators"]


def read_operators(path: str) -> list[str]:
    """Names/uids from the operators file; ``#`` comments and blanks ignored."""
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    out: list[str] = []
    for line in lines:
        entry = line.split("#", 1)[0].strip()
        if entry and entry not in out:
            out.append(entry)
    return out


def write_operators(path: str, entries: list[str]) -> None:
    """Replace the operators file atomically (root, 0644)."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o755, exist_ok=True)
    body = "".join(f"{entry}\n" for entry in entries)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, body.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o644)
    try:
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chown(path, 0, 0)
    except OSError:
        pass


def _config_bool(value: Any, *, default: bool, what: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{what} must be a boolean (true/false), got {value!r}")


def providers_settings(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the ``providers:`` block.

    Returns one dict per provider, the local provider first.  The local provider
    is implicit: it is added when the block does not mention it, and it may not
    carry a ``url`` (it is never reached over HTTP).

    Remote entries normalize to::

        {"name": "vps1", "kind": "remote",
         "url": "https://vps1.example.ts.net:8787",
         "token_file": "/etc/mvm/providers/vps1.token",
         "verify_tls": true, "timeout": 10}

    ``token_file`` defaults to ``/etc/mvm/providers/<name>.token``; the file
    itself is checked for mode 0600 when it is first read (mvm/providers.py).
    """
    raw = cfg.get("providers") or []
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("providers must be a list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"providers[{index}] must be a mapping with a 'name' (and a 'url'"
                " for remote providers)"
            )
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ConfigError(f"providers[{index}]: name is required")
        if not PROVIDER_NAME_RE.match(name):
            raise ConfigError(
                f"providers[{index}]: invalid provider name {name!r}"
                " (use lowercase letters, digits, '-' or '_', max 32 chars)"
            )
        if name in seen:
            raise ConfigError(f"providers: duplicate provider name {name!r}")
        seen.add(name)
        if name == LOCAL_PROVIDER_NAME:
            if str(entry.get("url") or "").strip():
                raise ConfigError(
                    "providers: 'local' is this control plane and cannot have a"
                    " url; give a remote provider its own name"
                )
            out.append({"name": name, "kind": "local"})
            continue
        url = str(entry.get("url") or "").strip()
        if not url:
            raise ConfigError(
                f"providers[{name!r}]: url is required for a remote provider"
                " (e.g. https://vps1.example.ts.net:8787)"
            )
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigError(
                f"providers[{name!r}]: url must be http(s)://host[:port], got {url!r}"
            )
        token_file = str(
            entry.get("token_file")
            or f"{DEFAULT_PROVIDER_TOKEN_DIR}/{name}.token"
        ).strip()
        verify_tls = _config_bool(
            entry.get("verify_tls"),
            default=True,
            what=f"providers[{name!r}].verify_tls",
        )
        timeout_raw = entry.get("timeout", PROVIDER_TIMEOUT_DEFAULT)
        try:
            timeout = int(timeout_raw or PROVIDER_TIMEOUT_DEFAULT)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"providers[{name!r}].timeout must be an integer number of seconds"
            ) from exc
        if not 1 <= timeout <= PROVIDER_TIMEOUT_MAX:
            raise ConfigError(
                f"providers[{name!r}].timeout must be between 1 and"
                f" {PROVIDER_TIMEOUT_MAX} seconds"
            )
        out.append(
            {
                "name": name,
                "kind": "remote",
                "url": url.rstrip("/"),
                "token_file": token_file,
                "verify_tls": verify_tls,
                "timeout": timeout,
            }
        )
    if LOCAL_PROVIDER_NAME not in seen:
        out.insert(0, {"name": LOCAL_PROVIDER_NAME, "kind": "local"})
    # Deterministic order: the local provider is always reported first.
    out.sort(key=lambda item: item["name"] != LOCAL_PROVIDER_NAME)
    return out


def spaces_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalized Cua Spaces settings (``spaces:`` block)."""
    block = cfg.get("spaces") or {}
    images = block.get("images") or []
    if not isinstance(images, list):
        raise ConfigError("spaces.images must be a list")
    try:
        template_start = int(block.get("template_vmid_start", 940))
        template_end = int(block.get("template_vmid_end", 949))
    except (TypeError, ValueError) as exc:
        raise ConfigError("spaces.template_vmid_start/end must be integers") from exc
    if not (100 <= template_start <= template_end <= 999999999):
        raise ConfigError(
            f"invalid template vmid range {template_start}-{template_end}"
        )
    templates = block.get("template_storage") or cfg["storage"]["templates"]
    rootfs_storage = block.get("template_rootfs_storage") or cfg["storage"]["rootfs"]
    normalized_images: list[dict[str, Any]] = []
    for item in images:
        if isinstance(item, str):
            normalized_images.append({"reference": item, "title": item, "default": False})
        elif isinstance(item, dict) and item.get("reference"):
            normalized_images.append(
                {
                    "reference": str(item["reference"]),
                    "title": str(item.get("title") or item["reference"]),
                    "default": bool(item.get("default", False)),
                }
            )
    return {
        "enabled": bool(block.get("enabled", True)),
        "default_image": str(block.get("default_image") or "ghcr.io/trycua/linux:24.04"),
        "images": normalized_images,
        "template_storage": str(templates),
        "template_rootfs_storage": str(rootfs_storage),
        "template_vmid_start": template_start,
        "template_vmid_end": template_end,
        "template_disk_gb": int(block.get("template_disk_gb", 16)),
        "default_cpus": int(block.get("default_cpus", 4)),
        "default_memory_mb": int(block.get("default_memory_mb", 8192)),
        "default_disk_gb": int(block.get("default_disk_gb", 16)),
        "max_disk_gb": int(block.get("max_disk_gb", 64)),
        "max_cpus": int(block.get("max_cpus", 16)),
        "max_memory_mb": int(block.get("max_memory_mb", 49152)),
        "desktop_user": str(block.get("desktop_user") or "cua"),
        "desktop_uid": int(block.get("desktop_uid", 1000)),
        "spacesd_port": int(block.get("spacesd_port", 3211)),
        "ready_timeout_secs": int(block.get("ready_timeout_secs", 600)),
        "cache_dir": str(block.get("cache_dir") or "/var/lib/mvm/images"),
        "crane": str(block.get("crane") or "/usr/local/bin/crane"),
        "hostname_prefix": str(block.get("hostname_prefix") or "cua-"),
        "nameserver": str(block.get("nameserver")
                          or (cfg.get("network") or {}).get("nameserver") or ""),
        "searchdomain": str(block.get("searchdomain") or ""),
        "autogrow": {
            "min_free_percent": int((block.get("autogrow") or {}).get(
                "min_free_percent", 15)),
            "step_gb": int((block.get("autogrow") or {}).get("step_gb", 8)),
        },
        "volume_per_space": bool(block.get("volume_per_space", True)),
        "volume_mount": str(block.get("volume_mount") or "/workspace"),
        "volume_keep_on_delete": bool(block.get("volume_keep_on_delete", True)),
        "cua_user": str(block.get("cua_user") or ""),
        "cua_bin": str(block.get("cua_bin") or "cua"),
    }


def ports_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalized port-publishing settings (``ports:`` block)."""
    block = cfg.get("ports") or {}
    if not isinstance(block, dict):
        raise ConfigError("ports must be a mapping")
    mode = str(block.get("mode") or "https").strip().lower()
    if mode not in ("https", "http", "tcp", "tls-tcp"):
        raise ConfigError(
            f"ports.mode must be one of https, http, tcp, tls-tcp (got {mode!r})"
        )
    rng = block.get("range") or [10000, 10999]
    if not isinstance(rng, (list, tuple)) or len(rng) != 2:
        raise ConfigError("ports.range must be a two-element list, e.g. [10000, 10999]")
    try:
        start, end = int(rng[0]), int(rng[1])
    except (TypeError, ValueError) as exc:
        raise ConfigError("ports.range values must be integers") from exc
    if not (1 <= start <= end <= 65535):
        raise ConfigError(f"invalid ports.range {start}-{end}")
    return {
        "enabled": bool(block.get("enabled", True)),
        "mode": mode,
        "range": [start, end],
        "tailnet_host": str(block.get("tailnet_host") or "auto"),
        "binary": str(block.get("binary") or "tailscale"),
        "use_sudo": bool(block.get("use_sudo", False)),
        "timeout": int(block.get("timeout") or 60),
        "guest_ip": str(block.get("guest_ip") or ""),
    }


def ip_pool_settings(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Normalized static IP pool (``network.ip_pool``); None when not configured."""
    net = cfg.get("network") or {}
    block = net.get("ip_pool") or {}
    start = str(block.get("start") or "").strip()
    end = str(block.get("end") or "").strip()
    if not start and not end:
        return None
    if not start or not end:
        raise ConfigError("network.ip_pool needs both start and end")
    try:
        import ipaddress

        first = ipaddress.IPv4Address(start)
        last = ipaddress.IPv4Address(end)
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(f"invalid network.ip_pool range {start}-{end}: {exc}") from exc
    if int(last) < int(first):
        raise ConfigError(f"network.ip_pool end {last} is before start {first}")
    try:
        prefix = int(net.get("cidr", 24))
    except (TypeError, ValueError) as exc:
        raise ConfigError("network.cidr must be an integer prefix length") from exc
    if not 1 <= prefix <= 32:
        raise ConfigError(f"invalid network.cidr {prefix}")
    exclude = {str(x).strip() for x in (block.get("exclude") or []) if str(x).strip()}
    return {
        "start": str(first),
        "end": str(last),
        "cidr": prefix,
        "gateway": str(net.get("gateway") or ""),
        "exclude": sorted(exclude),
    }

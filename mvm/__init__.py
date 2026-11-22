"""mvm - managed virtual environment control plane for Proxmox VE.

The package is usable both as a CLI and as a library::

    import mvm

    cfg = mvm.load_config()          # MVM_CONFIG > /etc/mvm/config.yaml
                                     #   > $XDG_CONFIG_HOME/mvm/config.yaml
    with mvm.Database.open(cfg["db_path"]) as db:
        print(db.counts())

Heavier subsystems (``provision``, ``volumes``, ``spaces``, ``cli``, ``api``,
``panel``, ...) are imported lazily on first attribute access so that
``import mvm`` stays cheap and does not require Proxmox to be present::

    import mvm
    mvm.volumes.list_volumes(cfg)

A configuration file is optional: :func:`load_config` merges the defaults
underneath whatever it finds, so a partial (or absent) config is valid.

Standard-library only, plus PyYAML for configuration.
"""

from __future__ import annotations

from typing import Any

from .config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    default_config_path,
    default_db_path,
    home_config_path,
    home_data_path,
    load_config,
    require_config_file,
)
from .db import Database, DbError

__version__ = "0.7.1"

__all__ = [
    "__version__",
    # configuration
    "ConfigError",
    "DEFAULT_CONFIG_PATH",
    "default_config_path",
    "default_db_path",
    "home_config_path",
    "home_data_path",
    "load_config",
    "require_config_file",
    # state store
    "Database",
    "DbError",
]

#: Subsystems exposed as attributes (``mvm.volumes``) and imported on demand.
_SUBMODULES = frozenset(
    {
        "agent",
        "api",
        "cli",
        "config",
        "cpu",
        "db",
        "dns",
        "expose",
        "gpu",
        "images",
        "panel",
        "profiles",
        "provision",
        "providers",
        "pve",
        "reconcile",
        "session",
        "spaces",
        "tokens",
        "volumes",
    }
)


def __getattr__(name: str) -> Any:
    """PEP 562 lazy import for the subsystem modules."""
    if name in _SUBMODULES:
        import importlib

        module = importlib.import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _SUBMODULES)

"""Resource profiles.

Profiles are data, loaded from ``profiles:`` in the config.  The defaults in
config.py are used when the config omits them so a minimal config still works.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import ConfigError
from .gpu import parse_mem

_REQUIRED_KEYS = ("cores", "memory_mb")


@dataclass(frozen=True)
class Profile:
    name: str
    cores: int
    memory_mb: int
    swap_mb: int = 512
    disk_gb: int = 8
    gpu: bool = False
    gpu_mem_mb: int = 0
    unprivileged: bool = True
    features: str = "nesting=1,keyctl=1"
    description: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "cores": self.cores,
            "memory_mb": self.memory_mb,
            "memory_gb": round(self.memory_mb / 1024, 2),
            "swap_mb": self.swap_mb,
            "disk_gb": self.disk_gb,
            "gpu": self.gpu,
            "gpu_mem_mb": self.gpu_mem_mb,
            "unprivileged": self.unprivileged,
            "features": self.features,
            "description": self.description,
        }


def _positive_int(value: Any, what: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{what} must be an integer") from exc
    if number <= 0:
        raise ConfigError(f"{what} must be > 0")
    return number


def load_profiles(cfg: dict[str, Any]) -> dict[str, Profile]:
    raw = cfg.get("profiles") or {}
    if not isinstance(raw, dict) or not raw:
        raise ConfigError("config has no profiles")
    defaults = cfg.get("defaults") or {}
    profiles: dict[str, Profile] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"profile {name!r} must be a mapping")
        for key in _REQUIRED_KEYS:
            if key not in spec:
                raise ConfigError(f"profile {name!r} is missing {key!r}")
        features = spec.get("features", defaults.get("features", "nesting=1,keyctl=1"))
        if isinstance(features, (list, tuple)):
            features = ",".join(str(item) for item in features)
        profiles[name] = Profile(
            name=name,
            cores=_positive_int(spec["cores"], f"profile {name}.cores"),
            memory_mb=_positive_int(spec["memory_mb"], f"profile {name}.memory_mb"),
            swap_mb=int(spec.get("swap_mb", defaults.get("swap_mb", 512))),
            disk_gb=_positive_int(spec.get("disk_gb", 8), f"profile {name}.disk_gb"),
            gpu=bool(spec.get("gpu", False)),
            gpu_mem_mb=parse_mem(spec.get("gpu_mem"), f"profile {name}.gpu_mem"),
            unprivileged=bool(spec.get("unprivileged", True)),
            features=str(features),
            description=str(spec.get("description", "")),
            extra={k: v for k, v in spec.items() if k not in {
                "cores", "memory_mb", "swap_mb", "disk_gb", "gpu", "gpu_mem",
                "unprivileged", "features", "description",
            }},
        )
    return profiles


def get_profile(cfg: dict[str, Any], name: str) -> Profile:
    profiles = load_profiles(cfg)
    if name not in profiles:
        available = ", ".join(sorted(profiles))
        raise ConfigError(f"unknown profile {name!r} (available: {available})")
    return profiles[name]

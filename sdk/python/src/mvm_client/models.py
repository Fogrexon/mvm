"""Frozen, typed views of API objects.

Every model keeps unknown fields in ``extra``.  When the API adds a field the
SDK still parses the object, and the caller can read the new value without
upgrading::

    >>> inst = Instance.from_dict({"name": "pod", "future": 1})
    >>> inst.extra["future"]
    1
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field, fields
from typing import Any, TypeVar

T = TypeVar("T")


def _build(cls: type[T], data: dict[str, Any]) -> T:
    known = {item.name for item in fields(cls)} - {"extra"}
    values = {name: data.get(name) for name in known}
    values["extra"] = {key: value for key, value in data.items() if key not in known}
    return cls(**values)  # type: ignore[call-arg]


class Model:
    """Mixin providing the common ``from_dict`` / ``as_dict`` implementation."""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Model":
        return _build(cls, data)  # type: ignore[arg-type]

    def as_dict(self) -> dict[str, Any]:
        """Known fields plus preserved unknown fields, as a plain dict."""
        out = {item.name: getattr(self, item.name)
               for item in fields(self) if item.name != "extra"}
        out.update(self.extra)
        out["extra"] = self.extra
        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class VolumeAttachment(Model):
    name: str = ""
    path: str = "/workspace"
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_body(self) -> dict[str, Any]:
        return {"name": self.name, "mount_path": self.path}


@dataclass(frozen=True, slots=True, kw_only=True)
class Health(Model):
    status: str | None = None
    service: str | None = None
    version: str | None = None
    local_node: str | None = None
    nodes: Any = None
    mode: str | None = None
    time: str | None = None
    db: Any = None
    pve: Any = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Instance(Model):
    name: str | None = None
    vmid: int | None = None
    node: str | None = None
    profile: str | None = None
    state: str | None = None
    gpu: Any = None
    created: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecResult(Model):
    """Result of ``instances.exec``.

    The API currently returns ``stdout``/``stderr`` as JSON strings, so binary
    output is lossy.  ``stdout_bytes`` returns the exact bytes when a future
    API includes ``stdout_b64``; otherwise it re-encodes the text.
    """

    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    success: bool = False
    vmid: int | None = None
    node: str | None = None
    argv: Any = None
    kind: str | None = None
    name: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def stdout_bytes(self) -> bytes:
        encoded = self.extra.get("stdout_b64")
        if isinstance(encoded, str):
            return base64.b64decode(encoded)
        return self.stdout.encode("utf-8", "surrogateescape")

    @property
    def stderr_bytes(self) -> bytes:
        encoded = self.extra.get("stderr_b64")
        if isinstance(encoded, str):
            return base64.b64decode(encoded)
        return self.stderr.encode("utf-8", "surrogateescape")


@dataclass(frozen=True, slots=True, kw_only=True)
class Volume(Model):
    name: str | None = None
    path: str | None = None
    host_path: str | None = None
    instances: Any = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Node(Model):
    node: str | None = None
    status: str | None = None
    cpu: Any = None
    memory: Any = None
    disk: Any = None
    gpus: Any = None
    placement: Any = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Gpu(Model):
    id: str | None = None
    name: str | None = None
    leased_to: str | None = None
    state: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Profile(Model):
    name: str | None = None
    cores: int | None = None
    memory: int | None = None
    disk: int | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class CpuSample(Model):
    node: str | None = None
    cores: Any = None
    history: Any = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Token(Model):
    id: int | None = None
    instance: str | None = None
    actions: Any = None
    targets: Any = None
    expires_at: str | None = None
    note: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Exposure(Model):
    name: str | None = None
    instance: str | None = None
    guest_port: int | None = None
    listen_port: int | None = None
    address: str | None = None
    listening: Any = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Operation(Model):
    id: Any = None
    time: str | None = None
    action: str | None = None
    target: str | None = None
    status: str | None = None
    detail: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class NameEntry(Model):
    name: str | None = None
    vmid: int | None = None
    address: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateInfo(Model):
    current: str | None = None
    latest: str | None = None
    available: bool | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Session(Model):
    id: str | None = None
    name: str | None = None
    state: str | None = None
    created_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Provider(Model):
    name: str | None = None
    kind: str | None = None
    reachable: bool | None = None
    version: str | None = None
    url: str | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

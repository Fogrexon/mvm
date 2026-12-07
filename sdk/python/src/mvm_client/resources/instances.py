"""Instance lifecycle, exec and logs."""

from __future__ import annotations

import base64
from typing import Any, Iterable

from ..models import ExecResult, Instance, VolumeAttachment
from ._base import Resource, seg


class InstancesResource(Resource):
    def list(self) -> list[Instance]:
        payload = self._get("/v1/instances")
        return [Instance.from_dict(row) for row in payload["instances"]]

    def get(self, name: str) -> Instance:
        """One instance.  The API answers with ``{"instance": {...}, "state",
        "live", "config", "gpu_lease", ...}``; the row is flattened so
        ``.name`` / ``.vmid`` work, and the rest stays in ``extra``."""
        payload = self._get(f"/v1/instances/{seg(name)}")
        row = payload.get("instance") if isinstance(payload, dict) else None
        if isinstance(row, dict):
            payload = {**row, **{k: v for k, v in payload.items() if k != "instance"}}
        return Instance.from_dict(payload)

    def create(
        self,
        name: str,
        profile: str = "lightweight",
        *,
        template: str | None = None,
        volumes: Iterable[VolumeAttachment | dict[str, Any] | str] | None = None,
        gpu: str | bool | None = None,
        gpu_mode: str | None = None,
        gpu_mem: str | int | None = None,
        ip: str | None = None,
        onboot: bool | None = None,
        tags: list[str] | None = None,
        cores: int | None = None,
        memory: int | None = None,
        start: bool | None = None,
        dry_run: bool | None = None,
    ) -> Instance:
        body: dict[str, Any] = {"name": name, "profile": profile}
        if volumes is not None:
            specs = []
            for item in volumes:
                if isinstance(item, VolumeAttachment):
                    specs.append(item.to_body())
                elif isinstance(item, str):
                    specs.append(item)
                else:
                    specs.append(dict(item))
            body["volumes"] = specs
        for key, value in (
            ("template", template), ("gpu", gpu), ("gpu_mode", gpu_mode),
            ("gpu_mem", gpu_mem), ("ip", ip), ("onboot", onboot), ("tags", tags), ("cores", cores),
            ("memory", memory), ("start", start), ("dry_run", dry_run),
        ):
            if value is not None:
                body[key] = value
        # No size_hint: the field was removed from the API in 0.8.0.
        return Instance.from_dict(self._post("/v1/instances", body=body))

    def start(self, name: str, *, retry: bool | None = None) -> Instance:
        return Instance.from_dict(self._power(name, "start", retry=retry))

    def stop(self, name: str, *, retry: bool | None = None) -> Instance:
        return Instance.from_dict(self._power(name, "stop", retry=retry))

    def restart(self, name: str, *, retry: bool | None = None) -> Instance:
        # Not idempotent: retrying after a timeout would reboot the guest again.
        return Instance.from_dict(self._power(name, "restart", retry=retry,
                                              idempotent=False))

    def _power(self, name: str, action: str, *, retry: bool | None,
               idempotent: bool = True) -> dict[str, Any]:
        # start/stop are idempotent and therefore retryable by default.
        return self._post(f"/v1/instances/{seg(name)}/{action}",
                          idempotent=idempotent, retry=retry)

    def exec(
        self,
        name: str,
        command: list[str] | tuple[str, ...],
        *,
        timeout: float = 120,
        stdin: bytes | None = None,
        retry: bool | None = False,
        generic: bool = False,
        client_timeout: float | None = None,
    ) -> ExecResult:
        body: dict[str, Any] = {
            "command": [str(part) for part in command],
            "timeout": timeout,
        }
        if stdin is not None:
            body["stdin_b64"] = base64.b64encode(bytes(stdin)).decode("ascii")
        path = "/v1/exec" if generic else f"/v1/instances/{seg(name)}/exec"
        if generic:
            body["guest"] = name
        # exec is not retried by default: it may have side effects.
        return ExecResult.from_dict(self._post(
            path, body=body, retry=retry, timeout=client_timeout))

    def logs(self, name: str, *, lines: int = 100) -> dict[str, Any]:
        return self._post("/v1/logs", body={"guest": name, "lines": lines})

    def destroy(
        self, name: str, *, force: bool = False, dry_run: bool = False
    ) -> dict[str, Any]:
        return self._delete(f"/v1/instances/{seg(name)}",
                            params={"force": str(force).lower(),
                                    "dry_run": str(dry_run).lower()})

    def agent(self, name: str) -> dict[str, Any]:
        return self._post(f"/v1/instances/{seg(name)}/agent")

    def gpu_mode(self, name: str, mode: str) -> dict[str, Any]:
        return self._post(f"/v1/instances/{seg(name)}/gpu-mode", body={"mode": mode})

    def gpu_mem(self, name: str, mem: str | int) -> dict[str, Any]:
        """Set the VRAM reservation (``"6G"``, MiB as an int, or 0 to drop it)."""
        return self._post(f"/v1/instances/{seg(name)}/gpu-mem", body={"mem": mem})

    def gpu_attach(
        self, name: str, gpu: str | None = None, *, mode: str | None = None,
        mem: str | int | None = None,
    ) -> dict[str, Any]:
        """Attach a GPU to a *stopped* instance (refused while it runs).

        ``gpu`` is an id or ``node:id``; omitted, the first online GPU on the
        instance's node.  The lease is taken at the next start.
        """
        body = {key: value for key, value in
                (("gpu", gpu), ("mode", mode), ("mem", mem)) if value not in (None, "")}
        return self._post(f"/v1/instances/{seg(name)}/gpu", body=body)

    def gpu_detach(self, name: str) -> dict[str, Any]:
        """Detach the GPU from a *stopped* instance (refused while it runs)."""
        return self._delete(f"/v1/instances/{seg(name)}/gpu")

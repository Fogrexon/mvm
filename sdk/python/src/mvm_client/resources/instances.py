"""Instance lifecycle, exec and logs."""

from __future__ import annotations

import base64
from typing import Any, Iterable

from ..models import ExecResult, Instance, VolumeAttachment
from ._base import Resource


class InstancesResource(Resource):
    def list(self, *, provider: str | None = None) -> list[Instance]:
        params = {"provider": provider} if provider else None
        payload = self._get("/v1/instances", params=params)
        return [Instance.from_dict(row) for row in payload["instances"]]

    def get(self, name: str) -> Instance:
        return Instance.from_dict(self._get(f"/v1/instances/{name}"))

    def create(
        self,
        name: str,
        profile: str = "lightweight",
        *,
        template: str | None = None,
        volumes: Iterable[VolumeAttachment | dict[str, Any] | str] | None = None,
        gpu: str | bool | None = None,
        gpu_mode: str | None = None,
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
            ("ip", ip), ("onboot", onboot), ("tags", tags), ("cores", cores),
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
        return Instance.from_dict(self._power(name, "restart", retry=retry))

    def _power(self, name: str, action: str, *, retry: bool | None) -> dict[str, Any]:
        # start/stop/restart are idempotent and therefore retryable by default.
        return self._post(f"/v1/instances/{name}/{action}", idempotent=True,
                          retry=retry)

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
        path = "/v1/exec" if generic else f"/v1/instances/{name}/exec"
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
        return self._delete(f"/v1/instances/{name}",
                            params={"force": str(force).lower(),
                                    "dry_run": str(dry_run).lower()})

    def agent(self, name: str) -> dict[str, Any]:
        return self._post(f"/v1/instances/{name}/agent")

    def gpu_mode(self, name: str, mode: str) -> dict[str, Any]:
        return self._post(f"/v1/instances/{name}/gpu-mode", body={"mode": mode})

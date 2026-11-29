"""LAN port exposures."""

from __future__ import annotations

from typing import Any

from ..models import Exposure
from ._base import Resource


class ExposesResource(Resource):
    def list(self) -> list[Exposure]:
        payload = self._get("/v1/exposures")
        return [Exposure.from_dict(row) for row in payload["exposures"]]

    def create(self, name: str, instance: str, port: int, *,
               listen_port: int | None = None) -> Exposure:
        body: dict[str, Any] = {
            "name": name, "instance": instance, "guest_port": int(port),
        }
        if listen_port is not None:
            body["listen_port"] = int(listen_port)
        return Exposure.from_dict(self._post("/v1/exposures", body=body))

    def remove(self, name: str) -> dict[str, Any]:
        return self._delete(f"/v1/exposures/{name}")

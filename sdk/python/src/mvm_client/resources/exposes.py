"""Published ports (operator only)."""

from __future__ import annotations

from typing import Any

from ..models import Exposure
from ._base import Resource, seg


class ExposesResource(Resource):
    def list(self) -> list[Exposure]:
        payload = self._get("/v1/exposures")
        return [Exposure.from_dict(row) for row in payload["exposures"]]

    def create(self, name: str, instance: str, port: int, *, bind: str,
               listen_port: int | None = None) -> Exposure:
        """Publish ``instance:port`` on the host address ``bind``.

        ``bind`` is required: ``"127.0.0.1"`` keeps the listener on the host,
        any other host address publishes it there.  ``0.0.0.0`` is refused.
        """
        body: dict[str, Any] = {
            "name": name, "instance": instance, "guest_port": int(port),
            "bind": bind,
        }
        if listen_port is not None:
            body["listen_port"] = int(listen_port)
        return Exposure.from_dict(self._post("/v1/exposures", body=body))

    def remove(self, name: str) -> dict[str, Any]:
        return self._delete(f"/v1/exposures/{seg(name)}")

"""Node overview and guest inventory (raw payloads: reports keep their shape)."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class NodesResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/nodes")


class GuestsResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/guests")


class IpPoolResource(Resource):
    def report(self) -> dict[str, Any]:
        return self._get("/v1/ip-pool")


class ProvidersResource(Resource):
    def list(self) -> list[dict[str, Any]]:
        # /v1/providers is a JSON array, not an object.
        return self._get("/v1/providers")

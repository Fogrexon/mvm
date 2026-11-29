"""Node overview and IP pool usage (raw payloads: reports keep their shape)."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class NodesResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/nodes")


class IpPoolResource(Resource):
    def report(self) -> dict[str, Any]:
        return self._get("/v1/ip-pool")

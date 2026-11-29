"""Per-core CPU sampling."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class CpuResource(Resource):
    def sample(self, node: str | None = None, *, history: bool = True) -> dict[str, Any]:
        params: dict[str, Any] = {"history": "1" if history else "0"}
        if node:
            params["node"] = node
        return self._get("/v1/cpu", params=params)

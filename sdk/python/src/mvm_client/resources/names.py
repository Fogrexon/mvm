"""Pod-to-pod DNS names."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class NamesResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/names")

    def sync(self, name: str | None = None) -> dict[str, Any]:
        return self._post("/v1/names/sync", body={"name": name} if name else {})

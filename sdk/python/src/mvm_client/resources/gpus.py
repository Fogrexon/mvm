"""GPU leases."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class GpusResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/gpus")

"""GPU leases."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class GpusResource(Resource):
    def list(self, *, usage: bool = True) -> dict[str, Any]:
        """GPUs, leases, VRAM capacity/reservations and (``usage``) live use."""
        return self._get("/v1/gpus", params=None if usage else {"usage": "0"})

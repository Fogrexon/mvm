"""Audit / operations journal."""

from __future__ import annotations

from typing import Any

from ..models import Operation
from ._base import Resource


class OperationsResource(Resource):
    def list(self, limit: int = 20) -> list[Operation]:
        payload = self._get("/v1/operations", params={"limit": limit})
        return [Operation.from_dict(row) for row in payload["operations"]]

"""Health check (also run once at client construction)."""

from __future__ import annotations

from ..models import Health
from ._base import Resource


class HealthResource(Resource):
    def __call__(self) -> Health:
        return Health.from_dict(self._get("/v1/health"))

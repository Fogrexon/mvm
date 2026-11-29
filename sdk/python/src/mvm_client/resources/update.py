"""Self-update check/apply (usually 403 for an agent token)."""

from __future__ import annotations

from typing import Any

from ..models import UpdateInfo
from ._base import Resource


class UpdateResource(Resource):
    def check(self) -> UpdateInfo:
        return UpdateInfo.from_dict(self._get("/v1/update"))

    def apply(self, *, no_restart: bool = False) -> dict[str, Any]:
        return self._post("/v1/update", body={"no_restart": no_restart})

"""Spawn profiles."""

from __future__ import annotations

from typing import Any

from ._base import Resource


class ProfilesResource(Resource):
    def list(self) -> dict[str, Any]:
        return self._get("/v1/profiles")

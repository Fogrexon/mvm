"""Token administration (admin/`tokens` action only)."""

from __future__ import annotations

from typing import Any

from ..models import Token
from ._base import Resource


class TokensResource(Resource):
    def list(self) -> list[Token]:
        payload = self._get("/v1/tokens")
        return [Token.from_dict(row) for row in payload["tokens"]]

    def issue(self, *, instance: str, actions: Any = None, ttl: Any = None,
              targets: Any = None, exec_targets: Any = None,
              spawn_profiles: Any = None, spawn_gpu: Any = None,
              spawn_volumes: Any = None, spawn_templates: Any = None,
              max_children: int = 0, note: str = "",
              install: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {"instance": instance, "max_children": max_children}
        for key, value in (
            ("actions", actions), ("ttl", ttl), ("targets", targets),
            ("exec_targets", exec_targets), ("spawn_profiles", spawn_profiles),
            ("spawn_gpu", spawn_gpu), ("spawn_volumes", spawn_volumes),
            ("spawn_templates", spawn_templates), ("note", note),
            ("install", install or None),
        ):
            if value is not None:
                body[key] = value
        return self._post("/v1/tokens", body=body)

    def revoke(self, token_id: int) -> dict[str, Any]:
        return self._delete(f"/v1/tokens/{int(token_id)}")

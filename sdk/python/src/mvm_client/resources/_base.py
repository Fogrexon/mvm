"""Shared base for resource classes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from ..client import MvmClient


class Resource:
    def __init__(self, client: "MvmClient") -> None:
        self._client = client

    def _get(self, path: str, **kwargs: Any) -> Any:
        return self._client.request("GET", path, **kwargs)

    def _post(self, path: str, *, body: dict[str, Any] | None = None,
              **kwargs: Any) -> Any:
        return self._client.request("POST", path, body=body or {}, **kwargs)

    def _delete(self, path: str, **kwargs: Any) -> Any:
        return self._client.request("DELETE", path, **kwargs)

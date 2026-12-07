"""Shared base for resource classes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:  # pragma: no cover
    from ..client import MvmClient


def seg(value: Any) -> str:
    """One URL path segment.  ``?``, ``#`` and ``/`` in a name are encoded, so
    e.g. ``destroy("pod?force=true#", dry_run=True)`` cannot turn into a real,
    forced destroy."""
    return quote(str(value), safe="")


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

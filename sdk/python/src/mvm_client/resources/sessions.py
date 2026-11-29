"""Persistent operator sessions.

These routes exist only on the local unix socket: attaching hijacks the
caller's terminal, so an HTTP client cannot use them.  The methods are present
with the names from the design and fail with a clear, typed error instead of
silently producing a confusing HTTP failure.
"""

from __future__ import annotations

from typing import Any

from ..errors import MvmUnsupportedError
from ..models import Session
from ._base import Resource

_REASON = ("sessions need the local operator socket; use MvmClient(socket=...) "
           "with a terminal, or POST /v1/exec for non-interactive commands")


class SessionsResource(Resource):
    def list(self) -> list[Session]:
        return self._unsupported()

    def create(self, **kwargs: Any) -> Session:
        return self._unsupported()

    def delete(self, name: str) -> dict[str, Any]:
        return self._unsupported()

    def attach(self, name: str) -> dict[str, Any]:
        return self._unsupported()

    @staticmethod
    def _unsupported() -> Any:
        raise MvmUnsupportedError(_REASON, code="operator-socket")

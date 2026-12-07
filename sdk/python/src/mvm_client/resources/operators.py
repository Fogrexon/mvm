"""Local accounts allowed to use the operator unix socket."""

from __future__ import annotations

from typing import Any

from ._base import Resource, seg


class OperatorsResource(Resource):
    """Manage the operator allowlist.

    The API serves these routes to an operator-socket peer (uid authentication)
    or to the admin bearer token; an agent token gets the normal 403.
    """

    def list(self) -> dict[str, Any]:
        """Return ``file``, ``groups`` and ``operators`` rows (``entry``/``uid``/``user``)."""
        return self._get("/v1/operators")

    def add(self, user: str) -> dict[str, Any]:
        """Add the local account ``user`` to the allowlist."""
        return self._post("/v1/operators", body={"user": user})

    def remove(self, user: str) -> dict[str, Any]:
        """Remove ``user`` from the allowlist."""
        return self._delete(f"/v1/operators/{seg(user)}")

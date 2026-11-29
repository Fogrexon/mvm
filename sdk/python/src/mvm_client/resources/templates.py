"""Built-in LXC template cache."""

from __future__ import annotations

from ..models import Template
from ._base import Resource


class TemplatesResource(Resource):
    def list(self, *, timeout: float = 120.0) -> list[Template]:
        """List baked templates in the host cache (``name`` / ``path`` / ``size_bytes``)."""
        payload = self._get("/v1/templates", timeout=timeout)
        return [Template.from_dict(row) for row in payload["templates"]]

    def build(
        self,
        template: str,
        *,
        name: str | None = None,
        timeout: float = 3600.0,
    ) -> Template:
        """Bake the builtin template directory ``template`` into the cache.

        ``name`` defaults to ``mvm-<template>.tar.zst``.  A bake clones and
        boots guests, so the default HTTP deadline is one hour (the same value
        ``mvm template build`` uses); pass ``timeout`` for a slower host.
        """
        body = {
            "name": name or f"mvm-{template}.tar.zst",
            "source": {"kind": "builtin", "template": template},
        }
        return Template.from_dict(
            self._post("/v1/templates/build", body=body, timeout=timeout)
        )

"""Host volume registry."""

from __future__ import annotations

from typing import Any

from ..models import Volume
from ._base import Resource, seg


class VolumesResource(Resource):
    def list(self) -> list[Volume]:
        payload = self._get("/v1/volumes")
        return [Volume.from_dict(row) for row in payload["volumes"]]

    def get(self, name: str) -> Volume:
        return Volume.from_dict(self._get(f"/v1/volumes/{seg(name)}"))

    def create(self, name: str) -> Volume:
        return Volume.from_dict(self._post("/v1/volumes", body={"name": name}))

    def adopt(self, source: str, *, name: str | None = None) -> Volume:
        body = {"source": source}
        if name:
            body["name"] = name
        return Volume.from_dict(self._post("/v1/volumes/adopt", body=body))

    def remove(self, name: str, *, force: bool = False,
               keep_directory: bool = False) -> dict[str, Any]:
        return self._delete(f"/v1/volumes/{seg(name)}", params={
            "force": str(force).lower(),
            "keep_directory": str(keep_directory).lower(),
        })

    def attach(self, name: str, instance: str, path: str = "/workspace",
               *, shared: bool = False, no_restart: bool = False) -> dict[str, Any]:
        return self._post(f"/v1/volumes/{seg(name)}/attach", body={
            "instance": instance, "mount_path": path,
            "shared": shared, "no_restart": no_restart,
        })

    def detach(self, name: str, instance: str | None = None,
               *, no_restart: bool = False) -> dict[str, Any]:
        body: dict[str, Any] = {"no_restart": no_restart}
        if instance:
            body["instance"] = instance
        return self._post(f"/v1/volumes/{seg(name)}/detach", body=body)

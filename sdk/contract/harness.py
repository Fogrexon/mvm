"""In-process mvm API server for the language-independent conformance cases.

The SDKs are tested against the *real* ``mvm.api.Api`` handler (routing,
authentication, error mapping and ``_stdin_bytes`` are not mocked).  Only the
Proxmox-facing objects are replaced with deterministic stand-ins, the same
technique the repository's other smoke tests use.

    python3 sdk/contract/harness.py REPO INFOFILE
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class StubPve:
    local_node = "node1"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def nodes(self) -> list[dict[str, Any]]:
        return [{"node": "node1", "status": "online"}]

    def pve_version(self) -> str:
        return "8.2.0"

    def is_local(self, node: str) -> bool:
        return node == self.local_node

    def run(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError("the conformance harness must not call pct directly")


class StubProvisioner:
    def __init__(self, cfg: dict[str, Any], db: Any, pve: Any) -> None:
        self.cfg, self.db, self.pve = cfg, db, pve

    def list_instances(self) -> list[dict[str, Any]]:
        return [{"name": "pod", "vmid": 123, "node": "node1",
                 "profile": "lightweight", "state": "running", "gpu": None,
                 "created": "2026-01-01T00:00:00Z", "future_field": "keep-me"}]

    def inspect(self, name: str) -> dict[str, Any]:
        # The real Provisioner.inspect() shape: the row nested under
        # "instance", live state and config beside it.
        return {"instance": {"name": name, "vmid": 123, "node": "node1",
                             "profile": "lightweight", "state": "running",
                             "gpu_id": None, "created_at": "2026-01-01T00:00:00Z",
                             "future_field": "keep-me"},
                "node": "node1", "state": "running", "live": None,
                "config": {}, "gpu_lease": None, "gpu_leases": [], "volumes": []}

    def exec(self, name: str, command: Any, *, timeout: int = 120,
             stdin: bytes | None = None) -> dict[str, Any]:
        argv = [str(part) for part in command]
        if argv and argv[0] == "__sleep__":
            # Deterministic timeout case: the real handler stays busy while the
            # SDK's own deadline fires.
            time.sleep(1.0)
            return {"vmid": 123, "node": "node1", "argv": argv,
                    "returncode": 0, "stdout": "slept\n", "stderr": "",
                    "success": True, "kind": "managed", "name": name}
        proc = subprocess.run(argv, input=stdin if stdin is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=10, check=False)
        return {
            "vmid": 123, "node": "node1", "argv": argv,
            "returncode": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", "replace"),
            "stderr": proc.stderr.decode("utf-8", "replace"),
            "success": proc.returncode == 0, "kind": "managed", "name": name,
        }

    def start(self, name: str) -> dict[str, Any]:
        return {"name": name, "state": "running"}

    def stop(self, name: str) -> dict[str, Any]:
        return {"name": name, "state": "stopped"}

    def restart(self, name: str) -> dict[str, Any]:
        return {"name": name, "state": "running"}

    def logs(self, name: str, *, lines: int = 100) -> dict[str, Any]:
        return {"name": name, "lines": lines, "text": "line\n"}

    def guest_names(self) -> dict[str, str]:
        return {"pod": "192.168.11.123"}

    def sync_names(self, name: str | None = None) -> dict[str, Any]:
        return {"synced": name or "all"}

    def nodes_overview(self) -> dict[str, Any]:
        return {"nodes": [{"node": "node1", "status": "online"}]}

    def gpus(self, measure: bool = True) -> dict[str, Any]:
        return {"gpus": [], "leases": []}

    def profiles(self) -> dict[str, Any]:
        return {"lightweight": {"cores": 2, "memory": 2048}}

    def ip_pool_report(self) -> dict[str, Any]:
        return {"pool": [], "used": 0}

    def infra_guests(self) -> dict[str, Any]:
        return {"guests": []}


class StubVolumes:
    def __init__(self, cfg: dict[str, Any], db: Any, pve: Any) -> None:
        self.cfg, self.db, self.pve = cfg, db, pve

    def list(self) -> list[dict[str, Any]]:
        return [{"name": "data", "path": "/mnt/volumes/data",
                 "future_field": "keep-me"}]

    def inspect(self, name: str) -> dict[str, Any]:
        return {"name": name, "path": f"/mnt/volumes/{name}"}

    def create(self, name: str) -> dict[str, Any]:
        return {"name": name, "created": True}

    def adopt(self, source: str, *, name: str = "") -> dict[str, Any]:
        return {"source": source, "name": name or "adopted"}

    def remove(self, name: str, *, force: bool = False,
               keep_directory: bool = False) -> dict[str, Any]:
        return {"name": name, "removed": True}

    def attach(self, name: str, instance: str, path: str | None = None,
               *, no_restart: bool = False, shared: bool = False) -> dict[str, Any]:
        return {"volume": name, "instance": instance,
                "mount_path": path or "/workspace"}

    def detach(self, name: str, instance: str | None = None,
               *, no_restart: bool = False) -> dict[str, Any]:
        return {"volume": name, "instance": instance, "detached": True}


def main() -> int:
    if len(sys.argv) != 3:
        raise SystemExit("usage: harness.py REPO INFOFILE")
    repo = Path(sys.argv[1]).resolve()
    info_path = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(repo))
    # Fresh state per run: never reuse a token hash from a previous smoke run.
    tmp = Path(tempfile.mkdtemp(prefix="mvm-sdk-harness-"))

    from mvm import api as api_mod
    from mvm import db as db_mod
    from mvm import tokens as tokens_mod

    admin_token = "sdk-admin-token"
    limited_token = "sdk-limited-token"
    info_path.parent.mkdir(parents=True, exist_ok=True)
    token_path = tmp / "token"
    token_path.write_text(admin_token + "\n", encoding="utf-8")
    token_path.chmod(0o600)
    db_path = tmp / "harness.sqlite"
    with db_mod.Database.open(str(db_path)) as db:
        db.insert_token(token_hash=tokens_mod.hash_token(limited_token),
                        instance="pod", actions="inspect,exec")

    cfg: dict[str, Any] = {
        "db_path": str(db_path),
        "token_file": str(token_path),
        "instance_prefix": "mvm-",
        "api": {
            "socket": "",
            "max_body_bytes": 1024 * 1024,
            "max_stdin_bytes": 32,  # makes the 413 case small and fast
        },
    }

    api_mod.Pve = StubPve
    api_mod.Provisioner = StubProvisioner
    api_mod.Volumes = StubVolumes
    api = api_mod.Api(cfg)
    handler = api_mod.make_handler(api)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    info_path.write_text(json.dumps({
        "base_url": f"http://127.0.0.1:{server.server_address[1]}",
        "token": admin_token,
        "limited_token": limited_token,
    }), encoding="utf-8")
    print(f"harness ready at {server.server_address[1]}", flush=True)
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

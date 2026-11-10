#!/bin/sh
# Smoke test for mvm multi-provider support.
#
# Runs as a normal user: no root, no Proxmox, no live mvm-api.  A stub mvm API
# is started on a loopback port to exercise the real RemoteClient code path.
#
#   ./tests/providers_smoke.sh
#
# Exit code 0 = every check passed.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm.config import ConfigError, load_config, providers_settings  # noqa: E402
from mvm.providers import (  # noqa: E402
    ProviderConfigError,
    ProviderError,
    ProviderRegistry,
    RemoteClient,
    build_create_body,
    local_status,
    probe_all,
)

TOKEN = "smoke-token-0123456789abcdef"
CHECKS = 0


def check(condition, message):
    global CHECKS
    CHECKS += 1
    if not condition:
        raise SystemExit(f"FAIL: {message}")
    print(f"ok {CHECKS:02d} - {message}")


# ---------------------------------------------------------------------------
# stub mvm API
# ---------------------------------------------------------------------------
class StubApi(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def _send(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def do_GET(self):  # noqa: N802
        if not self._authorized():
            self._send(401, {"error": "missing or invalid bearer token"})
            return
        if self.path == "/v1/health":
            self._send(200, {
                "status": "ok",
                "service": "mvm-api",
                "version": "9.9.9-smoke",
                "nodes": [{"node": "stub", "status": "online"}],
                "db": {"path": "/tmp/x", "counts": {"instances": 2}},
            })
        elif self.path == "/v1/instances":
            self._send(200, {"instances": [
                {"name": "alpha", "vmid": 351, "state": "running"},
                {"name": "beta", "vmid": 352, "state": "stopped"},
            ]})
        else:
            self._send(404, {"error": "no route"})

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            self._send(401, {"error": "missing or invalid bearer token"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/v1/reconcile":
            self._send(200, {"ok": True, "fix": body.get("fix")})
        else:
            self._send(404, {"error": "no route"})


server = ThreadingHTTPServer(("127.0.0.1", 0), StubApi)
server.daemon_threads = True
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

workspace = tempfile.mkdtemp(prefix="mvm-providers-smoke-")
token_path = os.path.join(workspace, "stub.token")
with open(token_path, "w", encoding="utf-8") as handle:
    handle.write(TOKEN + "\n")
os.chmod(token_path, 0o600)

loose_token_path = os.path.join(workspace, "loose.token")
with open(loose_token_path, "w", encoding="utf-8") as handle:
    handle.write(TOKEN + "\n")
os.chmod(loose_token_path, 0o644)

config_path = os.path.join(workspace, "config.yaml")
with open(config_path, "w", encoding="utf-8") as handle:
    handle.write(f"""\
nodes: auto
db_path: {workspace}/mvm.db
token_file: {workspace}/local.token
providers:
  - name: stub
    url: http://127.0.0.1:{port}
    token_file: {token_path}
    timeout: 5
  - name: dead
    url: http://127.0.0.1:9
    timeout: 2
  - name: loose
    url: http://127.0.0.1:{port}
    token_file: {loose_token_path}
""")

cfg = load_config(config_path)

# ---------------------------------------------------------------------------
# config schema
# ---------------------------------------------------------------------------
entries = providers_settings(cfg)
check([item["name"] for item in entries] == ["local", "stub", "dead", "loose"],
      "local provider is implicit and listed first")
check(entries[0] == {"name": "local", "kind": "local"},
      "local provider entry is minimal (no url)")
stub_entry = entries[1]
check(stub_entry["kind"] == "remote" and stub_entry["url"] == f"http://127.0.0.1:{port}",
      "remote provider keeps its url")
check(stub_entry["verify_tls"] is True and stub_entry["timeout"] == 5,
      "verify_tls defaults to true and timeout is honoured")
check(entries[3]["token_file"] == loose_token_path,
      "explicit token_file is honoured")
check(entries[2]["token_file"].endswith("/etc/mvm/providers/dead.token"),
      "token_file defaults to /etc/mvm/providers/<name>.token")

bad = load_config(config_path)
bad["providers"] = [{"name": "broken", "url": "ftp://nope"}]
try:
    providers_settings(bad)
except ConfigError as exc:
    check("http" in str(exc) or "url" in str(exc), "non-http provider url is rejected")
else:
    raise SystemExit("FAIL: non-http provider url was accepted")

bad["providers"] = [{"name": "x", "url": "http://a"}, {"name": "x", "url": "http://b"}]
try:
    providers_settings(bad)
except ConfigError:
    check(True, "duplicate provider names are rejected")
else:
    raise SystemExit("FAIL: duplicate provider names were accepted")

bad["providers"] = [{"name": "local", "url": "http://nope"}]
try:
    providers_settings(bad)
except ConfigError:
    check(True, "the local provider may not carry a url")
else:
    raise SystemExit("FAIL: local provider accepted a url")

# ---------------------------------------------------------------------------
# strict name resolution
# ---------------------------------------------------------------------------
registry = ProviderRegistry.from_config(cfg)
check(registry.names() == ["local", "stub", "dead", "loose"],
      "registry exposes every configured provider")
check(registry.get(None).name == "local" and registry.get("").name == "local",
      "no --provider means the local provider")
try:
    registry.get("vps9")
except ProviderConfigError as exc:
    check("vps9" in str(exc) and "local" in str(exc),
          "unknown provider is an error naming the configured ones")
else:
    raise SystemExit("FAIL: unknown provider resolved silently")

# ---------------------------------------------------------------------------
# remote client
# ---------------------------------------------------------------------------
client = RemoteClient(registry.get("stub"))
status = client.probe()
check(status["reachable"] is True, "stub provider probes as reachable")
check(status["version"] == "9.9.9-smoke", "probe reports the remote version")
check(status["nodes"] == 1 and status["guests"] == 2,
      "probe reports node and instance counts")
check(set(status) == {"name", "kind", "url", "reachable", "version",
                      "nodes", "guests", "error"},
      "remote status has the documented API shape")

instances = client.list_instances()
check([row["name"] for row in instances] == ["alpha", "beta"],
      "remote instance list is fetched over HTTP")
check(client.reconcile(fix=False)["ok"] is True, "remote reconcile works")

# ---------------------------------------------------------------------------
# token handling
# ---------------------------------------------------------------------------
loose = RemoteClient(registry.get("loose"))
loose_status = loose.probe()
check(loose_status["reachable"] is False, "a 0644 token file is refused")
check("0600" in (loose_status["error"] or ""),
      "the error explains the required 0600 mode")
check(TOKEN not in (loose_status["error"] or ""),
      "the error never contains the token")

missing = RemoteClient(registry.get("dead"))
missing_status = missing.probe()
check(missing_status["reachable"] is False,
      "an unreachable provider reports reachable:false")
check(bool(missing_status["error"]),
      "an unreachable provider carries a short error string")
check(TOKEN not in json.dumps(missing_status),
      "unreachable status never contains a token")

# ---------------------------------------------------------------------------
# aggregate probe (bounded, parallel, never raises)
# ---------------------------------------------------------------------------
fake_local = {
    "name": "local", "kind": "local", "reachable": True, "version": "0.3.0",
    "nodes": 1, "guests": 0, "error": None,
}
started = time.time()
statuses = probe_all(cfg, local_probe=lambda: fake_local)
elapsed = time.time() - started
check([item["name"] for item in statuses] == ["local", "stub", "dead", "loose"],
      "probe_all returns every provider, local first")
by_name = {item["name"]: item for item in statuses}
check(by_name["local"]["reachable"] and by_name["stub"]["reachable"],
      "probe_all probes the local and stub providers")
check(by_name["dead"]["reachable"] is False,
      "probe_all reports the dead provider instead of raising")
check(elapsed < 20, f"probe_all stayed bounded ({elapsed:.2f}s)")

# local status shape, without touching Proxmox
class FakePve:
    def nodes(self):
        return [{"node": "n1"}]


class FakeDb:
    def counts(self):
        return {"instances": 5}

    def close(self):
        pass


local = local_status(cfg, db=FakeDb(), pve=FakePve())
check(local == {"name": "local", "kind": "local", "reachable": True,
                "version": local["version"], "nodes": 1, "guests": 5,
                "error": None},
      "local status matches the /v1/providers entry shape")

# ---------------------------------------------------------------------------
# request bodies stay in sync with the local API client
# ---------------------------------------------------------------------------
body = build_create_body("dev1", {
    "profile": "standard", "volumes": [("data", "/workspace")],
    "start": True, "dry_run": False, "gpu_id": None,
})
check(body["name"] == "dev1" and body["profile"] == "standard",
      "create body carries name and profile")
check(body["volumes"] == [{"name": "data", "mount_path": "/workspace"}],
      "create body serialises volume attachments")

server.shutdown()
print(f"\nproviders smoke: {CHECKS} checks OK")
PY

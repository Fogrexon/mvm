#!/bin/sh
# Smoke test for `mvm exec --stdin`.
#
# Drives the real CLI -> REST body -> API handler -> provisioner -> Pve byte
# path with a 1 MiB random payload.  `pct` is replaced by a tiny local stub that
# only execs the requested command, so the test needs no Proxmox: stdin travels
# through exactly the same subprocess boundary as a real `pct exec`.  The no-
# `--stdin` path is checked in the same run to guard 0.7.1 compatibility.
#
#   ./tests/stdin_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import cli as cli_mod          # noqa: E402
from mvm import pve as pve_mod          # noqa: E402
from mvm.api import ApiError, Api as ApiHandler, make_handler  # noqa: E402

CHECKS = 0


def check(condition, message):
    global CHECKS
    CHECKS += 1
    if not condition:
        raise SystemExit(f"FAIL: {message}")
    print(f"ok {CHECKS:02d} - {message}")


tmp = Path(tempfile.mkdtemp(prefix="mvm-stdin-"))
payload = os.urandom(1024 * 1024)
expected = hashlib.md5(payload).hexdigest()

# A stand-in for `pct exec <vmid> -- <command...>`: same argv boundary, but
# the command runs in this test process's host instead of inside a container.
fake_pct = tmp / "pct"
fake_pct.write_text(
    "#!/bin/sh\nshift 2\n[ \"$1\" = -- ] && shift\nexec \"$@\"\n",
    encoding="utf-8",
)
fake_pct.chmod(0o755)
pve_mod.PCT = str(fake_pct)
pve = pve_mod.Pve(local_node="node1", use_sudo=False)


class StubProvisioner:
    """Only the exec surface the API handler needs."""

    def exec(self, reference, command, *, timeout=120, stdin=None):
        if stdin is None:
            result = pve.exec("node1", 123, command, timeout=timeout)
        else:
            result = pve.exec("node1", 123, command, timeout=timeout, stdin=stdin)
        result["kind"] = "managed"
        result["name"] = "pod"
        return result


LIMIT = 8 * 1024 * 1024
dummy = ApiHandler.__new__(ApiHandler)
dummy.cfg = {"api": {"max_stdin_bytes": LIMIT}}
stub = StubProvisioner()
b64 = base64.b64encode(payload).decode("ascii")
expected_keys = {"vmid", "node", "argv", "returncode", "stdout", "stderr",
                 "success", "kind", "name"}

# -- REST: additive field on both exec routes -------------------------------
status, result = ApiHandler.instance_exec(
    dummy, provisioner=stub, params={"name": "pod"},
    body={"command": ["md5sum"], "stdin_b64": b64},
)
check(status == 200 and result["stdout"].split()[0] == expected,
      f"POST /v1/instances/pod/exec: 1 MiB md5 {expected}")
check(set(result) >= expected_keys and isinstance(result["stdout"], str)
      and isinstance(result["stderr"], str) and result["success"] is True,
      "exec response keeps the 0.7.1 shape and text stdout/stderr")

status, result = ApiHandler.exec_guest(
    dummy, provisioner=stub,
    body={"guest": "123", "command": ["md5sum"], "stdin_b64": b64},
)
check(status == 200 and result["stdout"].split()[0] == expected,
      "POST /v1/exec: 1 MiB md5 matches on the generic route")

try:
    ApiHandler.instance_exec(
        dummy, provisioner=stub, params={"name": "pod"},
        body={"command": ["md5sum"], "stdin_b64": "not base64!!"},
    )
except ApiError as exc:
    check(exc.status == 400, "invalid stdin_b64 is a clean 400")
else:
    check(False, "invalid stdin_b64 must fail")

status, result = ApiHandler.instance_exec(
    dummy, provisioner=stub, params={"name": "pod"},
    body={"command": ["echo", "hello"]},
)
check(status == 200 and result["stdout"] == "hello\n",
      "exec without stdin_b64 behaves like 0.7.1")

# -- decoded payload limit (max_stdin_bytes) -------------------------------
big = os.urandom(LIMIT)
status, result = ApiHandler.instance_exec(
    dummy, provisioner=stub, params={"name": "pod"},
    body={"command": ["md5sum"],
          "stdin_b64": base64.b64encode(big).decode("ascii")})
check(status == 200 and result["stdout"].split()[0] == hashlib.md5(big).hexdigest(),
      "payload exactly at max_stdin_bytes passes")

try:
    ApiHandler.instance_exec(
        dummy, provisioner=stub, params={"name": "pod"},
        body={"command": ["md5sum"],
              "stdin_b64": base64.b64encode(big + b"x").decode("ascii")})
except ApiError as exc:
    check(exc.status == 413 and "too large" in exc.message,
          "one byte over the limit is 413 with a clear message")
else:
    check(False, "one byte over the limit must fail")

# -- Pve.run() still text-only ---------------------------------------------
proc = pve.run([sys.executable, "-c", "print('text-path')"])
check(isinstance(proc.stdout, str) and proc.stdout.strip() == "text-path",
      "Pve.run() still returns decoded text")

# -- CLI: --stdin flag wired end to end over HTTP ---------------------------
seen = []


class StubApi(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        seen.append(body)
        try:
            status, payload = ApiHandler.instance_exec(
                dummy, provisioner=stub, params={"name": "pod"}, body=body)
        except ApiError as exc:
            status, payload = exc.status, {"error": exc.message}
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


server = ThreadingHTTPServer(("127.0.0.1", 0), StubApi)
threading.Thread(target=server.serve_forever, daemon=True).start()
token_path = tmp / "token"
token_path.write_text("smoke-token\n", encoding="utf-8")
token_path.chmod(0o600)
cfg = {"api": {"host": "127.0.0.1", "port": server.server_address[1],
               "socket": ""}, "token_file": str(token_path)}
cli_mod.backend_for = lambda cfg, name: cli_mod.ApiBackend(cfg)


def run_cli(argv, stdin_bytes=None):
    out, err = io.StringIO(), io.StringIO()
    saved_stdin = sys.stdin
    if stdin_bytes is not None:
        class FakeStdin:
            buffer = io.BytesIO(stdin_bytes)
        sys.stdin = FakeStdin()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_mod.cmd_exec(
                cfg, argparse.Namespace(guest="pod", command=argv, timeout=30,
                                        stdin=stdin_bytes is not None,
                                        tty=False, provider=None, output="text"))
    finally:
        sys.stdin = saved_stdin
    return rc, out.getvalue(), err.getvalue()


rc, out, err = run_cli(["md5sum"], payload)
check(rc == 0 and out.split()[0] == expected,
      f"mvm exec pod --stdin -- md5sum: {out.strip()}")
check(seen[-1].get("stdin_b64") == b64,
      "CLI sends the payload only as the additive stdin_b64 field")

saved_stdin = sys.stdin

class FakeStdin:
    buffer = io.BytesIO(payload)

sys.stdin = FakeStdin()
out, err = io.StringIO(), io.StringIO()
try:
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_mod.cmd_exec(
            cfg, argparse.Namespace(guest="pod", command=["--stdin", "md5sum"],
                                    timeout=30, stdin=False, tty=False,
                                    provider=None, output="text"))
finally:
    sys.stdin = saved_stdin
check(rc == 0 and out.getvalue().split()[0] == expected,
      "--stdin after the guest name is accepted (REMAINDER)")

rc, out, err = run_cli(["echo", "legacy"])
check(rc == 0 and out == "legacy\n" and "stdin_b64" not in seen[-1],
      "mvm exec without --stdin is unchanged, no stdin_b64 in the body")

# -- real API transport: 413 delivered, not a broken pipe ------------------
api_cfg = {"token_file": str(tmp / "api-token"), "db_path": str(tmp / "api.db"),
           "api": {"socket": ""}}
api_obj = ApiHandler(api_cfg)


def api_handle(method, path, query, body, **kwargs):
    if method == "POST" and path == "/v1/exec":
        return ApiHandler.exec_guest(dummy, provisioner=stub, body=body)
    if method == "POST" and re.fullmatch(r"/v1/instances/[^/]+/exec", path):
        name = path.rsplit("/", 1)[-1]
        return ApiHandler.instance_exec(
            dummy, provisioner=stub, params={"name": name}, body=body)
    return 404, {"error": "no route"}


api_obj.handle = api_handle
real_server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(api_obj))
threading.Thread(target=real_server.serve_forever, daemon=True).start()
cfg2 = {"api": {"host": "127.0.0.1", "port": real_server.server_address[1],
                "socket": ""},
        "token_file": str(tmp / "client-token")}
Path(cfg2["token_file"]).write_text("smoke-token\n", encoding="utf-8")
Path(cfg2["token_file"]).chmod(0o600)
client = cli_mod.ApiBackend(cfg2)
result = client.exec("pod", ["md5sum"], stdin=big)
check(result["stdout"].split()[0] == hashlib.md5(big).hexdigest(),
      "8 MiB payload passes the derived HTTP body cap")

try:
    client.exec("pod", ["md5sum"], stdin=big + b"x")
except cli_mod.ApiClientError as exc:
    check(exc.status == 413 and "too large" in str(exc),
          "413 reaches the client with 'too large'")
else:
    check(False, "limit+1 must fail with 413")

saved_stdin = sys.stdin
saved_load = cli_mod.load_config


class BigStdin:
    buffer = io.BytesIO(big + b"x")


sys.stdin = BigStdin()
cli_mod.load_config = lambda path: cfg2
err = io.StringIO()
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = cli_mod.main(["--config", str(tmp / "cfg.yaml"), "exec", "pod",
                           "--stdin", "--", "md5sum"])
finally:
    sys.stdin = saved_stdin
    cli_mod.load_config = saved_load
check(rc == 1 and "too large" in err.getvalue()
      and "Broken pipe" not in err.getvalue(),
      "CLI prints the 413 message, not Broken pipe")

# A non-exec route still uses the unchanged general 1 MiB body cap.
import http.client  # noqa: E402
conn = http.client.HTTPConnection("127.0.0.1", real_server.server_address[1],
                                 timeout=30)
conn.request("POST", "/v1/tokens",
             body=json.dumps({"padding": "x" * (1024 * 1024 + 100)}).encode(),
             headers={"Content-Type": "application/json"})
response = conn.getresponse()
response_body = json.loads(response.read())
conn.close()
check(response.status == 413 and "too large" in response_body.get("error", ""),
      "general api.max_body_bytes still rejects 1 MiB+ on other routes")

real_server.shutdown()
real_server.server_close()
server.shutdown()
server.server_close()
print(f"all {CHECKS} checks passed")
PY

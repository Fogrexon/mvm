#!/bin/sh
# Smoke test for the operator unix socket (uid-authenticated, no token).
#
# Runs as a normal user: no root, no Proxmox.  A real mvm-api is started on a
# temporary socket + loopback port with the current user's primary group as
# the socket group, then exercised through the real CLI client code.
#
#   ./tests/socket_smoke.sh
#
# Exit code 0 = every check passed.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import grp
import json
import os
import pwd
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import api as api_mod, tokens as tokens_mod  # noqa: E402
from mvm.cli import ApiBackend, ApiClientError, CliError  # noqa: E402
from mvm.config import ConfigError, load_config, socket_settings  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- a stub remote provider (only answers its own bearer token) ---------------
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

REMOTE_TOKEN = "remote-provider-token-0123456789"


class Remote(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        ok = self.headers.get("Authorization") == f"Bearer {REMOTE_TOKEN}"
        status, payload = (200, {"instances": [{"name": "far", "vmid": 360}]}) if ok \
            else (401, {"error": "bad token"})
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


remote = ThreadingHTTPServer(("127.0.0.1", 0), Remote)
threading.Thread(target=remote.serve_forever, daemon=True).start()

me = pwd.getpwuid(os.getuid())
tmp = tempfile.mkdtemp(prefix="mvm-sock-")
sock_path = os.path.join(tmp, "run", "mvm.sock")
port = free_port()
cfg_path = os.path.join(tmp, "config.yaml")
with open(cfg_path, "w") as fh:
    fh.write(
        f"db_path: {tmp}/mvm.db\n"
        f"token_file: {tmp}/token\n"
        "api:\n"
        "  host: 127.0.0.1\n"
        f"  port: {port}\n"
        f"  socket: {sock_path}\n"
        f"  socket_operators_file: {tmp}/operators\n"
        "  socket_groups: []\n"
        "  socket_mode: '0666'\n"
        "providers:\n"
        "  - name: far\n"
        f"    url: http://127.0.0.1:{remote.server_address[1]}\n"
        f"    token_file: {tmp}/far.token\n"
    )
with open(os.path.join(tmp, "far.token"), "w") as fh:
    fh.write(REMOTE_TOKEN + "\n")
os.chmod(os.path.join(tmp, "far.token"), 0o600)
os.environ.pop("MVM_SOCKET", None)
cfg = load_config(cfg_path)

# -- config validation -------------------------------------------------------
check(socket_settings(cfg)["mode"] == 0o666, "socket_mode parses as octal")
check(socket_settings(cfg)["groups"] == [], "no group is required by default")
legacy = dict(cfg, api=dict(cfg["api"], socket_group="staff", socket_groups=["a"]))
check(socket_settings(legacy)["groups"] == ["a", "staff"],
      "socket_group (singular) is still accepted")
try:
    socket_settings(dict(cfg, api=dict(cfg["api"], socket_mode="nonsense")))
    check(False, "a non-octal socket_mode is rejected")
except ConfigError:
    check(True, "a non-octal socket_mode is rejected")
with open(os.path.join(tmp, "operators"), "w") as fh:
    fh.write(f"# operators\n{me.pw_name}\n")
os.chmod(os.path.join(tmp, "operators"), 0o644)

# -- start a real API; console runs a harmless command instead of pct ---------
class TestApi(api_mod.Api):
    def console_open(self, peer, body):
        if self.peer_principal(peer) is None:
            raise tokens_mod.TokenError("not an operator", status=403,
                                        code="action_forbidden")
        if body.get("guest") == "tty":
            # Like lxc-attach: talk to the controlling terminal, not stdio.
            script = ("exec </dev/tty >/dev/tty 2>&1; echo IS-TTY; stty size;"
                      " read line; echo got:$line; exit 7")
        else:
            script = "echo console-ok:$TERM; read line; echo got:$line; exit 3"
        return {"guest": body.get("guest"), "kind": "managed", "name": "t",
                "vmid": 1, "node": "test", "term": "xterm",
                "dry_run": bool(body.get("dry_run")),
                "argv": ["sh", "-c", script]}


api_mod.Api = TestApi  # serve() instantiates Api
threading.Thread(target=api_mod.serve, args=(cfg,), daemon=True).start()
for _ in range(100):
    if os.path.exists(sock_path):
        break
    time.sleep(0.05)
check(os.path.exists(sock_path), "API created the unix socket")
info = os.stat(sock_path)
check(stat.S_ISSOCK(info.st_mode), "it is a socket")
check(stat.S_IMODE(info.st_mode) == 0o666, "socket mode is 0666 (authz per request)")

# -- operator over the socket: no token at all -------------------------------
token_path = os.path.join(tmp, "token")
os.chmod(token_path, 0)  # prove the socket path never needs the token
client = ApiBackend(cfg)
who = client.check()
check(client.where() == f"unix:{sock_path}", "CLI picked the unix socket")
check(who.get("via") == "socket" and who.get("uid") == os.getuid(),
      f"whoami = uid {who.get('uid')} via socket")
check(who.get("kind") == "admin", "group member is the operator")
os.chmod(token_path, 0o600)

# -- authorisation is the operators file, re-read per request ----------------
ops = TestApi(cfg)
check(ops.is_operator(os.getuid(), me.pw_name), "a listed user is an operator")
check(ops.is_operator(0, "root"), "root is always an operator")
check(not ops.is_operator(4242, "nobody"), "an unlisted user is not an operator")
with open(os.path.join(tmp, "operators"), "w") as fh:
    fh.write("# nobody\n")
check(not ops.is_operator(os.getuid(), me.pw_name),
      "removing the entry takes effect immediately (no re-login)")
with open(os.path.join(tmp, "operators"), "w") as fh:
    fh.write(f"{me.pw_name}\n")
group_cfg = dict(cfg, api=dict(cfg["api"], socket_groups=[grp.getgrgid(os.getgid()).gr_name]))
check(TestApi(group_cfg).is_operator(os.getuid(), me.pw_name),
      "socket_groups still works for those who prefer groups")
check(not TestApi(group_cfg).is_operator(4242, "nobody"),
      "group membership is resolved from the account database")

# -- operators can be managed over the socket (no sudo, no re-login) ---------
client.operator_remove(me.pw_name)
try:
    client.check()
    check(False, "a removed operator loses access")
except CliError:
    check(True, "a removed operator loses access")
# Undo over TCP with the admin token, which stays valid.
tcp_admin = ApiBackend(dict(cfg, api=dict(cfg["api"], socket="")))
os.environ["MVM_SOCKET"] = ""
tcp_admin.operator_add(me.pw_name)
os.environ.pop("MVM_SOCKET")
check(client.check().get("kind") == "admin", "re-adding restores access at once")
listing = client.operators()
check([row["user"] for row in listing["operators"]] == [me.pw_name],
      "mvm operator ls reflects the file")
rows = client.operator_remove(me.pw_name)["operators"]
check(rows == [], "mvm operator rm empties the list")
# (An operator who removes themselves needs root or the admin token to undo it,
# exactly like deleting your own account elsewhere.)
os.environ["MVM_SOCKET"] = ""
tcp_admin.operator_add(me.pw_name)
os.environ.pop("MVM_SOCKET")

# -- TCP still needs a bearer token -------------------------------------------
import http.client  # noqa: E402

conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
conn.request("GET", "/v1/auth/whoami")
check(conn.getresponse().status == 401, "TCP without a token -> 401")
conn.close()
tcp_cfg = dict(cfg, api=dict(cfg["api"], socket=""))
os.environ["MVM_SOCKET"] = ""
tcp = ApiBackend(tcp_cfg)
check(tcp.check().get("kind") == "admin" and tcp.where().startswith("http://"),
      "TCP with the admin token works")
try:
    tcp.console("x")
    check(False, "console over TCP is refused")
except CliError:
    check(True, "console over TCP is refused")
os.environ.pop("MVM_SOCKET")

# -- unreadable token + missing socket -> precise error, not 'run with sudo' --
nosock = dict(cfg, token_file=os.path.join(tmp, "missing-token"),
              api=dict(cfg["api"], socket=os.path.join(tmp, "nope.sock")))
try:
    ApiBackend(nosock).check()
    check(False, "missing socket and token gives a clear error")
except CliError as exc:
    check("does not exist" in str(exc) and "not readable" in str(exc),
          "missing socket and token gives a clear error")

# -- agent tokens cannot reach operator-only routes ---------------------------
for method, path in (("POST", "/v1/providers/vps1/forward"), ("POST", "/v1/console")):
    try:
        tokens_mod.classify(method, path, {})
        check(False, f"{path} is not available to agent tokens")
    except tokens_mod.TokenError:
        check(True, f"{path} is not available to agent tokens")
check(tokens_mod.classify("POST", "/v1/logs", {}) == ("logs", None),
      "/v1/logs needs the 'logs' action")

# -- remote providers through the daemon (token stays unreadable to us) -------
from mvm.cli import ForwardedRemoteClient  # noqa: E402
from mvm.providers import ProviderRegistry  # noqa: E402

far = ProviderRegistry.from_config(cfg).get("far")
# (In production the token is root-only and the daemon is root; here both run
# as this user, so only the relay path itself is exercised.)
rows = ForwardedRemoteClient(far, ApiBackend(cfg)).list_instances()
check([r.get("name") for r in rows] == ["far"], "remote provider reached via the daemon")

# -- console: terminal fds are handed over, exit code comes back ---------------
child = subprocess.run(
    [sys.executable, "-c",
     "import sys; sys.path.insert(0, %r);"
     "from mvm.cli import ApiBackend; from mvm.config import load_config;"
     "sys.exit(ApiBackend(load_config(%r)).console('t'))" % (REPO, cfg_path)],
    input="hello\n", capture_output=True, text=True, timeout=30,
    env=dict(os.environ, TERM="vt100"),
)
check("console-ok:xterm" in child.stdout, "console ran on the caller's stdout")
check("got:hello" in child.stdout, "console read the caller's stdin")
check(child.returncode == 3, f"console exit code propagated ({child.returncode})")
dry = subprocess.run(
    [sys.executable, "-c",
     "import sys; sys.path.insert(0, %r);"
     "from mvm.cli import ApiBackend; from mvm.config import load_config;"
     "sys.exit(ApiBackend(load_config(%r)).console('t', dry_run=True))" % (REPO, cfg_path)],
    capture_output=True, text=True, timeout=30,
)
check(dry.returncode == 0 and "would run" in dry.stdout, "console --dry-run")

# -- console on a real terminal: pty relay, /dev/tty, window size, raw mode -----
import fcntl  # noqa: E402
import pty  # noqa: E402
import select  # noqa: E402
import struct  # noqa: E402
import termios  # noqa: E402

pid, master = pty.fork()
if pid == 0:
    os.execv(sys.executable, [
        sys.executable, "-c",
        "import sys; sys.path.insert(0, %r);"
        "from mvm.cli import ApiBackend; from mvm.config import load_config;"
        "sys.exit(ApiBackend(load_config(%r)).console('tty'))" % (REPO, cfg_path)])
fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 111, 0, 0))
seen = b""
deadline = time.time() + 20
sent = False
while time.time() < deadline:
    ready, _, _ = select.select([master], [], [], 0.2)
    if ready:
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
    if not sent and b"33 111" in seen:
        os.write(master, b"hi\r")
        sent = True
_, status = os.waitpid(pid, 0)
text = seen.decode("utf-8", "replace")
check("IS-TTY" in text, "console on a terminal gets a controlling tty")
check("33 111" in text, "terminal size is copied to the console")
check("got:hi" in text, "keystrokes reach the console")
check(os.waitstatus_to_exitcode(status) == 7, "tty console exit code propagated")

print(f"\nall {CHECKS} checks passed")
PY

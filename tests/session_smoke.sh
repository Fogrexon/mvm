#!/bin/sh
# Smoke test for persistent sessions: real pty, real unix socket, no Proxmox.
#
#   ./tests/session_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import socket
import struct
import sys
import tempfile
import threading
import time

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import session as S  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


tmp = tempfile.mkdtemp(prefix="mvm-session-")


class Client:
    """Minimal stand-in for the CLI: frames in, frames out."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(path)
        self.reader = S.FrameReader()
        self.output = b""
        self.exit_code = None

    def pump(self, seconds=0.4):
        end = time.time() + seconds
        while time.time() < end:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return
            if not chunk:
                return
            for kind, payload in self.reader.feed(chunk):
                if kind == S.DATA:
                    self.output += payload
                elif kind == S.EXIT and len(payload) >= 4:
                    self.exit_code = struct.unpack(">i", payload)[0]

    def send(self, data):
        self.sock.sendall(S.frame(S.DATA, data))

    def resize(self, rows, cols):
        self.sock.sendall(S.frame(S.RESIZE, struct.pack(">HH", rows, cols)))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def wait_for(path, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(0.05)
    return False


# -- framing -----------------------------------------------------------------
whole = S.frame(S.DATA, b"ab")
check(whole == b"\x00\x00\x00\x00\x02ab", "frame layout")
reader = S.FrameReader()
check(reader.feed(whole[:2]) == [], "a partial header waits")
check(reader.feed(whole[2:]) == [(S.DATA, b"ab")], "a split frame is parsed")
check(reader.pending() == b"", "nothing is left buffered")
check(reader.feed(S.frame(S.RESIZE, struct.pack(">HH", 40, 120)))
      == [(S.RESIZE, struct.pack(">HH", 40, 120))], "resize payloads round-trip")

# -- a session that outlives its client ---------------------------------------
server = S.SessionServer(
    "s1", ["/bin/sh", "-c",
           "echo ready; while read line; do echo got:$line; done"],
    directory=tmp, instance="pod-a")
threading.Thread(target=server.serve, daemon=True).start()
check(wait_for(os.path.join(tmp, "s1.sock")), "the holder binds its socket")
check(os.path.exists(os.path.join(tmp, "s1.json")), "and writes its state file")
check(oct(os.stat(os.path.join(tmp, "s1.sock")).st_mode & 0o777) == "0o600",
      "the socket is root-only")

first = Client(os.path.join(tmp, "s1.sock"))
first.pump()
check(b"ready" in first.output, "the first client sees the terminal output")
first.send(b"one\n")
first.pump()
check(b"got:one" in first.output, "typing reaches the guest")
first.close()          # detach: the shell must keep running
time.sleep(0.3)
check(server.proc.poll() is None, "the session survives the client leaving")

second = Client(os.path.join(tmp, "s1.sock"))
second.pump()
check(b"ready" in second.output and b"got:one" in second.output,
      "a new client gets the scrollback of the detached session")
second.resize(40, 120)
time.sleep(0.2)
check((server.rows, server.cols) == (40, 120), "a resize is applied to the pty")

third = Client(os.path.join(tmp, "s1.sock"))
third.pump(0.3)
second.send(b"two\n")
second.pump(0.5)
third.pump(0.5)
check(b"got:two" in second.output and b"got:two" in third.output,
      "several clients share one session")
third.close()

listed = S.list_sessions(tmp)
check([row["id"] for row in listed] == ["s1"], "the registry lists it")
check(listed[0]["instance"] == "pod-a", "with its instance")

# -- kill --------------------------------------------------------------------
S.kill_session("s1", tmp)
time.sleep(0.3)
check(S.list_sessions(tmp) == [], "killing removes the session from the registry")
check(not os.path.exists(os.path.join(tmp, "s1.sock")), "and its socket")
second.close()

# -- a command session reports its exit code ---------------------------------
server2 = S.SessionServer("s2", ["/bin/sh", "-c", "echo bye; exit 7"],
                          directory=tmp, instance="pod-b", command="echo bye")
threading.Thread(target=server2.serve, daemon=True).start()
check(wait_for(os.path.join(tmp, "s2.sock")), "the second session is up")
client = Client(os.path.join(tmp, "s2.sock"))
deadline = time.time() + 5
while time.time() < deadline and client.exit_code is None:
    client.pump(0.2)
check(client.exit_code == 7, "the exit code is forwarded")
check(b"bye" in client.output, "so is the output")
client.close()
time.sleep(0.3)
check(not os.path.exists(os.path.join(tmp, "s2.json")),
      "a finished session cleans up after itself")

# -- killing every session of an instance ------------------------------------
server3 = S.SessionServer("s3", ["/bin/sh", "-c", "sleep 30"],
                          directory=tmp, instance="pod-c")
threading.Thread(target=server3.serve, daemon=True).start()
check(wait_for(os.path.join(tmp, "s3.sock")), "the third session is up")
check(S.kill_sessions_for_instance("pod-c", tmp) == ["s3"],
      "an instance's sessions are found and killed")

# -- the holder is a separate process ----------------------------------------
argv, package_root = S.holder_argv({"api": {}}, "s4", vmid=360, node="node1",
                                   instance="pod-a", command="", directory=tmp)
check(argv[:3] == [sys.executable, "-m", "mvm.session"], "the holder entry point")
check("serve" in argv and "--vmid" in argv, "with the guest to attach to")
check(os.path.isfile(os.path.join(package_root, "mvm", "session.py")),
      "and a PYTHONPATH that finds the package")

print(f"\nall {CHECKS} checks passed")
PY

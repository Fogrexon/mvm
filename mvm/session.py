"""Persistent pod sessions: a pty that outlives the client.

`mvm enter` used to hand the caller's terminal straight to ``pct enter`` inside
``mvm-api``.  That works, but the session dies with the client, with the network
or with an API restart - and there is no way back into a shell you detached
from.  Container runtimes solve this by separating the process from the client:

* ``docker exec -it`` upgrades the HTTP connection to a raw stream, then the CLI
  copies bytes both ways and sends window changes out of band; the ``exec``
  instance keeps running on the daemon side, and ``docker attach`` can rejoin
  it later (``Ctrl-P Ctrl-Q`` detaches without killing the shell).
* ``kubectl exec`` does the same over SPDY/WebSocket with separate
  stdin/stdout/stderr/resize channels.

mvm does the same thing with one extra process per session:

    client ──(framed stream over the operator socket)──► mvm-api
                                                          │ relays
                                                          ▼
                                            session holder (own systemd unit)
                                                          │ pty
                                                          ▼
                                              pct exec/enter in the guest

The holder owns the pty, keeps a scrollback buffer and accepts several clients.
Detaching, closing the terminal or restarting ``mvm-api`` leaves the shell
running; ``mvm session attach`` writes you back into it.

Wire format (both directions), ``kind`` is one byte, ``len`` is big endian::

    DATA   (0)  len payload           raw terminal bytes
    RESIZE (1)  len 4: rows, cols     uint16 each
    DETACH (2)  len 0                 client leaves, session keeps running
    EXIT   (3)  len 4: exit code      the command ended; client should exit
    PING   (4)  len 0                 keepalive, ignored
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
import uuid
from typing import Any

DATA = 0
RESIZE = 1
DETACH = 2
EXIT = 3
PING = 4

HEADER = struct.Struct(">BI")
DEFAULT_DIR = "/run/mvm/sessions"
#: 256 KiB of scrollback, replayed to a client that attaches.
SCROLLBACK = 256 * 1024

#: docker's detach sequence, so muscle memory carries over.
DETACH_KEYS = (b"\x10\x11",)      # Ctrl-P, Ctrl-Q
DETACH_CHARS = b"\x10\x11"


class SessionError(RuntimeError):
    """A session could not be created, attached to or killed."""


# ---------------------------------------------------------------------------
# framing
# ---------------------------------------------------------------------------

def frame(kind: int, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(payload)) + payload


class FrameReader:
    """Incremental parser: feed bytes, get ``(kind, payload)`` pairs."""

    def __init__(self) -> None:
        self._buffer = b""

    def feed(self, chunk: bytes) -> list[tuple[int, bytes]]:
        self._buffer += chunk
        frames = []
        while len(self._buffer) >= HEADER.size:
            kind, length = HEADER.unpack_from(self._buffer)
            end = HEADER.size + length
            if len(self._buffer) < end:
                break
            payload = self._buffer[HEADER.size:end]
            self._buffer = self._buffer[end:]
            frames.append((kind, payload))
        return frames

    def pending(self) -> bytes:
        return self._buffer


# ---------------------------------------------------------------------------
# the holder process
# ---------------------------------------------------------------------------

class SessionServer:
    """One pty running a guest shell, listening for clients on a unix socket."""

    def __init__(self, session_id: str, argv: list[str], *,
                 directory: str = DEFAULT_DIR, instance: str = "",
                 command: str = "", env: dict[str, str] | None = None,
                 rows: int = 24, cols: int = 80):
        self.id = session_id
        self.argv = list(argv)
        self.directory = directory
        self.instance = instance
        self.command = command
        self.env = env or {}
        self.rows = max(int(rows), 1)
        self.cols = max(int(cols), 1)
        self.socket_path = os.path.join(directory, f"{session_id}.sock")
        self.state_path = os.path.join(directory, f"{session_id}.json")
        self.proc: subprocess.Popen | None = None
        self.master: int | None = None
        self.server: socket.socket | None = None
        self.clients: dict[socket.socket, FrameReader] = {}
        self.scrollback = bytearray()
        self.started_at = time.time()
        self.exit_code: int | None = None

    # -- setup ---------------------------------------------------------
    def _open_pty(self) -> None:
        master, slave = os.openpty()
        self._set_winsize(slave, self.rows, self.cols)
        env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
               "TERM": self.env.get("TERM", "xterm-256color"),
               "LANG": self.env.get("LANG", "C.UTF-8"), **self.env}
        setsid = shutil.which("setsid") or "/usr/bin/setsid"
        try:
            # setsid --ctty: the pty becomes the child's controlling terminal,
            # which is what lxc-attach relays to.
            self.proc = subprocess.Popen(
                [setsid, "--ctty", *self.argv],
                stdin=slave, stdout=slave, stderr=slave, env=env,
                close_fds=True,
            )
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.master = master
        os.set_blocking(master, False)

    def _bind(self) -> None:
        os.makedirs(self.directory, mode=0o755, exist_ok=True)
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        sock.listen(8)
        sock.setblocking(False)
        self.server = sock
        self._write_state()

    def _write_state(self) -> None:
        state = {
            "id": self.id,
            "instance": self.instance,
            "command": self.command,
            "pid": self.proc.pid if self.proc else 0,
            "started_at": self.started_at,
            "rows": self.rows,
            "cols": self.cols,
        }
        tmp = f"{self.state_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, self.state_path)
        try:
            os.chmod(self.state_path, 0o644)
        except OSError:
            pass

    @staticmethod
    def _set_winsize(fd: int, rows: int, cols: int) -> None:
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", int(rows), int(cols), 0, 0))
        except OSError:
            pass

    # -- relay ---------------------------------------------------------
    def _broadcast(self, kind: int, payload: bytes = b"") -> None:
        data = frame(kind, payload)
        for client in list(self.clients):
            try:
                client.sendall(data)
            except OSError:
                self._drop(client)

    def _drop(self, client: socket.socket) -> None:
        self.clients.pop(client, None)
        try:
            client.close()
        except OSError:
            pass

    def _accept(self) -> None:
        assert self.server is not None
        while True:
            try:
                client, _ = self.server.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            client.setblocking(False)
            self.clients[client] = FrameReader()
            # Replay what the terminal already printed, then keep going.
            if self.scrollback:
                try:
                    client.sendall(frame(DATA, bytes(self.scrollback)))
                except OSError:
                    self._drop(client)
                    continue

    def _from_client(self, client: socket.socket, chunk: bytes) -> None:
        reader = self.clients.get(client)
        if reader is None:
            return
        for kind, payload in reader.feed(chunk):
            if kind == DATA and self.master is not None:
                try:
                    os.write(self.master, payload)
                except OSError:
                    pass
            elif kind == RESIZE and len(payload) >= 4:
                rows, cols = struct.unpack(">HH", payload[:4])
                self.rows, self.cols = max(rows, 1), max(cols, 1)
                if self.master is not None:
                    self._set_winsize(self.master, self.rows, self.cols)
                self._write_state()
            elif kind == DETACH:
                self._drop(client)
            # PING and unknown frames are ignored

    def _read_pty(self) -> bool:
        """Copy the pty to every client; False once the pty is gone."""
        if self.master is None:
            return False
        try:
            chunk = os.read(self.master, 65536)
        except (BlockingIOError, InterruptedError):
            return True
        except OSError as exc:
            if exc.errno in (errno.EIO, errno.EBADF):
                return False
            return True
        if not chunk:
            return False
        self.scrollback.extend(chunk)
        if len(self.scrollback) > SCROLLBACK:
            del self.scrollback[:len(self.scrollback) - SCROLLBACK]
        self._broadcast(DATA, chunk)
        return True

    def serve(self) -> int:
        self._open_pty()
        self._bind()
        try:
            while True:
                socks = [self.server] + list(self.clients)
                try:
                    ready, _, _ = select.select(socks, [], [], 0.2)
                except InterruptedError:
                    continue
                for item in ready:
                    if item is self.server:
                        self._accept()
                        continue
                    try:
                        chunk = item.recv(65536)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        self._drop(item)
                        continue
                    self._from_client(item, chunk)
                if not self._read_pty():
                    break
                code = self.proc.poll() if self.proc else None
                if code is not None:
                    # Drain whatever the terminal still had buffered.
                    for _ in range(16):
                        if not self._read_pty():
                            break
                    self.exit_code = 128 - code if code < 0 else code
                    break
            if self.exit_code is None:
                self.exit_code = self._wait_exit()
        finally:
            self._cleanup()
        return int(self.exit_code or 0)

    def _wait_exit(self) -> int:
        proc = self.proc
        if proc is None:
            return 0
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            code = proc.wait()
        return 128 - code if code < 0 else code

    def _cleanup(self) -> None:
        if self.exit_code is not None:
            self._broadcast(EXIT, struct.pack(">i", int(self.exit_code)))
        for client in list(self.clients):
            self._drop(client)
        if self.server is not None:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        for path in (self.socket_path, self.state_path):
            try:
                os.unlink(path)
            except OSError:
                pass
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None


# ---------------------------------------------------------------------------
# client side
# ---------------------------------------------------------------------------

def _send_resize(sock: socket.socket, rows: int, cols: int) -> None:
    try:
        sock.sendall(frame(RESIZE, struct.pack(">HH", max(rows, 1), max(cols, 1))))
    except OSError:
        pass


def attach(sock: socket.socket, *, detach_keys: bool = True,
           initial: bytes = b"") -> int:
    """Raw-mode relay; returns the exit code, or 0 when detached."""
    import tty

    saved = None
    if os.isatty(0):
        saved = termios.tcgetattr(0)
        tty.setraw(0, termios.TCSANOW)

    reader = FrameReader()
    queue: list[tuple[int, bytes]] = reader.feed(initial) if initial else []
    pending = b""

    def on_winch(_signum: int, _frame: Any) -> None:
        try:
            size = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8) if os.isatty(0) else None
        except OSError:
            size = None
        if size:
            rows, cols = struct.unpack("HHHH", size)[:2]
            _send_resize(sock, rows, cols)

    previous = signal.signal(signal.SIGWINCH, on_winch)
    try:
        if os.isatty(0):
            on_winch(0, None)
        while True:
            watch = [sock]
            if os.isatty(0):
                watch.append(0)
            ready, _, _ = select.select(watch, [], [], 1.0)
            if sock in ready or queue:
                if queue:
                    frames = queue
                    queue = []
                else:
                    try:
                        chunk = sock.recv(65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        return 1
                    frames = reader.feed(chunk)
                for kind, payload in frames:
                    if kind == DATA:
                        _write_stdout(payload)
                    elif kind == EXIT and len(payload) >= 4:
                        return struct.unpack(">i", payload[:4])[0]
            if 0 in ready:
                try:
                    typed = os.read(0, 65536)
                except OSError:
                    typed = b""
                if not typed:      # stdin closed: leave, keep the session alive
                    return 0
                if detach_keys:
                    combined = pending + typed
                    index = combined.find(DETACH_CHARS)
                    if index >= 0:
                        if index:
                            _send_data(sock, combined[:index])
                        try:
                            sock.sendall(frame(DETACH))
                        except OSError:
                            pass
                        return 0
                    pending = combined[-1:]
                _send_data(sock, typed)
    finally:
        signal.signal(signal.SIGWINCH, previous)
        if saved is not None:
            try:
                termios.tcsetattr(0, termios.TCSADRAIN, saved)
            except OSError:
                pass


def _send_data(sock: socket.socket, data: bytes) -> None:
    try:
        sock.sendall(frame(DATA, data))
    except OSError:
        pass


def _write_stdout(data: bytes) -> None:
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except (AttributeError, OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# registry helpers (state files under /run/mvm/sessions)
# ---------------------------------------------------------------------------

def state_paths(directory: str = DEFAULT_DIR) -> list[str]:
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [os.path.join(directory, name) for name in names if name.endswith(".json")]


def read_state(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _alive(state: dict[str, Any], directory: str) -> bool:
    sock_path = os.path.join(directory, f"{state.get('id')}.sock")
    if not os.path.exists(sock_path):
        return False
    pid = int(state.get("pid") or 0)
    if pid:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    return True


def list_sessions(directory: str = DEFAULT_DIR) -> list[dict[str, Any]]:
    """Every session with a state file, newest first; dead ones are pruned."""
    sessions = []
    for path in state_paths(directory):
        state = read_state(path)
        if state is None:
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        state["alive"] = _alive(state, directory)
        if not state["alive"]:
            for suffix in (".json", ".sock"):
                try:
                    os.unlink(os.path.join(directory, f"{state.get('id')}{suffix}"))
                except OSError:
                    pass
            continue
        sessions.append(state)
    sessions.sort(key=lambda item: float(item.get("started_at") or 0), reverse=True)
    return sessions


def find_session(name: str, directory: str = DEFAULT_DIR) -> dict[str, Any]:
    """Look a session up by id or by instance name (newest wins)."""
    sessions = list_sessions(directory)
    for state in sessions:
        if str(state.get("id")) == name:
            return state
    matches = [state for state in sessions if str(state.get("instance")) == name]
    if matches:
        return matches[0]
    raise SessionError(f"no live session {name!r} (see `mvm session ls`)")


def kill_session(name: str, directory: str = DEFAULT_DIR) -> dict[str, Any]:
    state = find_session(name, directory)
    pid = int(state.get("pid") or 0)
    for sig, grace in ((signal.SIGHUP, 2.0), (signal.SIGKILL, 3.0)):
        if pid:
            try:
                os.killpg(pid, sig)
            except OSError:
                try:
                    os.kill(pid, sig)
                except OSError:
                    break
        deadline = time.time() + grace
        while time.time() < deadline:
            if not _alive(state, directory):
                break
            time.sleep(0.05)
        if not _alive(state, directory):
            break
    for suffix in (".json", ".sock"):
        try:
            os.unlink(os.path.join(directory, f"{state.get('id')}{suffix}"))
        except OSError:
            pass
    return state


def kill_sessions_for_instance(instance: str, directory: str = DEFAULT_DIR) -> list[str]:
    killed = []
    for state in list_sessions(directory):
        if str(state.get("instance")) == instance:
            try:
                kill_session(str(state.get("id")), directory)
                killed.append(str(state.get("id")))
            except SessionError:
                continue
    return killed


# ---------------------------------------------------------------------------
# spawning (runs on the host as root, from mvm-api)
# ---------------------------------------------------------------------------

def new_id() -> str:
    return uuid.uuid4().hex[:12]


def holder_argv(cfg: dict[str, Any], session_id: str, *, vmid: int, node: str,
                instance: str, command: str, directory: str,
                rows: int = 24, cols: int = 80) -> list[str]:
    """The command line of the holder process (absolute python + package path)."""
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [
        sys.executable, "-m", "mvm.session", "serve",
        "--id", session_id,
        "--directory", directory,
        "--vmid", str(vmid),
        "--node", node,
        "--instance", instance,
        "--command", command,
        "--rows", str(rows),
        "--cols", str(cols),
    ], package_root


def spawn(cfg: dict[str, Any], *, session_id: str, vmid: int, node: str,
          instance: str, command: str, directory: str = DEFAULT_DIR,
          rows: int = 24, cols: int = 80, timeout: float = 10.0) -> dict[str, Any]:
    """Start a holder in its own unit so it outlives mvm-api.

    ``systemd-run`` gives the session its own cgroup: restarting or upgrading
    mvm-api does not touch it.  Without systemd the holder is a plain detached
    child, which still survives the client (but not an API restart).
    """
    argv, package_root = holder_argv(
        cfg, session_id, vmid=vmid, node=node, instance=instance,
        command=command, directory=directory, rows=rows, cols=cols,
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = package_root + (":" + env["PYTHONPATH"]
                                        if env.get("PYTHONPATH") else "")
    unit = f"mvm-session-{session_id}"
    systemd_run = shutil.which("systemd-run")
    started = False
    if systemd_run and os.geteuid() == 0:
        proc = subprocess.run(
            [systemd_run, "--quiet", "--collect", f"--unit={unit}",
             "--property=KillMode=process",
             "--setenv", f"PYTHONPATH={env['PYTHONPATH']}",
             *argv],
            capture_output=True, text=True, timeout=timeout,
        )
        started = proc.returncode == 0
        if not started:
            detail = (proc.stderr or proc.stdout or "").strip()[:200]
    if not started:
        subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        detail = ""
    socket_path = os.path.join(directory, f"{session_id}.sock")
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = read_state(os.path.join(directory, f"{session_id}.json"))
        if state and os.path.exists(socket_path):
            state["alive"] = True
            state["unit"] = unit if started else ""
            return state
        time.sleep(0.05)
    raise SessionError(
        f"the session did not come up in {timeout:.0f}s"
        + (f": {detail}" if detail else "")
    )


# ---------------------------------------------------------------------------
# holder entry point: python3 -m mvm.session serve ...
# ---------------------------------------------------------------------------

def _serve_main(argv: list[str]) -> int:
    import argparse
    from .pve import PCT

    parser = argparse.ArgumentParser(prog="mvm-session")
    parser.add_argument("--id", required=True)
    parser.add_argument("--directory", default=DEFAULT_DIR)
    parser.add_argument("--vmid", type=int, required=True)
    parser.add_argument("--node", default="")
    parser.add_argument("--instance", default="")
    parser.add_argument("--command", default="")
    parser.add_argument("--rows", type=int, default=24)
    parser.add_argument("--cols", type=int, default=80)
    args = parser.parse_args(argv)

    if args.command:
        target = [PCT, "exec", str(args.vmid), "--", "sh", "-lc", args.command]
    else:
        target = [PCT, "enter", str(args.vmid)]
    server = SessionServer(
        args.id, target, directory=args.directory, instance=args.instance,
        command=args.command or "shell", rows=args.rows, cols=args.cols,
    )
    try:
        return server.serve()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        sys.exit(_serve_main(sys.argv[2:]))
    print("usage: python3 -m mvm.session serve --id ID --vmid N [--command CMD]",
          file=sys.stderr)
    sys.exit(2)

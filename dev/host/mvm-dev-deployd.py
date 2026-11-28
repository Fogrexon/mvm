#!/usr/bin/env python3
"""Root-side deploy agent for the mvm development container.

The development container edits the checkout in its own volume and must be
able to install that checkout on the Proxmox node (``deploy.sh``).  It is an
unprivileged container, so it cannot write ``/opt/mvm`` and cannot talk to the
host's systemd.  This daemon is the narrow bridge between the two.

Host layout (the container sees the same directory as ``/workspace``)::

    /mnt/volumes/mvm-dev/src/      checkout that is deployed
    /mnt/volumes/mvm-dev/deploy/   this socket, guest helpers, logs

Protocol: one JSON object per line in, JSON events out.

    -> {"action": "deploy", "restart": true, "dry_run": false}
    <- {"t": "o", "d": "..."}          stdout chunk
    <- {"t": "e", "d": "..."}          stderr chunk
    <- {"t": "end", "code": 0, ...}    always the last line

Only the peer uid is trusted; nothing from the request becomes part of argv.
The only command this daemon can start is ``<root>/src/deploy.sh`` with at
most ``--restart`` and ``--dry-run``.  Whoever can write that checkout can
already run code as root on this node once it is deployed (mvm-api runs as
root), so the daemon adds no authority the container would not have anyway -
it just keeps the container itself unprivileged.
"""
from __future__ import annotations

import json
import os
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any

ROOT = os.path.realpath(os.environ.get("MVM_DEV_ROOT", "/mnt/volumes/mvm-dev"))
SRC = os.path.join(ROOT, "src")
RUN = os.path.join(ROOT, "deploy")
SOCKET_PATH = os.path.join(RUN, "deploy.sock")

UID = int(os.environ.get("MVM_DEV_UID", "100000"))
GID = int(os.environ.get("MVM_DEV_GID", "100000"))
ALLOWED_UIDS = {0, UID}
DEPLOY_TIMEOUT = int(os.environ.get("MVM_DEV_TIMEOUT", "1800"))

DEPLOY_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "TERM": "dumb",
    "MVM_CONFIG": "/etc/mvm/config.yaml",
}

DEPLOY_LOCK = threading.Lock()
LAST_DEPLOY: dict[str, Any] | None = None


def log(message: str) -> None:
    print(f"mvm-dev-deployd: {message}", file=sys.stderr, flush=True)


def send(conn: socket.socket, payload: dict[str, Any]) -> bool:
    """Send one JSON line; False when the client is gone (the deploy goes on)."""
    try:
        conn.sendall(json.dumps(payload, ensure_ascii=True).encode("utf-8") + b"\n")
        return True
    except OSError:
        return False


def package_version(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return None


def git_rev() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-c", f"safe.directory={SRC}", "--no-optional-locks",
             "-C", SRC, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10, env=DEPLOY_ENV,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def status() -> dict[str, Any]:
    return {
        "source": {
            "dir": SRC,
            "version": package_version(os.path.join(SRC, "mvm", "__init__.py")),
            "commit": git_rev(),
            "deploy_script": os.path.isfile(os.path.join(SRC, "deploy.sh")),
        },
        "installed": {
            "dir": "/opt/mvm/mvm",
            "version": package_version("/opt/mvm/mvm/__init__.py"),
        },
        "socket": SOCKET_PATH,
        "last_deploy": LAST_DEPLOY,
    }


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def deploy(conn: socket.socket, *, restart: bool, dry_run: bool) -> int:
    """Run deploy.sh from the container's checkout; stream its output."""
    global LAST_DEPLOY

    script = os.path.join(SRC, "deploy.sh")
    if not os.path.isfile(script):
        send(conn, {"t": "end", "code": 2, "error": f"no deploy.sh in {SRC}"})
        return 2
    if not DEPLOY_LOCK.acquire(blocking=False):
        send(conn, {"t": "end", "code": 409,
                    "error": "another deploy is already running"})
        return 409

    argv = ["bash", script]
    if restart:
        argv.append("--restart")
    if dry_run:
        argv.append("--dry-run")
    started = time.monotonic()
    log(f"deploy start: {' '.join(argv[1:])} (pid follows)")
    send(conn, {"t": "start", "argv": argv, "cwd": SRC, "user": "root"})

    try:
        proc = subprocess.Popen(
            argv, cwd=SRC, env=DEPLOY_ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        DEPLOY_LOCK.release()
        send(conn, {"t": "end", "code": 127, "error": f"cannot start deploy.sh: {exc}"})
        return 127
    log(f"deploy pid {proc.pid}")

    alive = True
    selector = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    selector.register(proc.stdout, selectors.EVENT_READ, "o")
    selector.register(proc.stderr, selectors.EVENT_READ, "e")
    deadline = started + DEPLOY_TIMEOUT
    timed_out = False

    while selector.get_map():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            _kill(proc)
            break
        for key, _event in selector.select(timeout=min(remaining, 1.0)):
            chunk = os.read(key.fileobj.fileno(), 65536)
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            if alive:
                alive = send(conn, {"t": key.data,
                                    "d": chunk.decode("utf-8", "replace")})

    code = proc.wait()
    seconds = round(time.monotonic() - started, 1)
    if timed_out:
        code = 124
    LAST_DEPLOY = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "argv": argv, "code": code, "seconds": seconds, "timed_out": timed_out,
    }
    log(f"deploy end: code={code} in {seconds}s")
    send(conn, {"t": "end", "code": code, "seconds": seconds,
                "timed_out": timed_out, "argv": argv})
    DEPLOY_LOCK.release()
    return code


def handle(conn: socket.socket) -> None:
    with conn:
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                  struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
        except OSError:
            return
        if uid not in ALLOWED_UIDS:
            log(f"refused connection from uid {uid}")
            send(conn, {"t": "end", "code": 403,
                        "error": f"uid {uid} may not deploy"})
            return

        line = b""
        try:
            conn.settimeout(30)
            while len(line) < 65536:
                chunk = conn.recv(4096)
                if not chunk or b"\n" in chunk:
                    line += chunk.split(b"\n", 1)[0]
                    break
                line += chunk
        except OSError:
            return
        finally:
            conn.settimeout(None)

        try:
            request = json.loads(line.decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            send(conn, {"t": "end", "code": 400, "error": f"bad request: {exc}"})
            return

        action = str(request.get("action") or "").strip()
        if action == "status":
            send(conn, {"t": "end", "code": 0, **status()})
        elif action == "deploy":
            deploy(
                conn,
                restart=bool(request.get("restart", True)),
                dry_run=bool(request.get("dry_run", False)),
            )
        else:
            send(conn, {"t": "end", "code": 400,
                        "error": f"unknown action {action!r} (status, deploy)"})


def main() -> int:
    if os.geteuid() != 0:
        log("must run as root")
        return 1
    if not os.path.isdir(SRC):
        log(f"source directory missing: {SRC}")
        return 1

    os.makedirs(RUN, mode=0o775, exist_ok=True)
    os.chmod(RUN, 0o775)
    try:
        os.chown(RUN, UID, GID)
    except OSError as exc:
        log(f"cannot chown {RUN}: {exc}")

    try:
        os.unlink(SOCKET_PATH)
    except FileNotFoundError:
        pass

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCKET_PATH)
    os.chmod(SOCKET_PATH, 0o660)
    try:
        os.chown(SOCKET_PATH, 0, GID)
    except OSError:
        pass
    server.listen(8)
    log(f"listening on {SOCKET_PATH} (uids {sorted(ALLOWED_UIDS)}, source {SRC})")

    try:
        while True:
            conn, _addr = server.accept()
            threading.Thread(target=handle, args=(conn,), daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

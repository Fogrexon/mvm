#!/usr/bin/env python3
"""Tiny authenticated control API for the desktop-light LXC template.

Standard library only.  Every X action is serialized with a lock so that two
HTTP clients cannot fight over the display.  Command arguments are argv lists:
no shell is involved anywhere.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TOKEN_PATH = "/etc/mvm-desktop/token"
DISPLAY = ":1"
SIZE = (1280, 800)
LOCK = threading.Lock()


def token() -> str:
    with open(TOKEN_PATH, "r", encoding="ascii") as handle:
        return handle.read().strip()


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["DISPLAY"] = DISPLAY
    result["LC_ALL"] = "C"
    return result


def run(argv: list[str], timeout: float = 15) -> subprocess.CompletedProcess[bytes]:
    """Run one X command under the shared lock; never through a shell."""
    with LOCK:
        return subprocess.run(argv, capture_output=True, timeout=timeout,
                              env=env(), check=False)


def text(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", errors="replace")


def screenshot() -> bytes:
    with LOCK:
        xwd = subprocess.run(
            ["xwd", "-root", "-display", DISPLAY, "-silent"],
            capture_output=True, timeout=15, env=env(), check=False)
        if xwd.returncode != 0:
            raise RuntimeError(f"xwd failed: {text(xwd.stderr).strip()}")
        png = subprocess.run(
            ["convert", "xwd:-", "png:-"], input=xwd.stdout,
            capture_output=True, timeout=30, env=env(), check=False)
    if png.returncode != 0:
        raise RuntimeError(f"convert failed: {text(png.stderr).strip()}")
    return png.stdout


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        prefix = "Bearer "
        return (header.startswith(prefix)
                and hmac.compare_digest(header[len(prefix):].strip(), token()))

    def _guard(self) -> bool:
        if self._authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1024 * 1024:
            raise ValueError("request body too large")
        payload = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?", 1)[0]
        try:
            if path == "/health":
                self._json(200, {"ok": True, "display": DISPLAY,
                                 "size": list(SIZE), "vnc": 6080})
            elif path == "/screenshot.png":
                data = screenshot()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/windows":
                proc = run(["xdotool", "search", "--name", ".",
                            "getwindowname", "%@"], timeout=15)
                self._json(200, {"windows": text(proc.stdout).splitlines()})
            else:
                self._json(404, {"error": "no such endpoint"})
        except Exception as exc:  # noqa: BLE001 - the API must stay up
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?", 1)[0]
        try:
            body = self._body()
            if path == "/pointer":
                x, y = int(body["x"]), int(body["y"])
                if not (0 <= x < SIZE[0] and 0 <= y < SIZE[1]):
                    raise ValueError("pointer outside the display")
                action = str(body.get("action") or "click")
                button = str(body.get("button", 1))
                if action == "move":
                    argv = ["xdotool", "mousemove", str(x), str(y)]
                elif action == "click":
                    argv = ["xdotool", "mousemove", str(x), str(y),
                            "click", button]
                elif action == "double":
                    argv = ["xdotool", "mousemove", str(x), str(y),
                            "click", "--repeat", "2", "--delay", "80", button]
                elif action == "down":
                    argv = ["xdotool", "mousemove", str(x), str(y),
                            "mousedown", button]
                elif action == "up":
                    argv = ["xdotool", "mousemove", str(x), str(y),
                            "mouseup", button]
                else:
                    raise ValueError(f"unknown pointer action: {action!r}")
                proc = run(argv)
                self._json(200, {"ok": proc.returncode == 0,
                                 "returncode": proc.returncode,
                                 "stderr": text(proc.stderr)})
            elif path == "/type":
                value = str(body.get("text") or "")
                proc = run(["xdotool", "type", "--delay", "12",
                            "--clearmodifiers", value], timeout=60)
                self._json(200, {"ok": proc.returncode == 0,
                                 "returncode": proc.returncode})
            elif path == "/key":
                key = str(body.get("key") or "")
                if not key:
                    raise ValueError("key is required")
                proc = run(["xdotool", "key", "--clearmodifiers", key])
                self._json(200, {"ok": proc.returncode == 0,
                                 "returncode": proc.returncode})
            elif path == "/exec":
                command = body.get("command")
                if not isinstance(command, list) or not command:
                    raise ValueError("command must be a non-empty argv list")
                argv = [str(part) for part in command]
                timeout = max(1, min(300, int(body.get("timeout", 30))))
                with LOCK:
                    proc = subprocess.run(
                        argv, capture_output=True, timeout=timeout,
                        env=env(), check=False)
                self._json(200, {
                    "returncode": proc.returncode,
                    "stdout": text(proc.stdout),
                    "stderr": text(proc.stderr),
                    "stdout_b64": base64.b64encode(proc.stdout).decode("ascii"),
                    "stderr_b64": base64.b64encode(proc.stderr).decode("ascii"),
                })
            else:
                self._json(404, {"error": "no such endpoint"})
        except (KeyError, ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except subprocess.TimeoutExpired:
            self._json(504, {"error": "command timed out"})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": str(exc)})


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", 6081), Handler).serve_forever()


if __name__ == "__main__":
    main()

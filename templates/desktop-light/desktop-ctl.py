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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

TOKEN_PATH = "/etc/mvm-desktop/token"
LAUNCH_LOG_DIR = "/tmp/mvm-desktop"
DISPLAY = ":1"
SIZE = (1280, 800)
LOCK = threading.Lock()

# What this controller can do, so a client can tell an older baked template
# from a newer one before relying on an endpoint or action.
FEATURES = [
    "screenshot", "screenshot.region", "screenshot.scale", "screenshot.jpeg",
    "pointer.click", "pointer.double", "pointer.triple", "pointer.move",
    "pointer.down", "pointer.up", "pointer.drag", "pointer.scroll",
    "pointer.modifiers", "cursor", "type", "key", "key.repeat", "key.hold",
    "clipboard", "windows", "windows.items", "window", "launch", "exec",
]
MODIFIERS = {"ctrl", "shift", "alt", "super"}
SCROLL_BUTTONS = {"up": "4", "down": "5", "left": "6", "right": "7"}
BUTTON_NAMES = {"1": "1", "2": "2", "3": "3", "left": "1", "middle": "2",
                "right": "3"}


def token() -> str:
    with open(TOKEN_PATH, "r", encoding="ascii") as handle:
        return handle.read().strip()


def env() -> dict[str, str]:
    result = dict(os.environ)
    result["DISPLAY"] = DISPLAY
    result["LC_ALL"] = "C.UTF-8"
    return result


def run(argv: list[str], timeout: float = 15,
        stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run one X command under the shared lock; never through a shell."""
    with LOCK:
        return subprocess.run(argv, input=stdin, capture_output=True,
                              timeout=timeout, env=env(), check=False)


def xdo(argv: list[str], timeout: float = 15) -> str:
    """Run an xdotool query whose output the caller needs; fail loudly."""
    proc = run(argv, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{argv[0]} {argv[1]} failed: "
                           f"{text(proc.stderr).strip()}")
    return text(proc.stdout)


def text(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", errors="replace")


def result(proc: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    return {"ok": proc.returncode == 0, "returncode": proc.returncode,
            "stderr": text(proc.stderr)}


def bounded_int(value: Any, name: str, low: int, high: int) -> int:
    number = int(value)
    if not low <= number <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return number


def point(body: dict[str, Any], xkey: str, ykey: str) -> tuple[int, int]:
    x = bounded_int(body[xkey], xkey, 0, SIZE[0] - 1)
    y = bounded_int(body[ykey], ykey, 0, SIZE[1] - 1)
    return x, y


def modifiers(body: dict[str, Any]) -> list[str]:
    raw = body.get("modifiers") or []
    if isinstance(raw, str):
        raw = [part for part in raw.split("+") if part]
    if not isinstance(raw, list):
        raise ValueError("modifiers must be a list such as [\"ctrl\"]")
    names = [str(part).lower() for part in raw]
    unknown = [name for name in names if name not in MODIFIERS]
    if unknown:
        raise ValueError(f"unknown modifier(s): {unknown}; use {sorted(MODIFIERS)}")
    return names


def with_modifiers(mods: list[str], actions: list[str]) -> list[str]:
    """Wrap an xdotool command chain in keydown/keyup of the modifiers."""
    if not mods:
        return ["xdotool", *actions]
    return ["xdotool", "keydown", *mods, *actions, "keyup", *reversed(mods)]


def screenshot(query: dict[str, list[str]]) -> tuple[bytes, str]:
    """Grab the root window; optionally crop a region, scale and re-encode."""
    def arg(name: str) -> str | None:
        values = query.get(name)
        return values[-1] if values else None

    fmt = (arg("format") or "png").lower()
    if fmt not in ("png", "jpeg", "jpg"):
        raise ValueError("format must be png or jpeg")
    ops: list[str] = []
    region = [arg(name) for name in ("x", "y", "w", "h")]
    if any(value is not None for value in region):
        if any(value is None for value in region):
            raise ValueError("a region needs all of x, y, w and h")
        x = bounded_int(region[0], "x", 0, SIZE[0] - 1)
        y = bounded_int(region[1], "y", 0, SIZE[1] - 1)
        w = bounded_int(region[2], "w", 1, SIZE[0] - x)
        h = bounded_int(region[3], "h", 1, SIZE[1] - y)
        ops += ["-crop", f"{w}x{h}+{x}+{y}", "+repage"]
    scale = arg("scale")
    if scale is not None:
        factor = float(scale)
        if not 0.1 <= factor <= 4.0:
            raise ValueError("scale must be between 0.1 and 4.0")
        ops += ["-filter", "Lanczos", "-resize", f"{factor * 100:.4f}%"]
    if fmt == "png":
        out, mime = "png:-", "image/png"
    else:
        quality = bounded_int(arg("quality") or 80, "quality", 1, 100)
        ops += ["-quality", str(quality)]
        out, mime = "jpeg:-", "image/jpeg"
    with LOCK:
        xwd = subprocess.run(
            ["xwd", "-root", "-display", DISPLAY, "-silent"],
            capture_output=True, timeout=15, env=env(), check=False)
    if xwd.returncode != 0:
        raise RuntimeError(f"xwd failed: {text(xwd.stderr).strip()}")
    image = subprocess.run(
        ["convert", "xwd:-", *ops, out], input=xwd.stdout,
        capture_output=True, timeout=30, env=env(), check=False)
    if image.returncode != 0:
        raise RuntimeError(f"convert failed: {text(image.stderr).strip()}")
    return image.stdout, mime


def cursor() -> dict[str, int]:
    values: dict[str, int] = {}
    for line in xdo(["xdotool", "getmouselocation", "--shell"]).splitlines():
        key, _, value = line.partition("=")
        if key in ("X", "Y", "SCREEN", "WINDOW"):
            values[key.lower()] = int(value)
    return values


def windows() -> dict[str, Any]:
    """Visible top-level windows with their geometry and the active one."""
    search = run(["xdotool", "search", "--onlyvisible", "--name", "."])
    # xdotool search exits 1 when nothing matches: an empty desktop.
    if search.returncode not in (0, 1):
        raise RuntimeError(f"xdotool search failed: {text(search.stderr).strip()}")
    active_proc = run(["xdotool", "getactivewindow"])
    # No active window is an expected state on an empty desktop.
    active = (int(text(active_proc.stdout).strip())
              if active_proc.returncode == 0 else None)
    items = []
    for raw in text(search.stdout).split():
        wid = int(raw)
        name = run(["xdotool", "getwindowname", str(wid)])
        geom = run(["xdotool", "getwindowgeometry", "--shell", str(wid)])
        if name.returncode != 0 or geom.returncode != 0:
            continue  # the window closed between search and query
        fields = dict(line.partition("=")[::2]
                      for line in text(geom.stdout).splitlines())
        items.append({
            "id": wid, "name": text(name.stdout).rstrip("\n"),
            "x": int(fields["X"]), "y": int(fields["Y"]),
            "w": int(fields["WIDTH"]), "h": int(fields["HEIGHT"]),
            "active": wid == active,
        })
    return {"windows": [item["name"] for item in items], "items": items,
            "active": active}


def pointer(body: dict[str, Any]) -> list[str]:
    action = str(body.get("action") or "click")
    x, y = point(body, "x", "y")
    button = BUTTON_NAMES.get(str(body.get("button", 1)).lower())
    if button is None:
        raise ValueError("button must be 1-3 or left/middle/right")
    mods = modifiers(body)
    move = ["mousemove", str(x), str(y)]
    if action == "move":
        return with_modifiers(mods, move)
    if action == "click":
        return with_modifiers(mods, [*move, "click", button])
    if action in ("double", "triple"):
        count = "2" if action == "double" else "3"
        return with_modifiers(mods, [*move, "click", "--repeat", count,
                                     "--delay", "80", button])
    if action == "down":
        return with_modifiers(mods, [*move, "mousedown", button])
    if action == "up":
        return with_modifiers(mods, [*move, "mouseup", button])
    if action == "drag":
        to_x, to_y = point(body, "to_x", "to_y")
        # Intermediate moves and short sleeps let toolkits see a real drag.
        mid_x, mid_y = (x + to_x) // 2, (y + to_y) // 2
        return with_modifiers(mods, [
            *move, "mousedown", button, "sleep", "0.1",
            "mousemove", str(mid_x), str(mid_y), "sleep", "0.1",
            "mousemove", str(to_x), str(to_y), "sleep", "0.1",
            "mouseup", button])
    if action == "scroll":
        direction = str(body.get("direction") or "down").lower()
        if direction not in SCROLL_BUTTONS:
            raise ValueError(f"direction must be one of {sorted(SCROLL_BUTTONS)}")
        amount = bounded_int(body.get("amount", 3), "amount", 1, 50)
        return with_modifiers(mods, [*move, "click", "--repeat", str(amount),
                                     "--delay", "30", SCROLL_BUTTONS[direction]])
    raise ValueError(f"unknown pointer action: {action!r}")


def key(body: dict[str, Any]) -> dict[str, Any]:
    keys = body.get("keys")
    if keys is None:
        keys = [body.get("key") or ""]
    if not isinstance(keys, list) or not keys or not all(
            isinstance(item, str) and item for item in keys):
        raise ValueError("key (string) or keys (non-empty list of strings) is required")
    action = str(body.get("action") or "press")
    if action == "press":
        repeat = bounded_int(body.get("repeat", 1), "repeat", 1, 100)
        argv = ["xdotool", "key", "--clearmodifiers", "--delay", "40"]
        argv += keys * repeat
        return result(run(argv, timeout=60))
    if action == "hold":
        seconds = float(body.get("seconds", 0.5))
        if not 0 < seconds <= 10:
            raise ValueError("seconds must be in (0, 10]")
        return result(run(["xdotool", "keydown", *keys, "sleep", str(seconds),
                           "keyup", *reversed(keys)], timeout=seconds + 15))
    if action in ("down", "up"):
        return result(run(["xdotool", f"key{action}", *keys]))
    raise ValueError(f"unknown key action: {action!r}")


def window(body: dict[str, Any]) -> dict[str, Any]:
    wid = str(int(body["id"]))
    action = str(body.get("action") or "activate")
    if action == "activate":
        argv = ["xdotool", "windowactivate", "--sync", wid]
    elif action == "close":
        argv = ["xdotool", "windowclose", wid]
    elif action == "kill":
        argv = ["xdotool", "windowkill", wid]
    elif action == "minimize":
        argv = ["xdotool", "windowminimize", wid]
    elif action == "move":
        x, y = point(body, "x", "y")
        argv = ["xdotool", "windowmove", "--sync", wid, str(x), str(y)]
    elif action == "resize":
        w = bounded_int(body["w"], "w", 1, SIZE[0])
        h = bounded_int(body["h"], "h", 1, SIZE[1])
        argv = ["xdotool", "windowsize", "--sync", wid, str(w), str(h)]
    else:
        raise ValueError(f"unknown window action: {action!r}")
    return result(run(argv))


def clipboard_set(value: str) -> dict[str, Any]:
    # xclip stays in the background to own the selection; its pipes must not
    # be ours or subprocess.run would wait for it forever.
    with LOCK:
        proc = subprocess.run(
            ["xclip", "-selection", "clipboard", "-in"],
            input=value.encode("utf-8"), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15, env=env(), check=False)
    return {"ok": proc.returncode == 0, "returncode": proc.returncode}


def clipboard_get() -> dict[str, Any]:
    proc = run(["xclip", "-selection", "clipboard", "-out"])
    # xclip exits 1 when the clipboard is empty or unowned: report "".
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"xclip failed: {text(proc.stderr).strip()}")
    return {"text": text(proc.stdout) if proc.returncode == 0 else ""}


def launch(body: dict[str, Any]) -> dict[str, Any]:
    """Start a GUI program detached from the request and from this server."""
    command = body.get("command")
    if not isinstance(command, list) or not command:
        raise ValueError("command must be a non-empty argv list")
    argv = [str(part) for part in command]
    cwd = str(body.get("cwd") or os.environ.get("HOME") or "/")
    os.makedirs(LAUNCH_LOG_DIR, mode=0o700, exist_ok=True)
    log_path = os.path.join(LAUNCH_LOG_DIR, f"launch-{time.time_ns()}.log")
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(argv, cwd=cwd, env=env(),
                                stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
    wait = float(body.get("wait", 0))
    if not 0 <= wait <= 30:
        raise ValueError("wait must be between 0 and 30 seconds")
    if wait:
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass  # still running after `wait`: the expected case for a GUI app
    # Reap the child in the background so it never lingers as a zombie.
    threading.Thread(target=proc.wait, daemon=True).start()
    return {"pid": proc.pid, "log": log_path, "running": proc.poll() is None,
            "returncode": proc.poll()}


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
        path, _, raw_query = self.path.partition("?")
        query = parse_qs(raw_query)
        try:
            if path == "/health":
                self._json(200, {"ok": True, "display": DISPLAY,
                                 "size": list(SIZE), "vnc": 6080,
                                 "features": FEATURES})
            elif path in ("/screenshot.png", "/screenshot"):
                if path == "/screenshot.png" and "format" in query:
                    raise ValueError("use /screenshot?format=... for other formats")
                data, mime = screenshot(query)
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/cursor":
                self._json(200, cursor())
            elif path == "/windows":
                self._json(200, windows())
            elif path == "/clipboard":
                self._json(200, clipboard_get())
            else:
                self._json(404, {"error": "no such endpoint"})
        except (KeyError, ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except subprocess.TimeoutExpired:
            self._json(504, {"error": "command timed out"})
        except Exception as exc:  # noqa: BLE001 - the API must stay up
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = self.path.split("?", 1)[0]
        try:
            body = self._body()
            if path == "/pointer":
                self._json(200, result(run(pointer(body), timeout=30)))
            elif path == "/type":
                value = str(body.get("text") or "")
                delay = bounded_int(body.get("delay", 12), "delay", 0, 200)
                # Read the text from stdin so a leading "-" is never taken
                # for an xdotool option.
                proc = run(["xdotool", "type", "--delay", str(delay),
                            "--clearmodifiers", "--file", "-"],
                           timeout=120, stdin=value.encode("utf-8"))
                self._json(200, {"ok": proc.returncode == 0,
                                 "returncode": proc.returncode})
            elif path == "/key":
                self._json(200, key(body))
            elif path == "/window":
                self._json(200, window(body))
            elif path == "/clipboard":
                self._json(200, clipboard_set(str(body.get("text") or "")))
            elif path == "/launch":
                self._json(200, launch(body))
            elif path == "/exec":
                command = body.get("command")
                if not isinstance(command, list) or not command:
                    raise ValueError("command must be a non-empty argv list")
                argv = [str(part) for part in command]
                timeout = max(1, min(300, int(body.get("timeout", 30))))
                # Not under LOCK: a long command must not freeze screenshots
                # and input. Use /launch for programs that keep running.
                proc = subprocess.run(
                    argv, capture_output=True, timeout=timeout,
                    stdin=subprocess.DEVNULL, env=env(), check=False)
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

#!/usr/bin/env python3
"""mvm web panel: static single-page UI plus a bearer-token-injecting API proxy.

The panel exists so that a browser can talk to ``mvm-api`` without ever holding
the shared secret.  The bearer token lives in ``/etc/mvm/token`` (mode 0600,
root-only); this process -- which runs as root under ``mvm-panel.service`` --
reads it server-side, attaches it to every proxied request, and never exposes it
to the client, the access log, or an error message.

Routes
------
``GET  /``              index.html of the SPA
``GET  /<asset>``       static files from the ``web/`` directory
``GET  /healthz``       liveness probe, plain text ``ok``
``*    /api/<path>``    proxied to ``<upstream>/v1/<path>`` with the token added

Only the Python standard library is used, and the server has no build step.
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

__version__ = "0.1.0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
DEFAULT_TOKEN_FILE = "/etc/mvm/token"
DEFAULT_UPSTREAM = "http://127.0.0.1:8787"

#: Requests larger than this are refused before they reach the API (the API has
#: the same limit; this keeps the proxy from buffering something absurd).
MAX_BODY_BYTES = 1024 * 1024

#: ``POST``/``DELETE`` can drive a real container lifecycle (pct create, pct
#: destroy, ...) so they get a generous budget; reads stay snappy.
TIMEOUT_READ = 60.0
TIMEOUT_WRITE = 300.0

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".txt": "text/plain; charset=utf-8",
    ".webmanifest": "application/manifest+json",
}

LOG = logging.getLogger("mvm.panel")


class PanelError(Exception):
    """An error that is safe to show to the browser as JSON."""

    def __init__(self, status: int, message: str, detail: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail


class TokenSource:
    """Reads the API bearer token from disk, caching it by mtime.

    The value is never logged, echoed or returned over HTTP.  Rotating the file
    (the API re-reads it per request as well) is picked up on the next proxied
    request because the stat signature changes.
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._value: str | None = None
        self._signature: tuple[int, int] | None = None

    def get(self) -> str:
        try:
            stat = os.stat(self.path)
        except OSError as exc:
            raise PanelError(
                503,
                "API token is not available on the panel host",
                f"cannot stat {self.path}: {exc.strerror or exc}",
            ) from exc
        signature = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._value is not None and self._signature == signature:
                return self._value
            try:
                with open(self.path, "r", encoding="utf-8") as handle:
                    value = handle.read().strip()
            except OSError as exc:
                raise PanelError(
                    503,
                    "API token is not readable by the panel",
                    f"cannot read {self.path}: {exc.strerror or exc}",
                ) from exc
            if not value:
                raise PanelError(503, "API token file is empty", self.path)
            self._value = value
            self._signature = signature
            LOG.info("loaded API token from %s (len=%d)", self.path, len(value))
            return value


class PanelConfig:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        root: str,
        token_file: str,
        upstream: str,
        prefix: str,
        access_log: bool,
    ):
        self.host = host
        self.port = port
        self.root = os.path.realpath(root)
        self.token_file = token_file
        self.upstream = upstream.rstrip("/")
        self.prefix = _normalise_prefix(prefix)
        self.access_log = access_log


def _normalise_prefix(value: str) -> str:
    value = (value or "").strip().strip("/")
    return f"/{value}" if value else ""


def _default_web_root() -> str:
    """Locate the bundled ``web/`` assets.

    Checked in order, so that a source checkout, the ``/opt/mvm`` layout and a
    pip-installed package (where ``web/`` ships as package data) all work
    without configuration:

    1. ``<package parent>/web`` -- repository and ``/opt/mvm`` layout
    2. ``<package>/web`` -- installed package data
    3. ``<sys.prefix>/share/mvm/web`` -- ``data-files`` style install
    4. ``/usr/local/share/mvm/web`` -- hand-placed assets

    ``$MVM_PANEL_ROOT`` still overrides everything (see :mod:`mvm.panel`'s
    argument parser).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), "web"),
        os.path.join(here, "web"),
        os.path.join(sys.prefix, "share", "mvm", "web"),
        "/usr/local/share/mvm/web",
    ]
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0]


def _guess_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in MIME_TYPES:
        return MIME_TYPES[ext]
    guessed, _encoding = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


class Handler(BaseHTTPRequestHandler):
    server_version = f"mvm-panel/{__version__}"
    protocol_version = "HTTP/1.1"
    #: Populated by :func:`make_server`.
    config: PanelConfig
    tokens: TokenSource

    # -- plumbing ------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        # BaseHTTPRequestHandler's default writes to stderr unconditionally.
        # Route it through logging so the unit captures it, and never pass
        # request headers (they may carry the proxy-added token) into the log.
        if self.config.access_log:
            LOG.info("%s - %s", self.address_string(), fmt % args)

    def _now(self) -> float:
        return time.time()

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, default=str).encode("utf-8", "replace")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _error(self, status: int, message: str, detail: str | None = None) -> None:
        payload: dict[str, Any] = {"error": message}
        if detail:
            payload["detail"] = detail
        self._send_json(status, payload)

    # -- request routing -----------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._route("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._route("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._route("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._route("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._route("PATCH")

    def _route(self, method: str) -> None:
        started = self._now()
        status = 0
        path = ""
        try:
            parsed = urlsplit(self.path)
            if parsed.path == "/healthz":
                # Liveness stays at the root even when the panel is mounted
                # under a path prefix, so probes do not need to know the prefix.
                self._send_bytes(
                    200,
                    b"ok\n",
                    "text/plain; charset=utf-8",
                    {"Cache-Control": "no-store"},
                )
                status = 200
                return
            prefix = self.config.prefix
            if prefix:
                if parsed.path == prefix:
                    # Let the browser's relative asset URLs resolve under the
                    # prefix by sending it to the directory form.
                    self.send_response(301)
                    self.send_header("Location", prefix + "/")
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    status = 301
                    return
                if not parsed.path.startswith(prefix + "/"):
                    self._error(404, "not found", f"outside the {prefix} prefix")
                    status = 404
                    return
                path = parsed.path[len(prefix):] or "/"
            else:
                path = parsed.path or "/"
            query = parsed.query
            if path == "/healthz":
                body = b"ok\n"
                self._send_bytes(
                    200,
                    body,
                    "text/plain; charset=utf-8",
                    {"Cache-Control": "no-store"},
                )
                status = 200
                return
            if path == "/api" or path.startswith("/api/"):
                status = self._proxy(method, path, query)
                return
            if method not in {"GET", "HEAD"}:
                self._error(405, "method not allowed for static assets")
                status = 405
                return
            status = self._static(path)
        except PanelError as exc:
            self._error(exc.status, exc.message, exc.detail)
            status = exc.status
        except (BrokenPipeError, ConnectionResetError):
            status = 499
        except Exception as exc:  # noqa: BLE001 - the panel must not crash
            LOG.exception("unhandled panel error on %s %s", method, self.path)
            self._error(500, "panel internal error", str(exc))
            status = 500
        finally:
            if self.config.access_log:
                LOG.info(
                    "%s %s %s -> %d (%.0fms)",
                    self.address_string(),
                    method,
                    self.path,
                    status,
                    (self._now() - started) * 1000,
                )

    # -- static files ----------------------------------------------------
    def _resolve_static(self, path: str) -> str | None:
        raw = unquote(path)
        if "\x00" in raw or "\\" in raw:
            return None
        relative = raw.lstrip("/")
        candidate = os.path.realpath(os.path.join(self.config.root, relative))
        root = self.config.root
        if candidate != root and not candidate.startswith(root + os.sep):
            return None
        return candidate

    def _static(self, path: str) -> int:
        if path in {"/", "/index.html"}:
            target = os.path.join(self.config.root, "index.html")
        else:
            target = self._resolve_static(path)
        if target is None:
            self._error(404, "not found", "path is outside the web root")
            return 404
        if os.path.isdir(target):
            index = os.path.join(target, "index.html")
            if path.endswith("/") and os.path.isfile(index):
                target = index
            else:
                self._error(404, "not found", "directory listing is disabled")
                return 404
        if not os.path.isfile(target):
            self._error(
                404,
                "not found",
                f"{path.lstrip('/') or '/'} does not exist in the panel bundle",
            )
            return 404
        return self._send_file(target)

    def _send_file(self, target: str) -> int:
        try:
            stat = os.stat(target)
            handle = open(target, "rb")
        except OSError as exc:
            self._error(404, "not found", exc.strerror or str(exc))
            return 404
        with handle:
            etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
            content_type = _guess_type(target)
            is_html = target.endswith((".html", ".htm"))
            # Code revalidates (a 304 on an unchanged file) so a panel update is
            # live on the next reload; only binary assets get a short TTL.
            is_binary = target.endswith((
                ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg",
                ".woff", ".woff2", ".ttf", ".otf",
            ))
            cache = "public, max-age=300" if is_binary else "no-cache"
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return 304
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(stat.st_size))
            self.send_header("Cache-Control", cache)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            if is_html:
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self' "
                    "'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
                    "connect-src 'self'; base-uri 'none'; form-action 'self'",
                )
            self.end_headers()
            if self.command == "HEAD":
                return 200
            try:
                while True:
                    chunk = handle.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        return 200

    # -- API proxy -------------------------------------------------------
    def _read_request_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return b""
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise PanelError(400, "invalid Content-Length") from exc
        if length < 0:
            raise PanelError(400, "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise PanelError(413, f"request body too large (limit {MAX_BODY_BYTES})")
        if not length:
            return b""
        body = self.rfile.read(length)
        if len(body) != length:
            raise PanelError(400, "truncated request body")
        return body

    def _upstream_url(self, path: str, query: str) -> str:
        sub = path[len("/api"):]
        if sub in {"", "/"}:
            raise PanelError(404, "not found", "use /api/<endpoint>")
        url = f"{self.config.upstream}/v1{sub}"
        if query:
            url = f"{url}?{query}"
        return url

    def _origin_allowed(self) -> bool:
        """Reject cross-origin writes.

        The panel injects a bearer token, so a page on the public internet must
        not be able to drive it with a "simple" cross-origin request.  A browser
        always sends ``Origin`` for cross-origin POSTs; same-origin requests send
        a matching one.  Non-browser clients (curl) send no Origin at all.
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or not parsed.netloc:
            return False
        return parsed.netloc.strip().lower() == host

    def _proxy(self, method: str, path: str, query: str) -> int:
        if method not in {"GET", "HEAD", "POST", "DELETE", "PUT", "PATCH"}:
            self._error(405, "method not allowed")
            return 405
        if not self._origin_allowed():
            self._error(403, "cross-origin request refused", "the panel is same-origin only")
            return 403
        if method in {"POST", "PUT", "PATCH"}:
            content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                self._error(
                    415,
                    "unsupported media type",
                    "mutating requests must send Content-Type: application/json",
                )
                return 415
        body = self._read_request_body() if method in {"POST", "PUT", "PATCH"} else b""
        url = self._upstream_url(path, query)
        token = self.tokens.get()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": f"mvm-panel/{__version__}",
        }
        content_type = self.headers.get("Content-Type")
        if body and content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(
            url,
            data=body if body else None,
            headers=headers,
            method="GET" if method == "HEAD" else method,
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({})  # never route localhost via env proxies
        )
        timeout = TIMEOUT_READ if method in {"GET", "HEAD"} else TIMEOUT_WRITE
        try:
            with opener.open(request, timeout=timeout) as response:
                payload = response.read()
                status = response.status
                upstream_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            payload = exc.read() or b""
            status = exc.code
            upstream_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            LOG.warning("upstream %s %s failed: %s", method, url, reason)
            self._error(
                502,
                "mvm API is unreachable",
                f"{self.config.upstream} did not answer ({reason})",
            )
            return 502
        if not upstream_type.startswith("application/json"):
            upstream_type = "application/json; charset=utf-8"
        if not payload:
            payload = b"{}"
        # Validate/normalise so a misbehaving upstream still yields JSON.
        try:
            json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            payload = json.dumps(
                {"error": "invalid JSON from mvm API", "status": status}
            ).encode("utf-8")
        self._send_bytes(
            status,
            payload,
            "application/json; charset=utf-8",
            {
                "Cache-Control": "no-store",
                "X-Mvm-Upstream": self.config.upstream,
            },
        )
        return status


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(config: PanelConfig) -> PanelServer:
    handler = type("BoundHandler", (Handler,), {})
    handler.config = config
    handler.tokens = TokenSource(config.token_file)
    server = PanelServer((config.host, config.port), handler)
    return server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mvm-panel",
        description="Serve the mvm web panel and proxy /api/* to the mvm API.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MVM_PANEL_HOST", DEFAULT_HOST),
        help=f"bind address (default: %(default)s, env MVM_PANEL_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MVM_PANEL_PORT", DEFAULT_PORT)),
        help="bind port (default: %(default)s, env MVM_PANEL_PORT)",
    )
    parser.add_argument(
        "--root",
        default=os.environ.get("MVM_PANEL_ROOT", _default_web_root()),
        help="static asset directory (default: %(default)s, env MVM_PANEL_ROOT)",
    )
    parser.add_argument(
        "--token-file",
        default=os.environ.get("MVM_PANEL_TOKEN_FILE", DEFAULT_TOKEN_FILE),
        help="API bearer token file (default: %(default)s)",
    )
    parser.add_argument(
        "--upstream",
        default=os.environ.get("MVM_API_URL", DEFAULT_UPSTREAM),
        help="mvm API base URL (default: %(default)s, env MVM_API_URL)",
    )
    parser.add_argument(
        "--prefix",
        default=os.environ.get("MVM_PANEL_PREFIX", ""),
        help="URL path prefix to strip, e.g. /panel (env MVM_PANEL_PREFIX)",
    )
    parser.add_argument(
        "--no-access-log",
        action="store_true",
        help="disable the per-request access log line",
    )
    parser.add_argument("--version", action="version", version=f"mvm-panel {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = PanelConfig(
        host=args.host,
        port=args.port,
        root=args.root,
        token_file=args.token_file,
        upstream=args.upstream,
        prefix=args.prefix,
        access_log=not args.no_access_log,
    )
    if not os.path.isfile(os.path.join(config.root, "index.html")):
        LOG.error("web root %s has no index.html; serving will 404", config.root)
    try:
        server = make_server(config)
    except OSError as exc:
        LOG.error("cannot bind %s:%d: %s", config.host, config.port, exc)
        return 1
    LOG.info(
        "mvm-panel %s listening on http://%s:%d (root=%s upstream=%s token=%s)",
        __version__,
        config.host,
        config.port,
        config.root,
        config.upstream,
        config.token_file,
    )
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        LOG.info("mvm-panel interrupted")
    finally:
        server.server_close()
        LOG.info("mvm-panel stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

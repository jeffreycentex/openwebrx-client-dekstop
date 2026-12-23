# SPDX-License-Identifier: GPL-3.0-or-later
"""Local HTTP/JSON control API (/api/v1, default 127.0.0.1:7373).

Uses only the Python standard library. Enforces browser protections (JSON
Content-Type on POST, loopback Host header check, no CORS), 64 KiB body cap,
and mandatory bearer token for non-loopback binds.
"""

from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import threading
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .network import BoundedConnections
from .service import ApiError, OwrxService

log = logging.getLogger(__name__)

API_VERSION = "v1"
MAX_BODY_BYTES = 65_536
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _is_loopback_bind(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_without_port(raw_host: str) -> str:
    h = raw_host.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end != -1 else h
    return h.split(":", 1)[0]


class _ApiHTTPServer(BoundedConnections, ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30.0

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("api %s: " + format, self.address_string(), *args)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _check_security(self) -> bool:
        owner: ApiServer = self.server.owner  # type: ignore[attr-defined]
        if owner.loopback_only:
            host_hdr = _host_without_port(self.headers.get("Host", ""))
            if host_hdr not in LOOPBACK_HOSTS:
                self._send_error_json(403, "forbidden_host", "disallowed Host header")
                return False
        if owner.token:
            auth = self.headers.get("Authorization", "")
            expected = f"Bearer {owner.token}"
            if not hmac.compare_digest(auth, expected):
                self._send_error_json(401, "unauthorized", "missing or invalid bearer token")
                return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_error_json(415, "unsupported_media_type", "Content-Type must be application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json(400, "bad_request", "invalid Content-Length")
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_error_json(413, "too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_error_json(400, "bad_json", "malformed JSON body")
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(400, "bad_json", "JSON body must be an object")
            return None
        return parsed

    def _dispatch(self, method: str) -> None:
        if not self._check_security():
            return
        path = urlsplit(self.path).path.rstrip("/") or "/"
        owner: ApiServer = self.server.owner  # type: ignore[attr-defined]
        handler = owner.routes.get((method, path))
        if handler is None:
            if any(p == path for _, p in owner.routes):
                self._send_error_json(405, "method_not_allowed", f"{method} not allowed on {path}")
            else:
                self._send_error_json(404, "not_found", f"unknown path {path}")
            return
        body: dict[str, Any] = {}
        if method == "POST":
            parsed = self._read_json_body()
            if parsed is None:
                return
            body = parsed
        try:
            status, payload = handler(body)
        except ApiError as e:
            self._send_error_json(e.http_status, e.code, str(e))
        except Exception as e:
            log.exception("unhandled API error on %s %s", method, path)
            self._send_error_json(500, "internal_error", str(e))
        else:
            out = {"ok": True}
            out.update(payload)
            self._send_json(status, out)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


class ApiServer:
    def __init__(
        self,
        service: OwrxService,
        host: str = "127.0.0.1",
        port: int = 7373,
        token: str = "",
    ) -> None:
        self.service = service
        self.host = host
        self.port = int(port)
        self.token = str(token or "")
        self.loopback_only = _is_loopback_bind(host)
        if not self.loopback_only and not self.token:
            raise ValueError("non-loopback API bind requires a bearer token")

        self.routes = {
            ("GET", "/api/v1"): self._handle_info,
            ("GET", "/api/v1/status"): self._handle_status,
            ("GET", "/api/v1/profiles"): self._handle_profiles,
            ("GET", "/api/v1/dv/log"): self._handle_dv_log,
            ("GET", "/api/v1/packet/log"): self._handle_packet_log,
            ("POST", "/api/v1/connect"): self._handle_connect,
            ("POST", "/api/v1/disconnect"): self._handle_disconnect,
            ("POST", "/api/v1/profile/select"): self._handle_select_profile,
            ("POST", "/api/v1/tune"): self._handle_tune,
            ("POST", "/api/v1/record/start"): self._handle_record_start,
            ("POST", "/api/v1/record/stop"): self._handle_record_stop,
        }
        self._srv: _ApiHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> tuple[str, int]:
        self.stop()
        srv = _ApiHTTPServer((self.host, self.port), _ApiHandler)
        srv.owner = self  # type: ignore[attr-defined]
        self._srv = srv
        self.port = srv.server_address[1]
        self._thread = threading.Thread(target=srv.serve_forever, name="owrx-api", daemon=True)
        self._thread.start()
        log.info("API listening on http://%s:%d/api/v1", self.host, self.port)
        return self.host, self.port

    def stop(self) -> None:
        srv, self._srv = self._srv, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _handle_info(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {
            "api_version": API_VERSION,
            "app_version": __version__,
            "endpoints": [f"{m} {p}" for m, p in sorted(self.routes)],
        }

    def _handle_status(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.status()

    def _handle_profiles(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"profiles": self.service.status()["profiles"]}

    def _handle_dv_log(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"entries": self.service.dv_log()}

    def _handle_packet_log(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"entries": self.service.packet_log()}

    def _handle_connect(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        server = body.get("server")
        if not server or not isinstance(server, str):
            raise ApiError("bad_request", "server is required", 400)
        wait = float(body.get("wait", 0.0))
        status = self.service.connect(
            server,
            magic_key=str(body.get("magic_key", "")),
            tls=bool(body.get("tls", False)),
            wait=wait,
        )
        return (200 if wait > 0 else 202), status

    def _handle_disconnect(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.disconnect()

    def _handle_select_profile(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        pid = body.get("profile_id") or body.get("profile")
        if not pid or not isinstance(pid, str):
            raise ApiError("bad_request", "profile_id is required", 400)
        return 200, self.service.select_profile(pid)

    def _handle_tune(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.tune(
            freq_hz=body.get("freq_hz"),
            freq_khz=body.get("freq_khz"),
            mode=body.get("mode"),
            passband=body.get("passband"),
            low_cut=body.get("low_cut"),
            high_cut=body.get("high_cut"),
            squelch_level=body.get("squelch_level"),
            profile_id=body.get("profile_id"),
            dmr_filter=body.get("dmr_filter"),
            secondary_mod=body.get("secondary_mod"),
        )

    def _handle_record_start(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rec = self.service.record_start(
            path=body.get("path"),
            directory=body.get("dir"),
            name=body.get("name"),
            ext=".wav",
            allowed_formats=(".wav",),
            max_seconds=body.get("max_seconds"),
        )
        return 200, {"recording": rec}

    def _handle_record_stop(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"recording_stopped": self.service.record_stop()}

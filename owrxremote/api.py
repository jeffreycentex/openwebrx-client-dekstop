# SPDX-License-Identifier: GPL-3.0-or-later
"""Local HTTP/JSON control API (/api/v1, default 127.0.0.1:7373).

Uses only the Python standard library (plus numpy for optional resampling).
Enforces browser protections (JSON Content-Type on POST, loopback Host header
check, no CORS), 64 KiB body cap, and mandatory bearer/X-Api-Token for
non-loopback binds.
"""

from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import math
import queue
import socket
import socketserver
import struct
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import numpy as np

from . import __version__
from .network import BoundedConnections
from .resample import StreamResampler
from .service import ApiError, OwrxService

log = logging.getLogger(__name__)

API_VERSION = 1
PREFIX = "/api/v1"
MAX_BODY_BYTES = 65_536
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
ALLOWED_AUDIO_RATES = (8000, 16000, 24000, 48000)
UNSUPPORTED_DSP_KEYS = ("auto_notch", "nb", "nb_gate_us", "nb_threshold", "manual_notch")


def _is_loopback_bind(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_without_port(raw_host: str) -> str:
    h = raw_host.strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end != -1 else h
    return h.split(":", 1)[0]


def _num(body: dict[str, Any], key: str, kind: type = float) -> Any:
    v = body.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ApiError("bad_request", f"{key} must be a number", 400)
    if not math.isfinite(v):
        raise ApiError("bad_request", f"{key} must be finite", 400)
    try:
        return kind(v)
    except (ValueError, OverflowError) as e:
        raise ApiError("bad_request", f"{key} is out of range", 400) from e


def _bool(body: dict[str, Any], key: str) -> bool | None:
    v = body.get(key)
    if v is None:
        return None
    if not isinstance(v, bool):
        raise ApiError("bad_request", f"{key} must be a boolean", 400)
    return v


def _str(body: dict[str, Any], key: str) -> str | None:
    v = body.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise ApiError("bad_request", f"{key} must be a string", 400)
    return v


def _qbool(query: dict[str, list[str]], key: str, default: bool = False) -> bool:
    if key not in query:
        return default
    raw = query[key][0].strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ApiError("bad_request", f"{key} must be true or false", 400)


def _qint(query: dict[str, list[str]], key: str, *, min_value: int | None = None) -> int | None:
    if key not in query:
        return None
    try:
        val = int(query[key][0])
    except ValueError as e:
        raise ApiError("bad_request", f"{key} must be an integer", 400) from e
    if min_value is not None and val < min_value:
        raise ApiError("bad_request", f"{key} must be >= {min_value}", 400)
    return val


def _qstr(query: dict[str, list[str]], key: str) -> str | None:
    if key not in query:
        return None
    return query[key][0]


def _qrate(query: dict[str, list[str]], default: int = 48000) -> int:
    if "rate" not in query:
        return default
    try:
        rate = int(query["rate"][0])
    except ValueError as e:
        raise ApiError("bad_request", "rate must be one of 8000, 16000, 24000, 48000", 400) from e
    if rate not in ALLOWED_AUDIO_RATES:
        raise ApiError("bad_request", "rate must be one of 8000, 16000, 24000, 48000", 400)
    return rate


def _streaming_wav_header(rate: int) -> bytes:
    """Standard 44-byte PCM WAV header with unknown (0xFFFFFFFF) length for live streaming."""
    byte_rate = rate * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 0xFFFFFFFF, b"WAVE",
        b"fmt ", 16, 1, 1, rate, byte_rate, 2, 16,
        b"data", 0xFFFFFFFF,
    )


class _ApiHTTPServer(BoundedConnections, ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        # Avoid socket.getfqdn() reverse-DNS stalls on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _ApiHTTPServer6(_ApiHTTPServer):
    address_family = socket.AF_INET6


class _ApiHandler(BaseHTTPRequestHandler):
    server_version = f"OpenWebRX-Remote/{__version__}"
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
        self.close_connection = True
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _check_security(self) -> bool:
        owner: ApiServer = self.server.owner  # type: ignore[attr-defined]
        host_hdr = _host_without_port(self.headers.get("Host", ""))
        if owner.loopback_only:
            if host_hdr not in LOOPBACK_HOSTS:
                self._send_error_json(403, "forbidden_host", "disallowed Host header")
                return False
        else:
            if host_hdr not in LOOPBACK_HOSTS and host_hdr not in owner.extra_hosts:
                self._send_error_json(403, "forbidden_host", "disallowed Host header")
                return False
        if owner.token:
            auth = self.headers.get("Authorization", "")
            given = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-Api-Token", "")
            if not hmac.compare_digest(given.encode("utf-8"), owner.token.encode("utf-8")):
                self._send_error_json(401, "unauthorized", "missing or invalid API token")
                return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        if self.headers.get("Transfer-Encoding"):
            self._send_error_json(400, "bad_request", "Transfer-Encoding is not supported")
            return None
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_error_json(415, "unsupported_media_type", "Content-Type must be application/json")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit())):
            self._send_error_json(400, "bad_request", "invalid Content-Length")
            return None
        length = int(lengths[0]) if lengths else 0
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_error_json(413, "too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
            return None
        raw = self.rfile.read(length) if length else b"{}"
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_error_json(400, "bad_json", "malformed JSON body")
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(400, "bad_json", "JSON body must be an object")
            return None
        return parsed

    def _serve_audio_clip(self, query: dict[str, list[str]]) -> None:
        owner: ApiServer = self.server.owner  # type: ignore[attr-defined]
        seconds = 10.0
        if "seconds" in query:
            try:
                seconds = float(query["seconds"][0])
            except ValueError as e:
                raise ApiError("bad_request", "seconds must be a number between 0.5 and 60", 400) from e
        source = (query["source"][0].strip().lower() if "source" in query else "recent")
        raw = _qbool(query, "raw", False)
        rate = _qrate(query, 48000)
        wav_data = owner.service.capture_audio_clip(seconds=seconds, source=source, raw=raw, rate=rate)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(wav_data)))
        self.send_header("Content-Disposition", 'inline; filename="owrx_clip.wav"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(wav_data)

    def _serve_audio_stream(self, query: dict[str, list[str]]) -> None:
        owner: ApiServer = self.server.owner  # type: ignore[attr-defined]
        raw = _qbool(query, "raw", False)
        rate = _qrate(query, 48000)
        radio = owner.service.radio
        try:
            q = radio.subscribe_audio(raw=raw)
        except RuntimeError as e:
            raise ApiError("conflict", str(e), 409) from e
        resampler: StreamResampler | None = None
        cur_rate: int | None = None
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.write(_streaming_wav_header(rate))
            self.wfile.flush()
            while not self.server.closing.is_set():  # type: ignore[attr-defined]
                try:
                    item = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if item is None:
                    break
                in_rate, chunk = item
                if not chunk:
                    continue
                if abs(float(in_rate) - float(rate)) >= 1e-3:
                    if resampler is None or cur_rate != in_rate:
                        resampler = StreamResampler(in_rate, rate)
                        cur_rate = in_rate
                    samples = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768.0
                    out = resampler.process(samples)
                    chunk = np.clip(np.rint(out * 32767.0), -32768, 32767).astype("<i2").tobytes()
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            radio.unsubscribe_audio(q)

    def _dispatch(self, method: str) -> None:
        if not self._check_security():
            return
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query, keep_blank_values=False)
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
            if method == "GET" and path == PREFIX + "/audio/clip":
                self._serve_audio_clip(query)
                return
            if method == "GET" and path == PREFIX + "/audio/stream":
                self._serve_audio_stream(query)
                return
            status, payload = handler(body if method == "POST" else query)
        except ApiError as e:
            self._send_error_json(e.http_status, e.code, str(e))
        except TimeoutError:
            self._send_error_json(408, "timeout", "request read timed out")
        except Exception as e:
            log.exception("unhandled API error on %s %s", method, path)
            self._send_error_json(500, "internal_error", str(e))
        else:
            out: dict[str, Any] = {"ok": status < 400}
            out.update(payload)
            self._send_json(status, out)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:
        self._send_error_json(405, "method_not_allowed", "CORS is not supported")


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
        self.extra_hosts: set[str] = set()
        if not self.loopback_only:
            if not self.token:
                raise ValueError("non-loopback API bind requires a bearer token")
            h = host.strip().lower()
            self.extra_hosts.add(h)
            self.extra_hosts.add(h.strip("[]"))

        self.routes: dict[tuple[str, str], Any] = {
            # Core discovery & status
            ("GET", PREFIX): self._handle_info,
            ("GET", PREFIX + "/status"): self._handle_status,
            # Connection
            ("POST", PREFIX + "/connect"): self._handle_connect,
            ("POST", PREFIX + "/disconnect"): self._handle_disconnect,
            # Profiles & bookmarks
            ("GET", PREFIX + "/profiles"): self._handle_profiles,
            ("POST", PREFIX + "/profiles"): self._handle_select_profile,
            ("POST", PREFIX + "/profile/select"): self._handle_select_profile,
            ("GET", PREFIX + "/bookmarks"): self._handle_bookmarks,
            # Tuning & DSP
            ("POST", PREFIX + "/tune"): self._handle_tune,
            ("GET", PREFIX + "/dsp"): self._handle_dsp_get,
            ("POST", PREFIX + "/dsp"): self._handle_dsp_post,
            # Audio control, clip & live stream
            ("POST", PREFIX + "/audio"): self._handle_audio,
            ("GET", PREFIX + "/audio/clip"): self._handle_audio,
            ("GET", PREFIX + "/audio/stream"): self._handle_audio,
            # Recording
            ("POST", PREFIX + "/record/start"): self._handle_record_start,
            ("POST", PREFIX + "/record/stop"): self._handle_record_stop,
            # Digital Voice (DMR, YSF, D-Star, M17, HDR/RDS)
            ("GET", PREFIX + "/dv"): self._handle_dv,
            ("GET", PREFIX + "/dv/metadata"): self._handle_dv,
            ("GET", PREFIX + "/dv/log"): self._handle_dv_log,
            ("POST", PREFIX + "/dv/clear"): self._handle_dv_clear,
            # Server-side message decoders (APRS, ACARS, VDL2, Meshtastic, MeshCore)
            ("GET", PREFIX + "/decoders"): self._handle_decoders,
            ("POST", PREFIX + "/decoders/start"): self._handle_decoder_start,
            ("POST", PREFIX + "/decoders/stop"): self._handle_decoder_stop,
            ("POST", PREFIX + "/decoders/meshcore/channels"): self._handle_meshcore_channels,
            ("GET", PREFIX + "/decoders/aprs"): lambda q: self._handle_decoder_packets("aprs", q),
            ("GET", PREFIX + "/decoders/acars"): lambda q: self._handle_decoder_packets("acars", q),
            ("GET", PREFIX + "/decoders/vdl2"): lambda q: self._handle_decoder_packets("vdl2", q),
            ("GET", PREFIX + "/decoders/meshtastic"): lambda q: self._handle_decoder_packets("meshtastic", q),
            ("GET", PREFIX + "/decoders/meshcore"): lambda q: self._handle_decoder_packets("meshcore", q),
            ("GET", PREFIX + "/packets"): self._handle_packets,
            ("GET", PREFIX + "/packet/log"): self._handle_packets,
            ("POST", PREFIX + "/packets/clear"): self._handle_packets_clear,
            # Cross-client endpoints not implemented by OpenWebRX+ Desktop Client (501)
            ("POST", PREFIX + "/data/start"): self._handle_not_implemented_data,
            ("POST", PREFIX + "/data/stop"): self._handle_not_implemented_data,
            ("POST", PREFIX + "/data/squelch"): self._handle_not_implemented_data,
            ("GET", PREFIX + "/data/text"): self._handle_not_implemented_data,
            ("POST", PREFIX + "/flamp/configure"): self._handle_not_implemented_flamp,
            ("POST", PREFIX + "/flamp/clear"): self._handle_not_implemented_flamp,
            ("GET", PREFIX + "/devices"): self._handle_not_implemented_hardware,
            ("POST", PREFIX + "/gain"): self._handle_not_implemented_hardware,
        }
        self._srv: _ApiHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> tuple[str, int]:
        self.stop()
        cls = _ApiHTTPServer6 if ":" in self.host else _ApiHTTPServer
        srv = cls((self.host, self.port), _ApiHandler)
        srv.owner = self  # type: ignore[attr-defined]
        srv.closing = threading.Event()  # type: ignore[attr-defined]
        self._srv = srv
        self.port = srv.server_address[1]
        self._thread = threading.Thread(target=srv.serve_forever, name="owrx-api", daemon=True)
        self._thread.start()
        log.info("API listening on http://%s:%d%s", self.host, self.port, PREFIX)
        return self.host, self.port

    def stop(self) -> None:
        srv, self._srv = self._srv, None
        if srv is not None:
            srv.closing.set()
            self.service.radio.close_audio_streams()
            srv.shutdown()
            srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    # ------------------------------------------------------------------
    # Route handlers
    # ------------------------------------------------------------------

    def _handle_info(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        implemented = [
            f"{m} {p}"
            for m, p in sorted(self.routes)
            if self.routes[(m, p)]
            not in (
                self._handle_not_implemented_data,
                self._handle_not_implemented_flamp,
                self._handle_not_implemented_hardware,
            )
        ]
        return 200, {
            "api": "openwebrx-remote",
            "api_version": API_VERSION,
            "app_version": __version__,
            "endpoints": implemented,
            "capabilities": {
                "connect": True,
                "devices": False,
                "profiles": True,
                "bookmarks": True,
                "tune": True,
                "gain": False,
                "record": True,
                "data": False,
                "flamp": False,
                "decoders": True,
                "dv": True,
                "dsp": True,
                "audio": True,
                "audio_clip": True,
                "audio_stream": True,
                "tx": False,
            },
            "data_modes": [],
            "decoders": ["aprs", "acars", "vdl2", "meshtastic", "meshcore"],
            "dv_modes": ["DMR", "YSF", "DSTAR", "M17", "HDR"],
        }

    def _handle_status(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        compact = _qbool(query, "compact", False)
        return 200, self.service.status(compact=compact)

    def _handle_connect(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        server = _str(body, "server")
        if not server:
            raise ApiError("bad_request", "server is required (e.g. 'sdr.example.com:8073' or 'https://sdr.example.com')", 400)
        magic_key = _str(body, "magic_key")
        if magic_key is None:
            # Accept KiwiSDR-style 'password' as an alias for OpenWebRX+ magic_key
            magic_key = _str(body, "password") or ""
        tls = _bool(body, "tls")
        if tls is None:
            tls = False
        wait = _num(body, "wait", float)
        if wait is None:
            wait = 0.0
        status = self.service.connect(
            server,
            magic_key=magic_key,
            tls=tls,
            wait=wait,
        )
        return (200 if wait > 0 else 202), status

    def _handle_disconnect(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.disconnect()

    def _handle_profiles(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        st = self.service.status()
        return 200, {
            "active_profile_id": st["tune"]["profile_id"] or None,
            "profiles": st["profiles"],
        }

    def _handle_select_profile(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        pid = _str(body, "profile_id") or _str(body, "id") or _str(body, "profile") or _str(body, "name")
        if not pid:
            raise ApiError("bad_request", "profile_id (or id / profile / name) is required", 400)
        wait = _num(body, "wait", float)
        if wait is None:
            wait = 0.0
        return 200, self.service.select_profile(pid, wait=wait)

    def _handle_bookmarks(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        bms = self.service.bookmarks()
        return 200, {"count": len(bms), "bookmarks": bms}

    def _handle_tune(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.tune(
            freq_hz=_num(body, "freq_hz", float),
            freq_khz=_num(body, "freq_khz", float),
            mode=_str(body, "mode"),
            passband=_num(body, "passband", int),
            low_cut=_num(body, "low_cut", int),
            high_cut=_num(body, "high_cut", int),
            squelch_level=_num(body, "squelch_level", float),
            profile_id=_str(body, "profile_id"),
            dmr_filter=_num(body, "dmr_filter", int),
            audio_service_id=_num(body, "audio_service_id", int),
            secondary_mod=_str(body, "secondary_mod"),
        )

    def _handle_dsp_get(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"dsp": self.service.radio.dsp_status()}

    def _handle_dsp_post(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        unsupported = [k for k in UNSUPPORTED_DSP_KEYS if k in body and body[k] is not None]
        if unsupported:
            raise ApiError(
                "not_implemented",
                f"DSP parameter(s) not implemented by OpenWebRX+ Desktop Client: {', '.join(unsupported)}",
                501,
            )
        dsp = self.service.configure_dsp(
            bandpass_enabled=_bool(body, "bandpass_enabled"),
            bandpass_center=_num(body, "bandpass_center", float),
            bandpass_width=_num(body, "bandpass_width", float),
            notch_enabled=_bool(body, "notch_enabled"),
            notch_center=_num(body, "notch_center", float),
            notch_width=_num(body, "notch_width", float),
            nr=_bool(body, "nr"),
            nr_threshold=_num(body, "nr_threshold", int),
        )
        return 200, {"dsp": dsp}

    def _handle_audio(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mute = _bool(body, "mute")
        if mute is None:
            raise ApiError("bad_request", "mute (boolean) is required", 400)
        return 200, {"audio": self.service.set_audio_mute(mute)}

    def _handle_record_start(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rec = self.service.record_start(
            path=_str(body, "path"),
            directory=_str(body, "dir"),
            name=_str(body, "name"),
            ext=".wav",
            allowed_formats=(".wav",),
            max_seconds=_num(body, "max_seconds", float),
        )
        return 200, {"recording": rec}

    def _handle_record_stop(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        info = self.service.record_stop()
        was_rec = info is not None
        rec_obj = (
            {"active": False, **info}
            if info is not None
            else {"active": False, "path": None, "seconds": 0.0, "gap_seconds": 0.0}
        )
        return 200, {
            "was_recording": was_rec,
            "recording": rec_obj,
            "recording_stopped": info,
        }

    # Digital Voice
    def _handle_dv(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"dv": self.service.dv_status()}

    def _handle_dv_log(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.query_dv_log(
            protocol=_qstr(query, "protocol"),
            since=_qint(query, "since", min_value=0),
            limit=_qint(query, "limit", min_value=0),
        )

    def _handle_dv_clear(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.service.clear_dv_log()
        return 200, {"dv": self.service.dv_status()}

    # Server-side message decoders & packets
    def _handle_decoders(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, {"decoders": self.service.decoders_status()}

    def _handle_decoder_start(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        decoder = _str(body, "decoder") or _str(body, "mode")
        if not decoder:
            raise ApiError("bad_request", "decoder is required (aprs, acars, vdl2, meshtastic, meshcore)", 400)
        channels = body.get("mesh_channels")
        if channels is not None and not isinstance(channels, list):
            raise ApiError("bad_request", "mesh_channels must be a list of strings", 400)
        return 200, self.service.start_decoder(
            decoder,
            freq_hz=_num(body, "freq_hz", float),
            freq_khz=_num(body, "freq_khz", float),
            mesh_channels=channels,
        )

    def _handle_decoder_stop(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.stop_decoder()

    def _handle_meshcore_channels(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        channels = body.get("channels")
        if not isinstance(channels, list) or not all(isinstance(c, str) for c in channels):
            raise ApiError("bad_request", "channels must be a list of strings (e.g. ['#test', '#mesh'])", 400)
        self.service.set_mesh_channels(channels)
        return 200, {"channels": channels}

    def _handle_decoder_packets(self, mode: str, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        res = self.service.query_packets(
            mode=mode,
            since=_qint(query, "since", min_value=0),
            limit=_qint(query, "limit", min_value=0),
        )
        if mode == "meshcore":
            res["mesh_channels"] = self.service.radio.mesh_channels
        return 200, res

    def _handle_packets(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return 200, self.service.query_packets(
            mode=_qstr(query, "mode"),
            since=_qint(query, "since", min_value=0),
            limit=_qint(query, "limit", min_value=0),
        )

    def _handle_packets_clear(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mode = _str(body, "mode")
        cleared = self.service.clear_packet_log(mode=mode)
        return 200, {"cleared": cleared, "mode": mode}

    # Not implemented stubs (501) for cross-client compatibility
    def _handle_not_implemented_data(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise ApiError(
            "not_implemented",
            "Built-in local FLDIGI/MFSK/Contestia data modem is not implemented in OpenWebRX+ Desktop Client. "
            "Use /api/v1/decoders and /api/v1/packets for server-side decoders (APRS, ACARS, VDL2, Meshtastic, MeshCore).",
            501,
        )

    def _handle_not_implemented_flamp(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise ApiError(
            "not_implemented",
            "FLAMP reception is not implemented in OpenWebRX+ Desktop Client.",
            501,
        )

    def _handle_not_implemented_hardware(self, _: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise ApiError(
            "not_implemented",
            "Local SDR hardware device discovery and gain control are not implemented in OpenWebRX+ Desktop Client. "
            "Use /api/v1/profiles to inspect and switch remote OpenWebRX+ SDR profiles.",
            501,
        )

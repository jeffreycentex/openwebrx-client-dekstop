# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal, stdlib-only RFC-6455 WebSocket client with TLS support.

Keeps the core transport and test suite free of external WebSocket libraries
and enforces frame/header size limits and TLS certificate verification.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
from typing import Literal

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

MAX_HEADER_BYTES = 16_384
MAX_FRAME_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap


class WebSocketError(Exception):
    """Protocol or handshake error on a WebSocket connection."""


class WebSocketClosed(WebSocketError):
    """Peer closed the WebSocket connection cleanly."""


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


class WebSocketClient:
    """Blocking RFC-6455 WebSocket client owned by a single worker thread."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._frag_op: int | None = None
        self._frag_buf = bytearray()
        self.peer_ip: str = ""

    def connect(
        self,
        host: str,
        port: int,
        path: str = "/ws/",
        tls: bool = False,
        timeout: float = 10.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.close()
        raw = socket.create_connection((host, port), timeout=timeout)
        try:
            self.peer_ip = raw.getpeername()[0]
            if tls:
                ctx = ssl_context or _make_ssl_context()
                sock: socket.socket = ctx.wrap_socket(raw, server_hostname=host)
            else:
                sock = raw
            sock.settimeout(timeout)
            self._sock = sock
            self._buf.clear()
            self._frag_op = None
            self._frag_buf.clear()
            self._handshake(host, port, path, tls)
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            self._sock = None
            raise

    def settimeout(self, timeout: float | None) -> None:
        if self._sock is not None:
            self._sock.settimeout(timeout)

    def _handshake(self, host: str, port: int, path: str, tls: bool) -> None:
        assert self._sock is not None
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        default_port = 443 if tls else 80
        host_hdr = f"[{host}]" if ":" in host else host
        if port != default_port:
            host_hdr = f"{host_hdr}:{port}"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: owrxremote\r\n"
            f"\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        # Read HTTP response headers
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("connection closed during WebSocket handshake")
            self._buf.extend(chunk)
            if len(self._buf) > MAX_HEADER_BYTES:
                raise WebSocketError("HTTP handshake response too large")

        hdr_end = self._buf.index(b"\r\n\r\n")
        raw_hdr = bytes(self._buf[:hdr_end]).decode("iso-8859-1")
        del self._buf[: hdr_end + 4]

        lines = raw_hdr.split("\r\n")
        if not lines or "101" not in lines[0]:
            raise WebSocketError(f"WebSocket upgrade rejected: {lines[0] if lines else ''}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise WebSocketError("invalid Sec-WebSocket-Accept header")

    def _fill_at_least(self, n: int) -> None:
        """Read into self._buf until it holds at least n bytes without consuming any."""
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketClosed("EOF while reading WebSocket frame")
            self._buf.extend(chunk)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise WebSocketClosed("socket is closed")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(OP_BINARY, data)

    def recv(self) -> tuple[Literal["text", "binary"], str | bytes]:
        """Receive one complete text or binary WebSocket message.

        Safe across socket.timeout: never consumes partial frame bytes from
        self._buf until the full frame has arrived.
        """
        while True:
            self._fill_at_least(2)
            b1, b2 = self._buf[0], self._buf[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            pos = 2

            if length == 126:
                self._fill_at_least(4)
                (length,) = struct.unpack_from("!H", self._buf, 2)
                pos = 4
            elif length == 127:
                self._fill_at_least(10)
                (length,) = struct.unpack_from("!Q", self._buf, 2)
                pos = 10

            if length > MAX_FRAME_BYTES:
                raise WebSocketError(f"frame exceeds limit ({length} bytes)")

            mask_len = 4 if masked else 0
            total = pos + mask_len + length
            self._fill_at_least(total)

            mask_key = bytes(self._buf[pos : pos + 4]) if masked else None
            payload = bytes(self._buf[pos + mask_len : total]) if length else b""
            del self._buf[:total]

            if mask_key is not None:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                try:
                    self._send_frame(OP_CLOSE, payload[:2])
                except OSError:
                    pass
                raise WebSocketClosed("peer sent close frame")

            if opcode in (OP_TEXT, OP_BINARY):
                if fin and self._frag_op is None:
                    if opcode == OP_TEXT:
                        return ("text", payload.decode("utf-8", errors="replace"))
                    return ("binary", payload)
                self._frag_op = opcode
                self._frag_buf = bytearray(payload)
            elif opcode == OP_CONT:
                if self._frag_op is None:
                    raise WebSocketError("unexpected continuation frame")
                self._frag_buf.extend(payload)
                if len(self._frag_buf) > MAX_FRAME_BYTES:
                    raise WebSocketError("fragmented message exceeds limit")
                if fin:
                    op = self._frag_op
                    data = bytes(self._frag_buf)
                    self._frag_op = None
                    self._frag_buf.clear()
                    if op == OP_TEXT:
                        return ("text", data.decode("utf-8", errors="replace"))
                    return ("binary", data)
            else:
                raise WebSocketError(f"unsupported WebSocket opcode: {opcode}")

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

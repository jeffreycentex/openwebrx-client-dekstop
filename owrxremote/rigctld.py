# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal hamlib rigctld (NET rigctl, hamlib model 2) server.

Lets WSJT-X, fldigi, JS8Call, GridTracker, Log4OM, `rigctl -m 2`, etc. read
and set frequency and mode across the SDRPlay frequency range (AM, USB, LSB,
CW, NFM/FM, WFM). All mutations go through OwrxService.

Receive-only: PTT commands (`t`/`T`) are accepted and ignored.
"""

from __future__ import annotations

import logging
import socket
import socketserver
import threading
from typing import Any, Callable

from .network import BoundedConnections
from .state import DEFAULT_MAX_FREQ_HZ, normalize_mode

log = logging.getLogger(__name__)

RPRT_OK = "RPRT 0\n"
RPRT_EINVAL = "RPRT -1\n"
RPRT_ENAVAIL = "RPRT -11\n"

S9_DBM = -73.0

LONG = {
    "f": "get_freq", "F": "set_freq", "m": "get_mode", "M": "set_mode",
    "v": "get_vfo", "V": "set_vfo", "t": "get_ptt", "T": "set_ptt",
    "s": "get_split_vfo", "S": "set_split_vfo", "l": "get_level", "L": "set_level",
    "q": "quit", "Q": "quit",
}
SHORT = {v: k for k, v in LONG.items()}

# Hamlib mode bits: AM (0x1), CW (0x2), USB (0x4), LSB (0x8), FM (0x20), WFM (0x40), FMN (1<<21)
MODE_BITS = hex(0x01 | 0x02 | 0x04 | 0x08 | 0x20 | 0x40 | (1 << 21))

VFO_NAMES = {
    "VFOA", "VFOB", "VFOC", "CURRVFO", "VFO", "MEM", "MAIN", "SUB", "TX", "RX",
    "MAINA", "MAINB", "MAINC", "SUBA", "SUBB", "SUBC", "NONE",
}


def _is_vfo(tok: str) -> bool:
    return tok.upper() in VFO_NAMES


def _to_hamlib_mode(mode: str) -> str:
    if mode == "NFM":
        return "FM"
    if mode == "BCFM":
        return "WFM"
    if mode == "SAM":
        return "AM"
    return mode


def _dump_state(max_hz: int = DEFAULT_MAX_FREQ_HZ) -> str:
    lines = [
        "0",
        "2",
        "0",
        "0.000000 %f %s -1 -1 0x1 0x1" % (float(max_hz), MODE_BITS),
        "0 0 0 0 0 0 0",
        "0 0 0 0 0 0 0",
    ]
    for step in (1, 10, 100, 1000, 5000, 6250, 9000, 10000, 12500, 25000):
        lines.append("%s %d" % (MODE_BITS, step))
    lines.append("0 0")
    lines += [
        "0xc 2600",        # USB/LSB
        "0x2 200",         # CW
        "0x1 8000",        # AM
        "0x20 8000",       # FM/NFM
        "0x40 150000",     # WFM
        "0 0",
    ]
    lines += ["0", "0", "0", "0"]
    lines += ["", ""]
    lines += ["0x0"] * 6
    lines += ["vfo_ops=0x0", "ptt_type=0x0", "done"]
    return "\n".join(lines) + "\n"


class _Handler(socketserver.StreamRequestHandler):
    timeout = 120.0

    def handle(self) -> None:
        srv: RigctldServer = self.server.owner  # type: ignore[attr-defined]
        peer = "%s:%s" % self.client_address[:2]
        srv._client_count(+1, peer)
        try:
            while True:
                raw = self.rfile.readline(4097)
                if not raw or len(raw) > 4096:
                    break
                text = raw.decode("ascii", "replace").strip("\r\n")
                if not text.strip():
                    continue
                reply, quit_now = self._dispatch(srv, text)
                if reply:
                    self.wfile.write(reply.encode("ascii"))
                    self.wfile.flush()
                if quit_now:
                    break
        except (OSError, socket.timeout):
            pass
        finally:
            srv._client_count(-1, peer)

    def _dispatch(self, srv: "RigctldServer", line: str) -> tuple[str, bool]:
        extended = False
        sep = "\n"
        if line.startswith("+"):
            extended = True
            line = line[1:].lstrip()
        elif line.startswith((";", "|", ",")):
            extended = True
            sep = line[0]
            line = line[1:].lstrip()

        parts = line.split()
        if not parts:
            return "", False
        cmd_tok = parts[0]
        args = parts[1:]

        if cmd_tok.startswith("\\"):
            cmd = cmd_tok[1:]
        elif len(cmd_tok) == 1 and cmd_tok in LONG:
            cmd = LONG[cmd_tok]
        else:
            cmd = cmd_tok

        if cmd == "quit":
            return "", True

        if args and _is_vfo(args[0]) and cmd in (
            "get_freq", "set_freq", "get_mode", "set_mode",
            "get_ptt", "set_ptt", "get_split_vfo", "set_split_vfo",
            "get_level", "set_level",
        ):
            args = args[1:]

        svc = srv.service
        tune = svc.radio.tune
        rc = 0
        body: list[tuple[str, str]] = []

        if cmd == "dump_state":
            return _dump_state(DEFAULT_MAX_FREQ_HZ), False
        elif cmd == "chk_vfo":
            body = [("CHKVFO", "0")]
        elif cmd == "get_powerstat":
            body = [("Power Status", "1")]
        elif cmd == "get_lock_mode":
            body = [("Locked", "0")]
        elif cmd == "get_freq":
            body = [("Frequency", str(int(tune.freq_hz)))]
        elif cmd == "set_freq":
            if not args:
                rc = -1
            else:
                try:
                    hz = float(args[0])
                    svc.tune(freq_hz=hz)
                except Exception:
                    rc = -1
        elif cmd == "get_mode":
            body = [("Mode", _to_hamlib_mode(tune.mode)), ("Passband", str(int(tune.passband)))]
        elif cmd == "set_mode":
            if not args:
                rc = -1
            else:
                mode = normalize_mode(args[0], allow_dv=True)
                if mode is None:
                    rc = -1
                else:
                    try:
                        pb = int(float(args[1])) if len(args) > 1 else 0
                        svc.tune(mode=mode, passband=pb if pb > 0 else None)
                    except Exception:
                        rc = -1
        elif cmd == "get_vfo":
            body = [("VFO", "VFOA")]
        elif cmd == "set_vfo":
            pass
        elif cmd == "get_ptt":
            body = [("PTT", "0")]
        elif cmd == "set_ptt":
            pass
        elif cmd == "get_split_vfo":
            body = [("Split", "0"), ("TX VFO", "VFOA")]
        elif cmd == "set_split_vfo":
            pass
        elif cmd == "get_level":
            lvl = args[0].upper() if args else ""
            if lvl == "STRENGTH":
                db = svc.radio.smeter_db
                rel = int(round((db if db is not None else -120.0) - S9_DBM))
                body = [("STRENGTH", str(rel))]
            else:
                rc = -11
        elif cmd == "set_level":
            pass
        else:
            rc = -11

        if not extended:
            if rc != 0:
                return f"RPRT {rc}\n", False
            if body:
                return "".join(f"{v}\n" for _, v in body), False
            return RPRT_OK, False

        out = [f"{cmd}:"]
        for k, v in body:
            out.append(f"{k}: {v}")
        out.append(f"RPRT {rc}")
        return sep.join(out) + "\n", False


class _TCPServer(BoundedConnections, socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class RigctldServer:
    def __init__(
        self,
        service: Any,
        host: str = "127.0.0.1",
        port: int = 4532,
        on_clients: Callable[[int], None] | None = None,
    ) -> None:
        self.service = service
        self.host = host
        self.port = int(port)
        self._on_clients = on_clients
        self._lock = threading.Lock()
        self._clients = 0
        self._srv: _TCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int] | None:
        if self._srv is None:
            return None
        return self._srv.server_address[:2]

    def start(self) -> tuple[str, int]:
        self.stop()
        srv = _TCPServer((self.host, self.port), _Handler)
        srv.owner = self  # type: ignore[attr-defined]
        self._srv = srv
        self.port = srv.server_address[1]
        self._thread = threading.Thread(target=srv.serve_forever, name="owrx-rigctld", daemon=True)
        self._thread.start()
        log.info("rigctld listening on %s:%d", self.host, self.port)
        return self.host, self.port

    def stop(self) -> None:
        srv, self._srv = self._srv, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _client_count(self, delta: int, peer: str) -> None:
        with self._lock:
            self._clients = max(0, self._clients + delta)
            count = self._clients
        log.debug("rigctld client %s (%d connected)", peer, count)
        if self._on_clients is not None:
            try:
                self._on_clients(count)
            except Exception:
                pass

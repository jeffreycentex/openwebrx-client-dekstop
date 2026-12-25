# SPDX-License-Identifier: GPL-3.0-or-later
"""Fake OpenWebRX+ (`luarvique/openwebrx`) WebSocket server for tests.

Simulates an SDRPlay-backed OpenWebRX+ instance with multiple band profiles
(40m, 20m, 2m, 70cm, FM Broadcast), AM/SAM/LSB/USB/CW/NFM/WFM/BCFM plus
optional DMR/YSF/D-Star/M17 modes, uncompressed or ADPCM audio/waterfall,
S-meter updates, bookmarks, magic_key locking, and DV metadata frames.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import socket
import struct
import threading
import time
from typing import Any

import numpy as np

from owrxremote.protocol import (
    ADPCM_SYNC_BYTES,
    ADPCM_SYNC_WORD,
    BIN_AUDIO,
    BIN_HD_AUDIO,
    BIN_HD_STEREO,
    BIN_WATERFALL,
    COMPRESS_FFT_PAD_N,
    IMA_INDEX_TABLE,
    IMA_STEP_TABLE,
)
from owrxremote.wsclient import OP_BINARY, OP_CLOSE, OP_PING, OP_PONG, OP_TEXT, WS_GUID


DEFAULT_PROFILES: dict[str, dict[str, Any]] = {
    "sdrplay|40m": {
        "name": "40m Amateur Band",
        "center_freq": 7_150_000,
        "samp_rate": 2_000_000,
        "start_freq": 7_074_000,
        "start_mod": "usb",
    },
    "sdrplay|20m": {
        "name": "20m Amateur Band",
        "center_freq": 14_150_000,
        "samp_rate": 2_000_000,
        "start_freq": 14_074_000,
        "start_mod": "usb",
    },
    "sdrplay|2m": {
        "name": "2m VHF Amateur",
        "center_freq": 146_000_000,
        "samp_rate": 4_000_000,
        "start_freq": 146_520_000,
        "start_mod": "nfm",
    },
    "sdrplay|70cm": {
        "name": "70cm UHF Amateur",
        "center_freq": 444_000_000,
        "samp_rate": 4_000_000,
        "start_freq": 446_000_000,
        "start_mod": "nfm",
    },
    "sdrplay|fm_broadcast": {
        "name": "FM Broadcast",
        "center_freq": 98_000_000,
        "samp_rate": 8_000_000,
        "start_freq": 97_900_000,
        "start_mod": "wfm",
    },
}


def encode_ima_adpcm(samples: np.ndarray, step_index: int = 0, predictor: int = 0) -> tuple[bytes, int, int]:
    """Encode int16 samples into OpenWebRX-compatible IMA-ADPCM bytes."""
    step = IMA_STEP_TABLE[step_index] if step_index else 0
    out = bytearray()
    n = len(samples)
    i = 0
    while i < n:
        byte_val = 0
        for shift in (0, 4):
            s = int(samples[i]) if i < n else predictor
            i += 1
            diff = s - predictor
            nibble = 0
            if diff < 0:
                nibble = 8
                diff = -diff
            if step > 0:
                delta = step >> 3
                if diff >= step:
                    nibble |= 4
                    diff -= step
                    delta += step
                if diff >= (step >> 1):
                    nibble |= 2
                    diff -= step >> 1
                    delta += step >> 1
                if diff >= (step >> 2):
                    nibble |= 1
                    delta += step >> 2
            else:
                delta = 0
            if nibble & 8:
                predictor = max(-32768, predictor - delta)
            else:
                predictor = min(32767, predictor + delta)
            step_index = max(0, min(88, step_index + IMA_INDEX_TABLE[nibble]))
            step = IMA_STEP_TABLE[step_index]
            byte_val |= nibble << shift
        out.append(byte_val)
    return bytes(out), step_index, predictor


def encode_ima_adpcm_with_sync(samples: np.ndarray) -> bytes:
    """Encode mono int16 samples into 'SYNC'-framed IMA-ADPCM blocks."""
    out = bytearray()
    step_index = 0
    predictor = 0
    block_samples = ADPCM_SYNC_BYTES * 2
    for start in range(0, len(samples), block_samples):
        chunk = samples[start : start + block_samples]
        if len(chunk) < block_samples:
            padded = np.zeros(block_samples, dtype=np.int16)
            padded[: len(chunk)] = chunk
            chunk = padded
        out.extend(ADPCM_SYNC_WORD)
        out.extend(struct.pack("<hh", step_index, predictor))
        encoded, step_index, predictor = encode_ima_adpcm(chunk, step_index, predictor)
        out.extend(encoded)
    return bytes(out)


def _send_ws_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + payload)


def _recv_exact(sock: socket.socket, buf: bytearray, n: int) -> bytes:
    while len(buf) < n:
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            raise EOFError("client disconnected")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _recv_ws_frame(sock: socket.socket, buf: bytearray) -> tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, buf, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, buf, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, buf, 8))
    mask = _recv_exact(sock, buf, 4) if masked else None
    payload = _recv_exact(sock, buf, length) if length else b""
    if mask is not None:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


# `secondary_demod` values sent while each decoder runs. Real messages, shortened.
DECODER_MESSAGES: dict[str, dict[str, Any]] = {
    "acars": {"mode": "ACARS", "type": "Free Text", "aircraft": "N436UA", "flight": "UA2135",
              "message": "GATE B12", "freq": 131_550_000},
    "meshcore": {"mode": "LORA", "freq": 910_525_000, "crc": 1,
                 "payload": "FUIBAgMEEayFnThvAh6MIVcAK2rDt2HAjFvk4nYcYrJGT9nd9CLNP9M="},
}


class FakeOwrxServer:
    """In-process fake OpenWebRX+ WebSocket server for deterministic testing."""

    def __init__(
        self,
        *,
        audio_compression: str = "none",
        fft_compression: str = "none",
        fft_size: int = 256,
        enable_dv_modes: bool = True,
        magic_key: str = "",
        locked_profiles: set[str] | None = None,
        allow_center_freq_changes: bool = False,
        backoff_reason: str | None = None,
        profiles: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.audio_compression = audio_compression
        self.fft_compression = fft_compression
        self.fft_size = fft_size
        self.enable_dv_modes = enable_dv_modes
        self.magic_key = magic_key
        self.locked_profiles = set(locked_profiles or ())
        self.allow_center_freq_changes = allow_center_freq_changes
        self.backoff_reason = backoff_reason
        self.profiles = {k: dict(v) for k, v in (profiles or DEFAULT_PROFILES).items()}
        self.active_profile_id = next(iter(self.profiles))

        self.received_messages: list[dict[str, Any]] = []
        self.handshakes: list[str] = []
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.host = "127.0.0.1"
        self.port = 0

    def start(self) -> tuple[str, int]:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "FakeOwrxServer":
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _modes_payload(self) -> list[dict[str, Any]]:
        modes: list[dict[str, Any]] = [
            {"modulation": "nfm", "name": "FM", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": -4000, "high_cut": 4000}},
            {"modulation": "wfm", "name": "WFM", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": -75000, "high_cut": 75000}},
            {"modulation": "am", "name": "AM", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": -4000, "high_cut": 4000}},
            {"modulation": "sam", "name": "SAM", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": -4000, "high_cut": 4000}},
            {"modulation": "lsb", "name": "LSB", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": -2750, "high_cut": -150}},
            {"modulation": "usb", "name": "USB", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": 150, "high_cut": 2750}},
            {"modulation": "cw", "name": "CW", "type": "analog", "requirements": [], "squelch": True, "bandpass": {"low_cut": 700, "high_cut": 900}},
            {"modulation": "bcfm", "name": "BCFM", "type": "analog", "requirements": [], "squelch": True, "ifRate": 192000},
            {"modulation": "packet", "name": "Packet", "type": "digimode", "underlying": ["nfm"], "requirements": ["packet"], "squelch": False, "bandpass": {"low_cut": -6250, "high_cut": 6250}},
        ]
        modes.extend({"modulation": m, "name": m, "type": "digimode", "squelch": False} for m in DECODER_MESSAGES)
        if self.enable_dv_modes:
            modes.extend([
                {"modulation": "dmr", "name": "DMR", "type": "analog", "requirements": ["digital_voice_digiham"], "squelch": False, "bandpass": {"low_cut": -6250, "high_cut": 6250}},
                {"modulation": "ysf", "name": "YSF", "type": "analog", "requirements": ["digital_voice_digiham"], "squelch": False, "bandpass": {"low_cut": -6250, "high_cut": 6250}},
                {"modulation": "dstar", "name": "D-Star", "type": "analog", "requirements": ["digital_voice_digiham"], "squelch": False, "bandpass": {"low_cut": -3250, "high_cut": 3250}},
                {"modulation": "m17", "name": "M17", "type": "analog", "requirements": ["digital_voice_m17"], "squelch": False, "bandpass": {"low_cut": -6250, "high_cut": 6250}},
            ])
        return modes

    def _send_json(self, conn: socket.socket, lock: threading.Lock, obj: dict[str, Any]) -> None:
        with lock:
            _send_ws_frame(conn, OP_TEXT, json.dumps(obj).encode("utf-8"))

    def _send_profile_config(self, conn: socket.socket, lock: threading.Lock, profile_id: str) -> None:
        prof = self.profiles[profile_id]
        sdr_id, pid = profile_id.split("|", 1)
        cfg = {
            "sdr_id": sdr_id,
            "profile_id": pid,
            "center_freq": prof["center_freq"],
            "samp_rate": prof["samp_rate"],
            "start_freq": prof["start_freq"],
            "start_offset_freq": prof["start_freq"] - prof["center_freq"],
            "start_mod": prof["start_mod"],
            "waterfall_levels": {"min": -88, "max": -20},
            "initial_squelch_level": -150,
            "initial_nr_level": 0,
        }
        self._send_json(conn, lock, {"type": "config", "value": cfg})
        self._send_json(conn, lock, {
            "type": "bookmarks",
            "value": [
                {"name": f"{prof['name']} Calling", "frequency": prof["start_freq"], "modulation": prof["start_mod"]}
            ],
        })

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        send_lock = threading.Lock()
        dsp_started = threading.Event()
        client_done = threading.Event()
        state: dict[str, Any] = {
            "profile_id": self.active_profile_id,
            "mod": self.profiles[self.active_profile_id]["start_mod"],
            "secondary_mod": "",
            "output_rate": 12000,
            "hd_output_rate": 48000,
        }

        try:
            conn.settimeout(2.0)
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            hdr_end = buf.index(b"\r\n\r\n")
            raw_hdr = bytes(buf[:hdr_end]).decode("iso-8859-1")
            del buf[: hdr_end + 4]

            key = ""
            for line in raw_hdr.split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            conn.sendall(resp)

            # Wait for client handshake
            op, payload = _recv_ws_frame(conn, buf)
            if op != OP_TEXT:
                return
            hs = payload.decode("utf-8")
            self.handshakes.append(hs)
            if not hs.startswith("SERVER DE CLIENT"):
                return
            with send_lock:
                _send_ws_frame(conn, OP_TEXT, b"CLIENT DE SERVER server=openwebrx version=v1.2.134-fake")

            if self.backoff_reason:
                self._send_json(conn, send_lock, {"type": "backoff", "reason": self.backoff_reason})
                return

            # Send initial config, features, modes, profiles
            self._send_json(conn, send_lock, {
                "type": "config",
                "value": {
                    "fft_size": self.fft_size,
                    "audio_compression": self.audio_compression,
                    "fft_compression": self.fft_compression,
                    "allow_center_freq_changes": self.allow_center_freq_changes,
                },
            })
            self._send_json(conn, send_lock, {"type": "modes", "value": self._modes_payload()})
            self._send_json(conn, send_lock, {
                "type": "profiles",
                "value": [{"id": pid, "name": p["name"]} for pid, p in self.profiles.items()],
            })
            self._send_profile_config(conn, send_lock, state["profile_id"])

            def stream_loop() -> None:
                phase = 0.0
                tick = 0
                while not self._stop.is_set() and not client_done.is_set():
                    if not dsp_started.wait(timeout=0.05):
                        continue
                    tick += 1
                    try:
                        # 1. Waterfall FFT frame (0x01)
                        bins = np.full(self.fft_size, -75.0, dtype=np.float32)
                        bins[self.fft_size // 2] = -35.0
                        if self.fft_compression == "adpcm":
                            i16 = np.concatenate([
                                np.full(COMPRESS_FFT_PAD_N, -7500, dtype=np.int16),
                                (bins * 100.0).astype(np.int16),
                            ])
                            fft_bytes, _, _ = encode_ima_adpcm(i16)
                        else:
                            fft_bytes = bins.astype("<f4").tobytes()
                        with send_lock:
                            _send_ws_frame(conn, OP_BINARY, bytes([BIN_WATERFALL]) + fft_bytes)

                        # 2. Audio frame (0x02 / 0x04 / 0x06)
                        mod = state["mod"]
                        is_hd = mod in ("wfm", "bcfm")
                        is_stereo = mod == "bcfm"
                        rate = state["hd_output_rate"] if is_hd else state["output_rate"]
                        n_samp = ADPCM_SYNC_BYTES * 2 if self.audio_compression == "adpcm" else 480
                        t = (np.arange(n_samp, dtype=np.float64) + phase) / rate
                        phase += n_samp
                        tone = (np.sin(2.0 * math.pi * 800.0 * t) * 8000.0).astype(np.int16)
                        if is_stereo:
                            if self.audio_compression == "none":
                                interleaved = np.empty(n_samp * 2, dtype="<i2")
                                interleaved[0::2] = tone
                                interleaved[1::2] = tone
                                audio_bytes = interleaved.tobytes()
                            else:
                                audio_bytes = encode_ima_adpcm_with_sync(tone)
                                is_stereo = False  # send as HD mono if ADPCM in fake
                            tag = BIN_HD_STEREO if is_stereo else BIN_HD_AUDIO
                        else:
                            audio_bytes = (
                                encode_ima_adpcm_with_sync(tone)
                                if self.audio_compression == "adpcm"
                                else tone.astype("<i2").tobytes()
                            )
                            tag = BIN_HD_AUDIO if is_hd else BIN_AUDIO
                        with send_lock:
                            _send_ws_frame(conn, OP_BINARY, bytes([tag]) + audio_bytes)

                        # 3. S-meter JSON
                        self._send_json(conn, send_lock, {"type": "smeter", "value": 1e-6})

                        # 4. DV metadata when tuned to a DV mode
                        if tick % 2 == 0 and mod in ("dmr", "ysf", "dstar", "m17"):
                            if mod == "dmr":
                                meta = {"protocol": "DMR", "slot": 0, "sync": "voice", "source": 3148001, "talkeralias": "W5TEST", "type": "group", "target": "3100"}
                            elif mod == "ysf":
                                meta = {"protocol": "YSF", "mode": "V/D mode 1", "source": "W5TEST", "up": "ALL", "down": "CQ"}
                            elif mod == "dstar":
                                meta = {"protocol": "DSTAR", "sync": "voice", "ourcall": "W5TEST", "yourcall": "CQCQCQ", "message": "73"}
                            else:
                                meta = {"protocol": "M17", "sync": "voice", "source": "W5TEST", "destination": "ALL"}
                            self._send_json(conn, send_lock, {"type": "metadata", "value": meta})

                        # 5. Packet/APRS secondary_demod when secondary_mod == 'packet'
                        if tick % 2 == 0 and state.get("secondary_mod") == "packet":
                            self._send_json(conn, send_lock, {
                                "type": "secondary_demod",
                                "value": {
                                    "mode": "APRS",
                                    "timestamp": int(time.time() * 1000),
                                    "source": "W5APRS-9",
                                    "destination": "APRS",
                                    "path": ["WIDE1-1", "WIDE2-1"],
                                    "lat": 30.2672,
                                    "lon": -97.7431,
                                    "comment": "Mobile in Austin",
                                },
                            })

                        # 6. The other message decoders
                        if tick % 2 == 0 and state.get("secondary_mod") in DECODER_MESSAGES:
                            self._send_json(conn, send_lock, {
                                "type": "secondary_demod", "value": DECODER_MESSAGES[state["secondary_mod"]],
                            })

                        time.sleep(0.03)
                    except OSError:
                        break

            streamer = threading.Thread(target=stream_loop, daemon=True)
            streamer.start()

            conn.settimeout(0.2)
            while not self._stop.is_set():
                try:
                    op, payload = _recv_ws_frame(conn, buf)
                except socket.timeout:
                    continue
                except (EOFError, OSError):
                    break
                if op == OP_CLOSE:
                    break
                if op == OP_PING:
                    with send_lock:
                        _send_ws_frame(conn, OP_PONG, payload)
                    continue
                if op != OP_TEXT:
                    continue
                msg = json.loads(payload.decode("utf-8"))
                self.received_messages.append(msg)
                mtype = msg.get("type")
                params = msg.get("params") or {}
                if mtype == "connectionproperties":
                    if "output_rate" in params:
                        state["output_rate"] = int(params["output_rate"])
                    if "hd_output_rate" in params:
                        state["hd_output_rate"] = int(params["hd_output_rate"])
                elif mtype == "dspcontrol":
                    if msg.get("action") == "start":
                        dsp_started.set()
                    if "mod" in params:
                        state["mod"] = str(params["mod"])
                    if "secondary_mod" in params:
                        sm = params["secondary_mod"]
                        state["secondary_mod"] = str(sm) if sm else ""
                elif mtype == "selectprofile":
                    target = str(params.get("profile", ""))
                    key_ok = (not self.magic_key) or (params.get("key") == self.magic_key)
                    if target in self.locked_profiles and not key_ok:
                        self._send_json(conn, send_lock, {"type": "log_message", "value": "This profile is locked, keeping current profile."})
                    elif target in self.profiles:
                        state["profile_id"] = target
                        state["mod"] = self.profiles[target]["start_mod"]
                        self._send_profile_config(conn, send_lock, target)
                elif mtype == "setfrequency":
                    key_ok = (not self.magic_key) or (params.get("key") == self.magic_key)
                    if self.allow_center_freq_changes and key_ok and "frequency" in params:
                        freq = int(params["frequency"])
                        self.profiles[state["profile_id"]]["center_freq"] = freq
                        self._send_profile_config(conn, send_lock, state["profile_id"])
        finally:
            client_done.set()
            try:
                conn.close()
            except OSError:
                pass

# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenWebRX+ WebSocket wire protocol encoder/decoder.

Matches `luarvique/openwebrx` (`owrx/connection.py`, `owrx/dsp.py`,
`htdocs/openwebrx.js`, `htdocs/lib/AudioEngine.js`, `htdocs/lib/MetaPanel.js`).
See `docs/protocol/OWRX_PROTOCOL.md` for the full specification.
"""

from __future__ import annotations

import base64
import json
import math
import struct
import time
from typing import Any, Iterable

import numpy as np

from . import meshcore
from .state import DvMetadata, HdImage, PacketMessage

MAX_HD_IMAGE_BASE64 = 1_000_000

# Binary frame 1-byte stream type prefixes (owrx/connection.py)
BIN_WATERFALL = 0x01
BIN_AUDIO = 0x02
BIN_SECONDARY_FFT = 0x03
BIN_HD_AUDIO = 0x04
BIN_HD_STEREO = 0x06

# Number of leading int16 samples dropped after ADPCM-decoding FFT frames
COMPRESS_FFT_PAD_N = 10

# Sync block length in AudioEngine.js: syncCounter = 1000; syncCounter-- === 0
# -> 1001 bytes (mono) or 1001 byte-pairs (stereo) per SYNC block.
ADPCM_SYNC_WORD = b"SYNC"
ADPCM_SYNC_BYTES = 1001

IMA_INDEX_TABLE = (
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
)

IMA_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
    19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
    130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
    337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
    5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


class _AdpcmChannel:
    __slots__ = ("step_index", "predictor", "step")

    def __init__(self) -> None:
        self.step_index = 0
        self.predictor = 0
        self.step = 0

    def reset(self) -> None:
        self.step_index = 0
        self.predictor = 0
        self.step = 0


class ImaAdpcmCodec:
    """IMA-ADPCM decoder matching OpenWebRX+ `AudioEngine.js` bit-for-bit."""

    def __init__(self) -> None:
        self.ch1 = _AdpcmChannel()
        self.ch2 = _AdpcmChannel()
        self._synchronized = 0
        self._sync_counter = 0
        self._phase = 0
        self._sync_buf = bytearray(8)
        self._sync_buf_idx = 0

    def reset(self) -> None:
        self.ch1.reset()
        self.ch2.reset()
        self._synchronized = 0
        self._sync_counter = 0
        self._phase = 0
        self._sync_buf_idx = 0

    @staticmethod
    def _decode_nibble(nibble: int, ch: _AdpcmChannel) -> int:
        idx = ch.step_index + IMA_INDEX_TABLE[nibble]
        if idx < 0:
            idx = 0
        elif idx > 88:
            idx = 88
        ch.step_index = idx

        step = ch.step
        diff = step >> 3
        if nibble & 1:
            diff += step >> 2
        if nibble & 2:
            diff += step >> 1
        if nibble & 4:
            diff += step
        if nibble & 8:
            diff = -diff

        pred = ch.predictor + diff
        if pred < -32768:
            pred = -32768
        elif pred > 32767:
            pred = 32767
        ch.predictor = pred
        ch.step = IMA_STEP_TABLE[idx]
        return pred

    def decode(self, data: bytes | bytearray | memoryview) -> np.ndarray:
        """Decode raw (unsynced) IMA-ADPCM bytes (used for FFT waterfall frames)."""
        n = len(data)
        out = np.empty(n * 2, dtype=np.int16)
        ch = self.ch1
        decode_nibble = self._decode_nibble
        oi = 0
        for b in data:
            out[oi] = decode_nibble(b & 0x0F, ch)
            out[oi + 1] = decode_nibble((b >> 4) & 0x0F, ch)
            oi += 2
        return out

    def decode_with_sync(self, data: bytes | bytearray | memoryview) -> np.ndarray:
        """Decode mono framed IMA-ADPCM audio with 'SYNC' headers."""
        out = np.empty(len(data) * 2, dtype=np.int16)
        oi = 0
        ch = self.ch1
        decode_nibble = self._decode_nibble
        sync_word = ADPCM_SYNC_WORD

        for b in data:
            if self._phase == 0:
                if b == sync_word[self._synchronized]:
                    self._synchronized += 1
                    if self._synchronized == 4:
                        self._sync_buf_idx = 0
                        self._phase = 1
                else:
                    self._synchronized = 1 if b == sync_word[0] else 0
            elif self._phase == 1:
                self._sync_buf[self._sync_buf_idx] = b
                self._sync_buf_idx += 1
                if self._sync_buf_idx == 4:
                    step_idx, pred = struct.unpack_from("<hh", self._sync_buf, 0)
                    ch.step_index = max(0, min(88, step_idx))
                    ch.predictor = pred
                    self._sync_counter = ADPCM_SYNC_BYTES - 1
                    self._phase = 2
            else:
                out[oi] = decode_nibble(b & 0x0F, ch)
                out[oi + 1] = decode_nibble((b >> 4) & 0x0F, ch)
                oi += 2
                if self._sync_counter == 0:
                    self._synchronized = 0
                    self._phase = 0
                else:
                    self._sync_counter -= 1

        return out[:oi]

    def decode_stereo_with_sync(
        self, data: bytes | bytearray | memoryview
    ) -> tuple[np.ndarray, np.ndarray]:
        """Decode stereo framed IMA-ADPCM audio (0x06) with 'SYNC' headers."""
        n = len(data)
        out_l = np.empty(n * 2, dtype=np.int16)
        out_r = np.empty(n * 2, dtype=np.int16)
        oi = 0
        ch1 = self.ch1
        ch2 = self.ch2
        decode_nibble = self._decode_nibble
        sync_word = ADPCM_SYNC_WORD
        idx = 0

        while idx < n:
            b = data[idx]
            if self._phase == 0:
                if b == sync_word[self._synchronized]:
                    self._synchronized += 1
                    if self._synchronized == 4:
                        self._sync_buf_idx = 0
                        self._phase = 1
                else:
                    self._synchronized = 1 if b == sync_word[0] else 0
                idx += 1
            elif self._phase == 1:
                self._sync_buf[self._sync_buf_idx] = b
                self._sync_buf_idx += 1
                idx += 1
                if self._sync_buf_idx == 8:
                    s1, p1, s2, p2 = struct.unpack_from("<hhhh", self._sync_buf, 0)
                    ch1.step_index = max(0, min(88, s1))
                    ch1.predictor = p1
                    ch2.step_index = max(0, min(88, s2))
                    ch2.predictor = p2
                    self._sync_counter = ADPCM_SYNC_BYTES - 1
                    self._phase = 2
            else:
                if idx + 1 >= n:
                    break
                b_l = data[idx]
                b_r = data[idx + 1]
                idx += 2
                out_l[oi] = decode_nibble(b_l & 0x0F, ch1)
                out_l[oi + 1] = decode_nibble((b_l >> 4) & 0x0F, ch1)
                out_r[oi] = decode_nibble(b_r & 0x0F, ch2)
                out_r[oi + 1] = decode_nibble((b_r >> 4) & 0x0F, ch2)
                oi += 2
                if self._sync_counter == 0:
                    self._synchronized = 0
                    self._phase = 0
                else:
                    self._sync_counter -= 1

        return out_l[:oi], out_r[:oi]


def decode_fft_frame(
    payload: bytes | bytearray | memoryview,
    compression: str,
    codec: ImaAdpcmCodec | None = None,
) -> np.ndarray:
    """Decode a 0x01 or 0x03 binary waterfall payload into float32 dB bins."""
    if compression == "adpcm":
        c = codec or ImaAdpcmCodec()
        c.reset()
        i16 = c.decode(payload)
        if len(i16) <= COMPRESS_FFT_PAD_N:
            return np.empty(0, dtype=np.float32)
        return i16[COMPRESS_FFT_PAD_N:].astype(np.float32) / 100.0
    # Uncompressed little-endian float32
    n_floats = len(payload) // 4
    if n_floats == 0:
        return np.empty(0, dtype=np.float32)
    return np.frombuffer(payload[: n_floats * 4], dtype="<f4").copy()


def decode_audio_frame(
    payload: bytes | bytearray | memoryview,
    compression: str,
    codec: ImaAdpcmCodec,
    stereo: bool = False,
) -> np.ndarray:
    """Decode a 0x02/0x04/0x06 audio payload into mono int16 samples.

    Stereo streams (0x06, e.g. BCFM) are downmixed to mono int16 for the
    mono playback/recording pipeline.
    """
    if compression == "adpcm":
        if stereo:
            left, right = codec.decode_stereo_with_sync(payload)
            if len(left) == 0:
                return np.empty(0, dtype=np.int16)
            return ((left.astype(np.int32) + right.astype(np.int32)) // 2).astype(np.int16)
        return codec.decode_with_sync(payload)

    n_samples = len(payload) // 2
    if n_samples == 0:
        return np.empty(0, dtype=np.int16)
    pcm = np.frombuffer(payload[: n_samples * 2], dtype="<i2")
    if stereo:
        pairs = n_samples // 2
        if pairs == 0:
            return np.empty(0, dtype=np.int16)
        stereo_pcm = pcm[: pairs * 2].reshape(pairs, 2)
        return ((stereo_pcm[:, 0].astype(np.int32) + stereo_pcm[:, 1].astype(np.int32)) // 2).astype(np.int16)
    return pcm.copy()


def smeter_to_db(linear_value: float) -> float:
    """Convert OpenWebRX+ linear S-meter power value to dB."""
    if not isinstance(linear_value, (int, float)) or not math.isfinite(linear_value) or linear_value <= 0.0:
        return -150.0
    return 10.0 * math.log10(linear_value)


# ---------------------------------------------------------------------------
# Client -> Server message builders
# ---------------------------------------------------------------------------

def handshake_message(client_name: str = "owrxremote") -> str:
    clean = "".join(ch for ch in client_name if ch.isalnum() or ch in "._-") or "owrxremote"
    return f"SERVER DE CLIENT client={clean} type=receiver"


def connection_properties_message(output_rate: int = 12000, hd_output_rate: int = 48000) -> str:
    return json.dumps({
        "type": "connectionproperties",
        "params": {
            "output_rate": int(output_rate),
            "hd_output_rate": int(hd_output_rate),
        },
    })


def dsp_start_message() -> str:
    return json.dumps({"type": "dspcontrol", "action": "start"})


def dsp_control_message(**params: Any) -> str:
    """None is sent as null: the raw decoders need that for `low_cut` and `high_cut`."""
    return json.dumps({"type": "dspcontrol", "params": params})


def select_profile_message(profile_id: str, magic_key: str = "") -> str:
    params: dict[str, Any] = {"profile": profile_id}
    if magic_key:
        params["key"] = magic_key
    return json.dumps({"type": "selectprofile", "params": params})


def set_frequency_message(freq_hz: int, magic_key: str = "") -> str:
    params: dict[str, Any] = {"frequency": int(freq_hz)}
    if magic_key:
        params["key"] = magic_key
    return json.dumps({"type": "setfrequency", "params": params})


# ---------------------------------------------------------------------------
# Server -> Client message parsers
# ---------------------------------------------------------------------------

def parse_handshake_reply(text: str) -> dict[str, str] | None:
    """Parse 'CLIENT DE SERVER server=openwebrx version=...' -> dict or None."""
    if not text.startswith("CLIENT DE SERVER"):
        return None
    parts = text[16:].strip().split()
    out: dict[str, str] = {}
    for item in parts:
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
    return out


def parse_dv_metadata(data: dict[str, Any]) -> DvMetadata | None:
    """Normalize an OpenWebRX+ `metadata` payload for DMR/YSF/DSTAR/M17/HDR/RDS."""
    if not isinstance(data, dict):
        return None
    proto = str(data.get("protocol") or data.get("mode") or "").upper()
    if not proto:
        return None

    if proto == "HDR":
        if data.get("image") is not None:
            return None                   # Logos and artwork come separately, without the text
        station = str(data.get("station") or "")
        artist = str(data.get("artist") or "")
        title = str(data.get("title") or "")
        msg = str(data.get("alert") or data.get("message") or data.get("slogan") or "")
        genre = str(data.get("genre") or "")
        program = int(data["program"]) if isinstance(data.get("program"), int) else None
        return DvMetadata(
            protocol="HDR",
            active=bool(station or title or artist or msg),
            slot=program,
            source=station,
            target=artist,
            alias=title or msg,
            mode=genre,
            raw=dict(data),
        )

    lat = float(data["lat"]) if isinstance(data.get("lat"), (int, float)) else None
    lon = float(data["lon"]) if isinstance(data.get("lon"), (int, float)) else None

    if proto == "DMR":
        sync = str(data.get("sync", ""))
        active = sync == "voice"
        additional = data.get("additional") if isinstance(data.get("additional"), dict) else {}
        source = str(additional.get("callsign") or data.get("talkeralias") or data.get("source") or "")
        alias = str(additional.get("fname") or data.get("talkeralias") or "")
        slot = int(data["slot"]) if isinstance(data.get("slot"), int) else None
        return DvMetadata(
            protocol="DMR",
            active=active,
            slot=slot,
            source=source,
            target=str(data.get("target") or ""),
            alias=alias,
            mode=str(data.get("type") or ""),
            lat=lat,
            lon=lon,
            raw=dict(data),
        )

    if proto == "YSF":
        mode = str(data.get("mode") or "")
        active = bool(mode) and "data" not in mode.lower()
        return DvMetadata(
            protocol="YSF",
            active=active,
            source=str(data.get("source") or ""),
            target=str(data.get("down") or data.get("up") or ""),
            mode=mode,
            lat=lat,
            lon=lon,
            raw=dict(data),
        )

    if proto == "DSTAR":
        active = str(data.get("sync") or "") == "voice"
        return DvMetadata(
            protocol="DSTAR",
            active=active,
            source=str(data.get("ourcall") or ""),
            target=str(data.get("yourcall") or data.get("destination") or ""),
            alias=str(data.get("message") or ""),
            lat=lat,
            lon=lon,
            raw=dict(data),
        )

    if proto == "M17":
        active = str(data.get("sync") or "") == "voice"
        return DvMetadata(
            protocol="M17",
            active=active,
            source=str(data.get("source") or ""),
            target=str(data.get("destination") or ""),
            raw=dict(data),
        )

    return DvMetadata(protocol=proto, active=True, raw=dict(data))


def parse_hd_image(data: dict[str, Any]) -> HdImage | None:
    """Station logos have file names like 'SLKCYY$$010001.jpg'."""
    encoded = data.get("data")
    if data.get("mode") != "HDR" or data.get("image") is None:
        return None
    if not isinstance(encoded, str) or len(encoded) > MAX_HD_IMAGE_BASE64:
        return None
    image = _decode_base64(encoded)
    if not image:
        return None
    freq, program = _number(data.get("frequency")), _number(data.get("program"))
    return HdImage(
        data=image,
        is_logo=str(data.get("file") or "").startswith("SL"),
        freq_hz=int(freq) if freq is not None else None,
        program=int(program) if program is not None else None,
    )


def _decode_base64(text: Any) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (TypeError, ValueError):
        return b""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _str(value: Any) -> str:
    return str(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _timestamp_utc(msg: dict[str, Any]) -> str:
    stamp = _number(msg.get("timestamp"))
    if stamp is not None and stamp > 0:
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp / 1000.0 if stamp > 1e11 else stamp))
        except (OverflowError, OSError, ValueError):
            pass
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _weather(msg: dict[str, Any]) -> str:
    wx = msg.get("weather")
    if not isinstance(wx, dict):
        return ""
    bits = [
        fmt.format(value)
        for key, fmt in (("temperature", "{:.1f}°C"), ("humidity", "{:.0f}%"), ("barometricpressure", "{:.1f} hPa"))
        if (value := _number(wx.get(key))) is not None
    ]
    return "WX: " + " ".join(bits) if bits else ""


def _parse_aircraft(data: dict[str, Any], mode: str, freq_hz: int) -> PacketMessage | None:
    """Leaves out acknowledgements and other link traffic, which carry neither
    text nor a position and would fill the log within minutes."""
    text = _str(data.get("message")).replace("\r\n", "\n").strip()
    lat, lon = _number(data.get("lat")), _number(data.get("lon"))
    if not text and (lat is None or lon is None):
        return None
    return PacketMessage(
        timestamp_utc=_timestamp_utc(data),
        freq_hz=freq_hz,
        mode=mode,
        source=_str(data.get("aircraft")) or _str(data.get("icao")),
        lat=lat,
        lon=lon,
        comment=text,
        raw=dict(data),
        flight=_str(data.get("flight")),
        kind=_str(data.get("type")),
    )


def _parse_meshtastic(data: dict[str, Any], freq_hz: int) -> PacketMessage | None:
    """Fields from OpenWebRX+ `owrx/meshtastic.py`. Without a 'type', the packet
    uses a private key; its header still says who sent it."""
    def node(key: str, *names: str) -> str:
        for name in names:
            if _str(data.get(name)):
                return _str(data[name])
        number = _number(data.get(key))
        return f"!{int(number):08x}" if number is not None and 0 <= number < 0xFFFF_FFFF else ""

    source = node("src", "longName", "nickName")
    if not source:
        return None
    kind = _str(data.get("type"))
    parts = [_str(data.get("message"))]
    if kind.startswith("NODEINFO"):
        parts.append(_str(data.get("device")))
    if kind.startswith("POSITION") and (altitude := _number(data.get("altitude"))) is not None:
        parts.append(f"Altitude {altitude:.0f} m")
    if (volts := _number(data.get("battery"))) is not None:
        parts.append(f"Battery {volts:.2f} V")
    if (use := _number(data.get("channelUse"))) is not None:
        parts.append(f"Channel use {use:.0f}%")
    parts.append(_weather(data))
    return PacketMessage(
        timestamp_utc=_timestamp_utc(data),
        freq_hz=freq_hz,
        mode="Meshtastic",
        source=source,
        destination=node("dst", "dstLongName", "dstNickName"),
        path=_str(data.get("comment")),
        lat=_number(data.get("lat")),
        lon=_number(data.get("lon")),
        comment=" | ".join(p for p in parts if p),
        raw=dict(data),
        # "TEXT_MESSAGE_APP" -> "Text message"
        kind=kind.replace("_APP", "").replace("_", " ").capitalize() or "Encrypted",
    )


def parse_packet_message(
    data: dict[str, Any],
    freq_hz: int = 0,
    mesh_channels: Iterable[meshcore.MeshChannel] = (),
) -> PacketMessage | None:
    """Normalize an OpenWebRX+ `secondary_demod` payload from any of the message decoders."""
    if not isinstance(data, dict):
        return None
    mode = str(data.get("mode") or "").upper()
    freq_hz = int(_number(data.get("freq")) or freq_hz)
    if mode in ("ACARS", "VDL2"):
        return _parse_aircraft(data, mode, freq_hz)
    if mode == "MESHTASTIC":
        return _parse_meshtastic(data, freq_hz)
    if mode == "LORA":
        # Without a good checksum, it's mostly noise.
        if data.get("crc") != 1:
            return None
        fields = meshcore.parse(_decode_base64(data.get("payload")), mesh_channels)
        if fields is None:
            return None
        return PacketMessage(
            timestamp_utc=_timestamp_utc(data), freq_hz=freq_hz, mode="MeshCore", raw=dict(data), **fields
        )
    if mode not in ("APRS", "AIS", "SONDE", "PACKET"):
        return None

    msg = data
    if msg.get("type") == "thirdparty" and isinstance(msg.get("forwarded"), dict):
        msg = msg["forwarded"]

    if msg.get("type") == "nmea":
        return None

    source = str(msg.get("source") or "")
    if msg.get("type") == "item" and msg.get("item"):
        source = str(msg["item"])
    elif msg.get("type") == "object" and msg.get("object"):
        source = str(msg["object"])

    path_val = msg.get("path")
    if isinstance(path_val, list):
        path_str = ",".join(str(p) for p in path_val)
    else:
        path_str = str(path_val or "")

    lat = float(msg["lat"]) if isinstance(msg.get("lat"), (int, float)) else None
    lon = float(msg["lon"]) if isinstance(msg.get("lon"), (int, float)) else None

    parts: list[str] = []
    if msg.get("comment"):
        parts.append(str(msg["comment"]))
    if msg.get("message"):
        addressee = f"@{msg['addressee']}: " if msg.get("addressee") else ""
        parts.append(f"{addressee}{msg['message']}")
    if msg.get("status"):
        parts.append(str(msg["status"]))
    if weather := _weather(msg):
        parts.append(weather)

    return PacketMessage(
        timestamp_utc=_timestamp_utc(msg),
        freq_hz=freq_hz,
        mode=mode,
        source=source,
        destination=str(msg.get("destination") or ""),
        path=path_str,
        lat=lat,
        lon=lon,
        comment=" | ".join(parts),
        raw=dict(data),
    )

# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared radio, profile, mode, and digital-voice state models.

Units:
- Frequencies and passband edges are always in Hz.
- S-meter and squelch levels are in dB (OpenWebRX+ convention).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
from typing import Any


# Canonical UI/API mode name -> OpenWebRX+ modulation ID.
ANALOG_MODES: dict[str, str] = {
    "AM": "am",
    "SAM": "sam",
    "LSB": "lsb",
    "USB": "usb",
    "CW": "cw",
    "NFM": "nfm",
    "WFM": "wfm",
    "BCFM": "bcfm",
    "HDR": "hdr",
}

# Digital voice modes decoded server-side by OpenWebRX+ (enabled dynamically
# when advertised by the connected server's `modes` message).
DIGITAL_VOICE_MODES: dict[str, str] = {
    "DMR": "dmr",
    "YSF": "ysf",
    "DSTAR": "dstar",
    "M17": "m17",
}

ALL_MODES: dict[str, str] = {**ANALOG_MODES, **DIGITAL_VOICE_MODES}
OWRX_TO_CANONICAL: dict[str, str] = {v: k for k, v in ALL_MODES.items()}

# Aliases accepted from Hamlib rigctld, API callers, or users.
MODE_ALIASES: dict[str, str] = {
    "FM": "NFM",
    "FMN": "NFM",
    "NNFM": "NFM",
    "AMN": "AM",
    "AMW": "AM",
    "AMS": "SAM",
    "PKTUSB": "USB",
    "PKTLSB": "LSB",
    "USBD": "USB",
    "LSBD": "LSB",
    "PKTAM": "AM",
    "PKTFM": "NFM",
    "CWR": "CW",
    "D-STAR": "DSTAR",
    "C4FM": "YSF",
    "HD": "HDR",
    "HDRADIO": "HDR",
    "HD RADIO": "HDR",
    "NRSC5": "HDR",
}

# Default (low_cut, high_cut) in Hz matching luarvique/openwebrx owrx/modes.py.
DEFAULT_BANDPASS: dict[str, tuple[int, int]] = {
    "AM": (-4000, 4000),
    "SAM": (-4000, 4000),
    "LSB": (-2750, -150),
    "USB": (150, 2750),
    "CW": (700, 900),
    "NFM": (-4000, 4000),
    "WFM": (-75000, 75000),
    "BCFM": (-75000, 75000),
    "HDR": (-200000, 200000),
    "DMR": (-6250, 6250),
    "YSF": (-6250, 6250),
    "DSTAR": (-3250, 3250),
    "M17": (-6250, 6250),
}

HD_AUDIO_MODES: frozenset[str] = frozenset({"WFM", "BCFM", "HDR"})
STEREO_AUDIO_MODES: frozenset[str] = frozenset({"BCFM", "HDR"})
SQUELCH_DISABLED_DB: float = -150.0

# SDRPlay RSP devices span ~1 kHz to 2 GHz.
MIN_FREQ_HZ: int = 1_000
DEFAULT_MAX_FREQ_HZ: int = 2_000_000_000

MIN_PASSBAND_HZ: int = 50
MAX_PASSBAND_HZ: int = 200_000


def normalize_mode(name: str | None, allow_dv: bool = True) -> str | None:
    """Return canonical mode name (e.g. 'USB', 'NFM', 'CW', 'DMR') or None."""
    if not name or not isinstance(name, str):
        return None
    m = name.strip().upper()
    m = MODE_ALIASES.get(m, m)
    if m in ANALOG_MODES:
        return m
    if allow_dv and m in DIGITAL_VOICE_MODES:
        return m
    return None


def mode_to_owrx(mode: str) -> str:
    """Convert canonical mode name (or alias) to OpenWebRX+ modulation ID."""
    canon = normalize_mode(mode, allow_dv=True)
    if canon is None:
        raise ValueError(f"unsupported mode: {mode!r}")
    return ALL_MODES[canon]


def default_bandpass(mode: str) -> tuple[int, int]:
    """Return default (low_cut, high_cut) Hz for a canonical mode."""
    canon = normalize_mode(mode, allow_dv=True)
    if canon is None:
        raise ValueError(f"unsupported mode: {mode!r}")
    return DEFAULT_BANDPASS[canon]


def passband_edges_from_width(mode: str, width_hz: int | None) -> tuple[int, int]:
    """Compute (low_cut, high_cut) from a single passband width (for rigctld/UI)."""
    canon = normalize_mode(mode, allow_dv=True)
    if canon is None:
        raise ValueError(f"unsupported mode: {mode!r}")
    if width_hz is None or width_hz <= 0:
        return DEFAULT_BANDPASS[canon]
    w = int(max(MIN_PASSBAND_HZ, min(MAX_PASSBAND_HZ, width_hz)))
    if canon == "USB":
        return (150, 150 + w)
    if canon == "LSB":
        return (-(150 + w), -150)
    if canon == "CW":
        center = 800
        half = max(25, w // 2)
        return (max(50, center - half), center + half)
    half = w // 2
    return (-half, half)


def is_digital_voice(mode: str | None) -> bool:
    canon = normalize_mode(mode, allow_dv=True)
    return canon in DIGITAL_VOICE_MODES if canon else False


@dataclass(frozen=True)
class ModeSpec:
    """Demodulator mode descriptor advertised by the server (or built-in)."""

    modulation: str                       # OpenWebRX+ ID, e.g. 'usb', 'dmr'
    name: str                             # Display label, e.g. 'USB', 'DMR'
    category: str = "analog"              # 'analog' | 'digital_voice' | 'digimode'
    low_cut: int | None = None
    high_cut: int | None = None
    squelch: bool = True
    if_rate: int | None = None
    requirements: tuple[str, ...] = ()

    @property
    def canonical(self) -> str | None:
        return OWRX_TO_CANONICAL.get(self.modulation.lower())

    @classmethod
    def from_owrx_dict(cls, d: dict[str, Any]) -> "ModeSpec":
        mod = str(d.get("modulation", "")).lower()
        name = str(d.get("name", mod.upper()))
        bp = d.get("bandpass") or {}
        low = int(bp["low_cut"]) if "low_cut" in bp and bp["low_cut"] is not None else None
        high = int(bp["high_cut"]) if "high_cut" in bp and bp["high_cut"] is not None else None
        raw_type = str(d.get("type", "analog"))
        if mod in OWRX_TO_CANONICAL and OWRX_TO_CANONICAL[mod] in DIGITAL_VOICE_MODES:
            category = "digital_voice"
        elif raw_type == "digimode":
            category = "digimode"
        else:
            category = "analog"
        reqs = tuple(str(r) for r in (d.get("requirements") or ()))
        if_rate = int(d["ifRate"]) if d.get("ifRate") is not None else None
        return cls(
            modulation=mod,
            name=name,
            category=category,
            low_cut=low,
            high_cut=high,
            squelch=bool(d.get("squelch", True)),
            if_rate=if_rate,
            requirements=reqs,
        )


@dataclass(frozen=True)
class ProfileInfo:
    """An SDR profile advertised by OpenWebRX+ (`<sdr_id>|<profile_id>`)."""

    id: str                               # Full ID, e.g. 'sdrplay|2m'
    name: str
    center_freq: int | None = None        # Populated once observed or known
    samp_rate: int | None = None

    @property
    def sdr_id(self) -> str:
        return self.id.split("|", 1)[0] if "|" in self.id else self.id

    @property
    def profile_id(self) -> str:
        return self.id.split("|", 1)[1] if "|" in self.id else ""

    @property
    def min_freq(self) -> int | None:
        if self.center_freq is None or self.samp_rate is None:
            return None
        return int(self.center_freq - self.samp_rate // 2)

    @property
    def max_freq(self) -> int | None:
        if self.center_freq is None or self.samp_rate is None:
            return None
        return int(self.center_freq + self.samp_rate // 2)

    def contains(self, freq_hz: int) -> bool:
        lo, hi = self.min_freq, self.max_freq
        if lo is None or hi is None:
            return False
        return lo <= freq_hz <= hi


@dataclass(frozen=True)
class Bookmark:
    name: str
    freq_hz: int
    modulation: str = ""
    source: str = ""


@dataclass(frozen=True)
class DvMetadata:
    """Normalized digital voice / RDS metadata emitted by OpenWebRX+."""

    protocol: str                         # 'DMR', 'YSF', 'DSTAR', 'M17', 'RDS'
    active: bool = False
    slot: int | None = None               # DMR timeslot index (0 -> TS1, 1 -> TS2)
    source: str = ""                      # Callsign or Radio ID
    target: str = ""                      # Talkgroup / destination / yourcall
    alias: str = ""                       # Talker alias / fname / message
    mode: str = ""                        # e.g. YSF mode or DMR 'group'/'direct'
    lat: float | None = None
    lon: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PacketMessage:
    """Normalized Packet/APRS message from OpenWebRX+ `secondary_demod`."""

    timestamp_utc: str
    freq_hz: int
    mode: str                             # e.g. 'APRS', 'AIS', 'SONDE'
    source: str = ""
    destination: str = ""
    path: str = ""
    lat: float | None = None
    lon: float | None = None
    comment: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "freq_hz": self.freq_hz,
            "mode": self.mode,
            "source": self.source,
            "destination": self.destination,
            "path": self.path,
            "lat": self.lat,
            "lon": self.lon,
            "comment": self.comment,
        }


@dataclass(frozen=True)
class TuneState:
    freq_hz: int = 7_074_000
    mode: str = "USB"
    low_cut: int = 150
    high_cut: int = 2750
    squelch_level: float = SQUELCH_DISABLED_DB
    profile_id: str = ""
    dmr_filter: int = 3                   # bit 0 = TS1, bit 1 = TS2 (3 = both)
    audio_service_id: int = 0             # HD Radio / DAB program selector (0 = HD1)
    secondary_mod: str = ""               # e.g. 'packet' for server-side APRS/Packet

    @property
    def passband(self) -> int:
        return max(0, int(self.high_cut - self.low_cut))

    def with_freq(self, hz: float) -> "TuneState":
        if not math.isfinite(hz) or hz < MIN_FREQ_HZ:
            raise ValueError(f"invalid frequency: {hz}")
        return replace(self, freq_hz=int(round(hz)))

    def with_mode(
        self,
        mode: str,
        low_cut: int | None = None,
        high_cut: int | None = None,
        passband: int | None = None,
    ) -> "TuneState":
        canon = normalize_mode(mode, allow_dv=True)
        if canon is None:
            raise ValueError(f"unsupported mode: {mode!r}")
        if low_cut is not None and high_cut is not None:
            lo, hi = int(low_cut), int(high_cut)
            if lo >= hi:
                raise ValueError("low_cut must be less than high_cut")
        elif passband is not None and passband > 0:
            lo, hi = passband_edges_from_width(canon, passband)
        elif canon != self.mode:
            lo, hi = DEFAULT_BANDPASS[canon]
        else:
            lo, hi = self.low_cut, self.high_cut
        return replace(self, mode=canon, low_cut=lo, high_cut=hi)

    def with_squelch(self, db: float) -> "TuneState":
        if not math.isfinite(db):
            raise ValueError("squelch must be finite")
        clamped = max(-150.0, min(0.0, float(db)))
        return replace(self, squelch_level=clamped)


@dataclass(frozen=True)
class ServerSpec:
    host: str
    port: int = 8073
    tls: bool = False
    magic_key: str = ""                   # Optional OpenWebRX+ profile/tuning key
    path: str = "/ws/"

    @staticmethod
    def parse(text: str, magic_key: str = "", tls: bool = False) -> "ServerSpec":
        if not isinstance(text, str):
            raise TypeError("server address must be a string")
        t = text.strip()
        for prefix in ("http://", "https://", "ws://", "wss://"):
            if t.lower().startswith(prefix):
                t = t[len(prefix):]
                tls = tls or prefix in ("https://", "wss://")
                break
        host_port, _, rest = t.partition("/")
        if not host_port:
            raise ValueError("empty server address")
        default_port = 443 if tls else 8073
        if host_port.startswith("["):
            host, _, p_rest = host_port[1:].partition("]")
            port = int(p_rest[1:]) if p_rest.startswith(":") else default_port
        elif host_port.count(":") == 1:
            host, p = host_port.split(":")
            port = int(p)
        else:
            host, port = host_port, default_port
        if not (0 < port < 65536):
            raise ValueError(f"bad port {port}")
        # Preserve custom base path if hosted behind a reverse proxy (e.g. /owrx/ws/)
        clean_rest = rest.split("#", 1)[0].split("?", 1)[0].strip("/")
        if not clean_rest:
            ws_path = "/ws/"
        elif clean_rest.endswith("ws"):
            ws_path = "/" + clean_rest + "/"
        else:
            ws_path = "/" + clean_rest + "/ws/"
        key = str(magic_key or "").replace("\r", "").replace("\n", "")
        return ServerSpec(host=host, port=port, tls=bool(tls), magic_key=key, path=ws_path)

    def label(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "https://" if self.tls else ""
        return f"{scheme}{host}:{self.port}"

    def ws_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "wss" if self.tls else "ws"
        return f"{scheme}://{host}:{self.port}{self.path}"

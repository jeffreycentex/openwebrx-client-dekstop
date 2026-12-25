# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared radio, profile, mode, and digital-voice state models.

Units:
- Frequencies and passband edges are always in Hz.
- S-meter and squelch levels are in dB (OpenWebRX+ convention).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
import math
import re
import time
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

@dataclass(frozen=True)
class Decoder:
    """A message decoder that runs on the receiver, on top of a mode."""

    label: str
    mode: str
    low_cut: int
    high_cut: int
    channels: tuple[int, ...]             # Common US channels, busiest first
    # Works on the raw signal: the server uses its "empty" mode, without audio
    # or a passband. The cuts then only show the channel's width.
    raw: bool = False


# OpenWebRX+ `secondary_mod` ID -> decoder. Needs from `owrx/modes.py`.
DECODERS: dict[str, Decoder] = {
    "packet": Decoder("APRS", "NFM", -6250, 6250, (144_390_000,)),
    "acars": Decoder("ACARS", "AM", -6000, 6000, (131_550_000, 130_025_000, 129_125_000, 130_425_000, 130_450_000)),
    "vdl2": Decoder("VDL2", "NFM", -12_500, 12_500, (136_650_000, 136_975_000, 136_700_000, 136_800_000)),
    # LongFast, the default.
    "meshtastic": Decoder("Meshtastic", "NFM", -125_000, 125_000, (906_875_000,), raw=True),
    "meshcore": Decoder("MeshCore", "NFM", -31_250, 31_250, (910_525_000,), raw=True),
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

    @property
    def span(self) -> tuple[int, int] | None:
        """The real range once visited, else one guessed from the name."""
        lo, hi = self.min_freq, self.max_freq
        if lo is not None and hi is not None:
            return (lo, hi)
        return estimate_span(self.name)


def estimate_span(name: str) -> tuple[int, int] | None:
    """Guess a profile's range from a name like 'Airband 128-133'."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)", name)
    if m:
        low, high = float(m[1]), float(m[2])
        if low < high < 1_000_000:
            # "AM Broadcast 530-1700" is in kHz, everything else in MHz.
            khz = "khz" in name.lower() or (
                re.search(r"\b(am|mw)\b", name.lower()) is not None and low >= 100 and high <= 1800
            )
            scale = 1e3 if khz else 1e6
            return (int(low * scale), int(high * scale))
    if "noaa" in name.lower():
        return (162_400_000, 162_550_000)
    m = re.search(r"(\d+(?:\.\d+)?)\s*MHz", name, re.IGNORECASE)
    if m and float(m[1]) < 100_000:
        mhz = float(m[1])
        return (int((mhz - 1) * 1e6), int((mhz + 1) * 1e6))
    return None


def contains_well(span: tuple[int, int], freq_hz: int) -> bool:
    """Inside, but not in the outer 5%, where receivers' filters fade signals."""
    margin = (span[1] - span[0]) // 20
    return span[0] + margin <= freq_hz <= span[1] - margin


@dataclass(frozen=True)
class Bookmark:
    name: str
    freq_hz: int
    modulation: str = ""
    source: str = ""

    @property
    def decoder(self) -> str:
        """The `secondary_mod` this bookmark starts, or ''."""
        mod = self.modulation.lower()
        return mod if mod in DECODERS else ""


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
    """Normalized decoder message from OpenWebRX+ `secondary_demod`."""

    timestamp_utc: str
    freq_hz: int
    mode: str                             # 'APRS', 'AIS', 'SONDE', 'ACARS', 'VDL2', 'Meshtastic', 'MeshCore'
    source: str = ""                      # Callsign, node, or an aircraft's tail number
    destination: str = ""
    path: str = ""
    lat: float | None = None
    lon: float | None = None
    comment: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    flight: str = ""                      # ACARS and VDL2 only
    kind: str = ""                        # Message type; not for APRS

    def is_repeat(self, other: "PacketMessage") -> bool:
        """Mesh nodes repeat each other's packets, so one arrives by several routes."""
        def seconds(stamp: str) -> int:
            return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))

        return (
            bool(self.source)
            and all(getattr(self, f) == getattr(other, f) for f in ("mode", "kind", "source", "comment", "destination"))
            and abs(seconds(self.timestamp_utc) - seconds(other.timestamp_utc)) < 60
        )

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
            "flight": self.flight,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class HdImage:
    """A picture sent over HD Radio: the station's logo or the song's art."""

    data: bytes
    is_logo: bool = False
    freq_hz: int | None = None
    program: int | None = None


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
    secondary_mod: str = ""               # Message decoder: a DECODERS key, or ''

    @property
    def passband(self) -> int:
        return max(0, int(self.high_cut - self.low_cut))

    @property
    def is_raw(self) -> bool:
        d = DECODERS.get(self.secondary_mod)
        return d is not None and d.raw

    def with_decoder(self, decoder: str) -> "TuneState":
        """Switch the message decoder, along with the mode and passband it needs.
        Turning one off restores the mode's own passband."""
        if decoder == self.secondary_mod:
            return self
        d = DECODERS.get(decoder)
        if d is not None:
            return replace(self, secondary_mod=decoder, mode=d.mode, low_cut=d.low_cut, high_cut=d.high_cut)
        if self.secondary_mod in DECODERS:
            lo, hi = DEFAULT_BANDPASS[self.mode]
            return replace(self, secondary_mod=decoder, low_cut=lo, high_cut=hi)
        return replace(self, secondary_mod=decoder)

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

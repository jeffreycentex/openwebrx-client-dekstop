# SPDX-License-Identifier: GPL-3.0-or-later
"""Digital Voice state tracker & deduplicated transmission log (DMR, YSF, D-Star, M17).

OpenWebRX+ emits frequent `metadata` frames during a digital voice transmission.
DvTracker keeps:
- Current live state (including independent TS1 and TS2 slots for DMR)
- A deduplicated transmission history (one entry per over / talkgroup change)
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from .state import DvMetadata, HdImage


@dataclass(frozen=True)
class DvLogEntry:
    timestamp_utc: str
    freq_hz: int
    protocol: str
    slot: int | None
    source: str
    target: str
    alias: str
    mode: str
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_utc": self.timestamp_utc,
            "freq_hz": self.freq_hz,
            "protocol": self.protocol,
            "slot": self.slot,
            "source": self.source,
            "target": self.target,
            "alias": self.alias,
            "mode": self.mode,
        }


class HdArtTracker:
    """Picks the picture to show on HD Radio: the song's art, or else the station's logo."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._reset()

    def _reset(self) -> None:
        self._logo: HdImage | None = None
        self._art: HdImage | None = None
        self._next_art: HdImage | None = None
        self._art_time = 0.0
        self._song: tuple[str, str] | None = None

    @property
    def image(self) -> HdImage | None:
        with self._lock:
            return self._art or self._logo

    def clear(self) -> None:
        with self._lock:
            self._reset()

    def add(self, image: HdImage) -> None:
        with self._lock:
            if image.is_logo:
                self._logo = image
            elif self._art is not None and self._art != image:
                # Stations seem to send the next song's art during this one.
                self._next_art = image
            else:
                self._art = image
                self._art_time = self._clock()

    def song(self, title: str, artist: str) -> None:
        """Art belongs to one song, but may arrive just ahead of the new title."""
        with self._lock:
            song = (title, artist)
            if self._song is not None and self._song != song:
                if self._next_art is not None or self._clock() - self._art_time > 15:
                    self._art = self._next_art
                self._next_art = None
            self._song = song


class DvTracker:
    """Thread-safe tracker for live DV slots and recent QSO history."""

    def __init__(self, max_entries: int = 200) -> None:
        self._lock = threading.Lock()
        self._latest: DvMetadata | None = None
        self._dmr_slots: dict[int, DvMetadata] = {}
        self._entries: deque[DvLogEntry] = deque(maxlen=max_entries)
        self._seq: int = 0
        # (protocol, slot) -> (source, target, active) for deduplication
        self._last_key: dict[tuple[str, int | None], tuple[str, str]] = {}

    def clear_live(self) -> None:
        with self._lock:
            self._latest = None
            self._dmr_slots.clear()
            self._last_key.clear()

    def clear_log(self) -> None:
        with self._lock:
            self._entries.clear()
            self._last_key.clear()

    def update(self, meta: DvMetadata, freq_hz: int) -> DvLogEntry | None:
        """Record a normalized DvMetadata frame; return a new DvLogEntry if a new transmission started."""
        new_entry: DvLogEntry | None = None
        with self._lock:
            self._latest = meta
            if meta.protocol == "DMR" and meta.slot in (0, 1):
                self._dmr_slots[meta.slot] = meta

            key = (meta.protocol, meta.slot if meta.protocol == "DMR" else None)
            if meta.active and (meta.source or meta.target):
                sig = (meta.source, meta.target)
                if self._last_key.get(key) != sig:
                    self._last_key[key] = sig
                    self._seq += 1
                    new_entry = DvLogEntry(
                        timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        freq_hz=int(freq_hz),
                        protocol=meta.protocol,
                        slot=meta.slot if meta.protocol == "DMR" else None,
                        source=meta.source,
                        target=meta.target,
                        alias=meta.alias,
                        mode=meta.mode,
                        seq=self._seq,
                    )
                    self._entries.appendleft(new_entry)
            else:
                # Idle frame resets deduplication so the next key-down logs a fresh entry
                self._last_key.pop(key, None)
        return new_entry

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            latest = self._latest
            slots = {
                str(s + 1): {
                    "active": m.active,
                    "source": m.source,
                    "target": m.target,
                    "alias": m.alias,
                    "mode": m.mode,
                }
                for s, m in sorted(self._dmr_slots.items())
            }
            return {
                "seq": self._seq,
                "latest": (
                    {
                        "protocol": latest.protocol,
                        "active": latest.active,
                        "slot": latest.slot,
                        "source": latest.source,
                        "target": latest.target,
                        "alias": latest.alias,
                        "mode": latest.mode,
                    }
                    if latest is not None
                    else None
                ),
                "dmr_slots": slots,
            }

    def log_entries(self) -> list[DvLogEntry]:
        with self._lock:
            return list(self._entries)

    def query_log(
        self,
        *,
        protocol: str | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            cur_seq = self._seq
            items = list(self._entries)
        oldest_seq = items[-1].seq if items else cur_seq
        truncated = bool(since is not None and items and since < oldest_seq - 1)
        if protocol:
            want = protocol.strip().upper().replace("-", "")
            items = [e for e in items if e.protocol.upper().replace("-", "") == want]
        if since is not None:
            items = [e for e in items if e.seq > since]
        if limit is not None and limit >= 0:
            items = items[:limit]
        return {
            "seq": cur_seq,
            "count": len(items),
            "truncated": truncated,
            "entries": [e.to_dict() for e in items],
        }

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
from typing import Any

from .state import DvMetadata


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "freq_hz": self.freq_hz,
            "protocol": self.protocol,
            "slot": self.slot,
            "source": self.source,
            "target": self.target,
            "alias": self.alias,
            "mode": self.mode,
        }


class DvTracker:
    """Thread-safe tracker for live DV slots and recent QSO history."""

    def __init__(self, max_entries: int = 200) -> None:
        self._lock = threading.Lock()
        self._latest: DvMetadata | None = None
        self._dmr_slots: dict[int, DvMetadata] = {}
        self._entries: deque[DvLogEntry] = deque(maxlen=max_entries)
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
                    new_entry = DvLogEntry(
                        timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        freq_hz=int(freq_hz),
                        protocol=meta.protocol,
                        slot=meta.slot if meta.protocol == "DMR" else None,
                        source=meta.source,
                        target=meta.target,
                        alias=meta.alias,
                        mode=meta.mode,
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

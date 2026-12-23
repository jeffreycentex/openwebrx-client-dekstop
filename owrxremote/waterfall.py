# SPDX-License-Identifier: GPL-3.0-or-later
"""Qt-free waterfall data model & peak-preserving renderer.

Fed directly by RadioController's single WebSocket (0x01 FFT frames).
"""

from __future__ import annotations

import collections
import threading

import numpy as np


def _build_colormap() -> np.ndarray:
    """256-entry RGB lookup table (dark navy -> cyan -> green -> yellow -> red -> white)."""
    stops = np.array([
        [0.00,   8,  12,  32],
        [0.20,  16,  48, 128],
        [0.42,  16, 156, 204],
        [0.62,  64, 212,  96],
        [0.80, 245, 220,  40],
        [0.93, 232,  60,  24],
        [1.00, 255, 255, 255],
    ], dtype=np.float32)
    xs = np.linspace(0.0, 1.0, 256, dtype=np.float32)
    lut = np.empty((256, 3), dtype=np.uint8)
    for c in range(3):
        lut[:, c] = np.clip(np.rint(np.interp(xs, stops[:, 0], stops[:, c + 1])), 0, 255).astype(np.uint8)
    return lut


COLORMAP_RGB = _build_colormap()


class WaterfallModel:
    """Thread-safe ring of FFT lines with zoom/pan and auto-leveling."""

    def __init__(self, max_lines: int = 240) -> None:
        self._lock = threading.Lock()
        self._max_lines = int(max_lines)
        self._lines: collections.deque[np.ndarray] = collections.deque(maxlen=self._max_lines)
        self._center_freq: int = 0
        self._samp_rate: int = 0
        self._zoom: float = 1.0
        self._view_center_hz: float = 0.0
        self._min_db: float = -100.0
        self._max_db: float = -25.0
        self._auto_levels: bool = True
        self._generation: int = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def span(self) -> tuple[float, float]:
        with self._lock:
            return self._visible_range_locked()

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._generation += 1

    def set_levels(self, min_db: float, max_db: float, auto: bool = False) -> None:
        with self._lock:
            self._auto_levels = bool(auto)
            if not auto and max_db > min_db:
                self._min_db = float(min_db)
                self._max_db = float(max_db)
            self._generation += 1

    def set_auto_levels(self, auto: bool) -> None:
        with self._lock:
            self._auto_levels = bool(auto)
            self._generation += 1

    def reset_view(self) -> None:
        with self._lock:
            self._zoom = 1.0
            self._view_center_hz = float(self._center_freq)
            self._generation += 1

    def zoom_by(self, factor: float, anchor_hz: float | None = None) -> None:
        with self._lock:
            if self._samp_rate <= 0:
                return
            old_lo, old_hi = self._visible_range_locked()
            old_bw = max(1.0, old_hi - old_lo)
            new_zoom = max(1.0, min(32.0, self._zoom * factor))
            new_bw = self._samp_rate / new_zoom
            if anchor_hz is not None and old_bw > 0:
                frac = (anchor_hz - old_lo) / old_bw
                new_lo = anchor_hz - frac * new_bw
                self._view_center_hz = new_lo + new_bw / 2.0
            self._zoom = new_zoom
            self._clamp_view_locked()
            self._generation += 1

    def pan_hz(self, delta_hz: float) -> None:
        with self._lock:
            if self._samp_rate <= 0:
                return
            self._view_center_hz += float(delta_hz)
            self._clamp_view_locked()
            self._generation += 1

    def push_line(self, bins_db: np.ndarray, center_freq: int, samp_rate: int) -> None:
        if bins_db.size == 0 or samp_rate <= 0:
            return
        with self._lock:
            if center_freq != self._center_freq or samp_rate != self._samp_rate:
                self._center_freq = int(center_freq)
                self._samp_rate = int(samp_rate)
                self._zoom = 1.0
                self._view_center_hz = float(center_freq)
                self._lines.clear()
            self._lines.appendleft(bins_db.astype(np.float32, copy=True))
            if self._auto_levels:
                lo_p = float(np.percentile(bins_db, 10))
                hi_p = float(np.percentile(bins_db, 99.5))
                target_min = lo_p - 5.0
                target_max = max(target_min + 25.0, hi_p + 10.0)
                self._min_db = 0.85 * self._min_db + 0.15 * target_min
                self._max_db = 0.85 * self._max_db + 0.15 * target_max
            self._generation += 1

    def _clamp_view_locked(self) -> None:
        half_full = self._samp_rate / 2.0
        half_vis = (self._samp_rate / self._zoom) / 2.0
        lo_bound = self._center_freq - half_full + half_vis
        hi_bound = self._center_freq + half_full - half_vis
        if lo_bound >= hi_bound:
            self._view_center_hz = float(self._center_freq)
        else:
            self._view_center_hz = max(lo_bound, min(hi_bound, self._view_center_hz))

    def _visible_range_locked(self) -> tuple[float, float]:
        if self._samp_rate <= 0:
            return (0.0, 0.0)
        half = (self._samp_rate / self._zoom) / 2.0
        return (self._view_center_hz - half, self._view_center_hz + half)

    def x_to_freq(self, x: float, width: int) -> float:
        lo, hi = self.span
        if width <= 1 or hi <= lo:
            return lo
        frac = max(0.0, min(1.0, x / float(width)))
        return lo + frac * (hi - lo)

    def freq_to_x(self, freq_hz: float, width: int) -> float:
        lo, hi = self.span
        if width <= 1 or hi <= lo:
            return -1.0
        return ((freq_hz - lo) / (hi - lo)) * float(width)

    def render_rgb(self, width: int, height: int) -> np.ndarray:
        """Render visible waterfall lines into a (height, width, 3) uint8 RGB array."""
        width = max(1, int(width))
        height = max(1, int(height))
        with self._lock:
            if not self._lines or self._samp_rate <= 0:
                return np.zeros((height, width, 3), dtype=np.uint8)
            lines = list(self._lines)[:height]
            cf = float(self._center_freq)
            sr = float(self._samp_rate)
            vis_lo, vis_hi = self._visible_range_locked()
            min_db = self._min_db
            max_db = max(min_db + 1.0, self._max_db)

        full_lo = cf - sr / 2.0
        n_bins = len(lines[0])
        i0 = max(0, int(np.floor((vis_lo - full_lo) / sr * n_bins)))
        i1 = min(n_bins, max(i0 + 1, int(np.ceil((vis_hi - full_lo) / sr * n_bins))))

        img = np.zeros((height, width, 3), dtype=np.uint8)
        span_bins = i1 - i0
        scale = 255.0 / (max_db - min_db)

        for row_idx, line in enumerate(lines):
            if len(line) != n_bins:
                continue
            seg = line[i0:i1]
            if span_bins > width:
                # Peak-preserving downsample so narrow CW/digital signals stay visible
                edges = np.linspace(0, span_bins, width + 1, dtype=np.int32)
                resampled = np.maximum.reduceat(seg, edges[:-1])
            elif span_bins < width:
                xp = np.linspace(0.0, 1.0, span_bins, dtype=np.float32)
                xq = np.linspace(0.0, 1.0, width, dtype=np.float32)
                resampled = np.interp(xq, xp, seg)
            else:
                resampled = seg
            idx = np.clip(((resampled - min_db) * scale), 0.0, 255.0).astype(np.uint8)
            img[row_idx] = COLORMAP_RGB[idx]
        return img

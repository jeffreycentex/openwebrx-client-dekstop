# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the Qt-free WaterfallModel and peak-preserving renderer."""

from __future__ import annotations

import unittest

import numpy as np

from owrxremote.waterfall import WaterfallModel


class WaterfallModelTests(unittest.TestCase):
    def test_push_zoom_pan_and_peak_preserving_render(self) -> None:
        m = WaterfallModel(max_lines=16)
        bins = np.full(1024, -90.0, dtype=np.float32)
        bins[512] = -20.0  # narrow strong carrier right at center
        m.set_levels(-100.0, -20.0, auto=False)
        m.push_line(bins, center_freq=146_000_000, samp_rate=4_000_000)

        self.assertEqual(m.span, (144_000_000.0, 148_000_000.0))
        self.assertAlmostEqual(m.x_to_freq(100, 200), 146_000_000.0, delta=1.0)
        self.assertAlmostEqual(m.freq_to_x(146_000_000.0, 200), 100.0, delta=0.5)

        # Downsample 1024 bins -> 128 pixels; narrow peak must remain bright
        rgb = m.render_rgb(128, 8)
        self.assertEqual(rgb.shape, (8, 128, 3))
        center_px = rgb[0, 64]
        edge_px = rgb[0, 5]
        self.assertGreater(int(center_px.sum()), int(edge_px.sum()) + 200)

        # Zoom in 4x around 146.5 MHz and pan
        m.zoom_by(4.0, anchor_hz=146_500_000.0)
        lo, hi = m.span
        self.assertAlmostEqual(hi - lo, 1_000_000.0, delta=10.0)
        m.pan_hz(5_000_000.0)  # should clamp to profile upper edge (148 MHz)
        _, hi2 = m.span
        self.assertAlmostEqual(hi2, 148_000_000.0, delta=10.0)

        # Switching profile resets lines & zoom
        m.push_line(bins, center_freq=7_150_000, samp_rate=2_000_000)
        self.assertEqual(m.span, (6_150_000.0, 8_150_000.0))


if __name__ == "__main__":
    unittest.main()

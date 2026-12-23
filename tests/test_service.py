# SPDX-License-Identifier: GPL-3.0-or-later
"""Integration tests for RadioController, OwrxService, WAV recording, and profiles."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
import wave

import numpy as np

from owrxremote.service import ApiError, OwrxService
from tests.fake_owrx import FakeOwrxServer


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


class ServiceIntegrationTests(unittest.TestCase):
    def test_connect_tune_am_ssb_fm_cw_waterfall_and_record(self) -> None:
        wf_frames: list[tuple[int, int, int]] = []

        with FakeOwrxServer(audio_compression="adpcm", fft_compression="adpcm") as srv:
            with tempfile.TemporaryDirectory() as tmp:
                svc = OwrxService(record_dir=tmp, start_ticker=False, min_profile_switch_s=0.0)
                svc.radio.set_waterfall_callback(lambda bins, cf, sr: wf_frames.append((len(bins), cf, sr)))
                try:
                    st = svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                    self.assertTrue(st["connected"])
                    self.assertTrue(_wait_until(lambda: len(svc.radio.profiles) >= 5 and len(wf_frames) >= 1))

                    # Verify AM, LSB, USB, CW, NFM tuning
                    for mode, freq in [("USB", 7_074_000), ("LSB", 7_185_000), ("CW", 7_030_000), ("AM", 7_250_000)]:
                        res = svc.tune(freq_hz=freq, mode=mode)
                        self.assertEqual(res["tune"]["mode"], mode)
                        self.assertEqual(res["tune"]["freq_hz"], freq)

                    # Start WAV recording at 12 kHz
                    rec = svc.record_start(name="test_session")
                    self.assertTrue(rec["active"])
                    rec_path = rec["path"]
                    self.assertTrue(_wait_until(lambda: svc.radio.recording_status()["seconds"] > 0.1))

                    # Switch to FM Broadcast (WFM -> 48 kHz HD audio) while recording
                    svc.select_profile("sdrplay|fm_broadcast")
                    self.assertTrue(_wait_until(lambda: svc.radio.active_rate == 48000))
                    self.assertTrue(_wait_until(lambda: svc.radio.recording_status()["path"] != rec_path))

                    stopped = svc.record_stop()
                    self.assertIsNotNone(stopped)
                    assert stopped is not None
                    self.assertIsNone(stopped["error"])

                    # Both part 0 (12 kHz) and part 1 (48 kHz) should be valid WAV files
                    root, ext = os.path.splitext(rec_path)
                    part1 = f"{root}_1{ext}"
                    self.assertTrue(os.path.exists(rec_path))
                    self.assertTrue(os.path.exists(part1))
                    with wave.open(rec_path, "rb") as w0:
                        self.assertEqual(w0.getframerate(), 12000)
                        self.assertGreater(w0.getnframes(), 0)
                    with wave.open(part1, "rb") as w1:
                        self.assertEqual(w1.getframerate(), 48000)
                        self.assertGreater(w1.getnframes(), 0)
                finally:
                    svc.close()

    def test_dv_metadata_in_service_status(self) -> None:
        with FakeOwrxServer(enable_dv_modes=True) as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            try:
                svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertTrue(_wait_until(lambda: len(svc.radio.modes) >= 10))
                svc.select_profile("sdrplay|2m")
                self.assertTrue(_wait_until(lambda: svc.radio.center_freq == 146_000_000))
                svc.tune(freq_hz=146_520_000, mode="DMR", dmr_filter=1)
                self.assertTrue(_wait_until(lambda: svc.status()["dv_metadata"] is not None))
                dv = svc.status()["dv_metadata"]
                self.assertEqual(dv["protocol"], "DMR")
                self.assertTrue(dv["active"])
                self.assertEqual(dv["source"], "W5TEST")
                self.assertEqual(dv["target"], "3100")
            finally:
                svc.close()

    def test_backoff_busy_and_banned(self) -> None:
        with FakeOwrxServer(backoff_reason="Too many clients") as srv:
            svc = OwrxService(start_ticker=False)
            try:
                with self.assertRaises(ApiError) as ctx:
                    svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertEqual(ctx.exception.code, "busy")
                self.assertEqual(ctx.exception.http_status, 503)
            finally:
                svc.close()

        with FakeOwrxServer(backoff_reason="Client address banned") as srv:
            svc = OwrxService(start_ticker=False)
            try:
                with self.assertRaises(ApiError) as ctx:
                    svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertEqual(ctx.exception.code, "connect_failed")
                self.assertEqual(ctx.exception.http_status, 502)
            finally:
                svc.close()

    def test_recording_max_seconds_with_simulated_clock(self) -> None:
        now = [100.0]
        with FakeOwrxServer() as srv:
            with tempfile.TemporaryDirectory() as tmp:
                svc = OwrxService(record_dir=tmp, clock=lambda: now[0], start_ticker=False)
                try:
                    svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                    rec = svc.record_start(name="timed", max_seconds=30.0)
                    self.assertTrue(rec["active"])
                    now[0] = 129.0
                    svc.tick()
                    self.assertTrue(svc.status()["recording"]["active"])
                    now[0] = 131.0
                    svc.tick()
                    self.assertFalse(svc.status()["recording"]["active"])
                finally:
                    svc.close()

    def test_sound_card_sink_reprimes_immediately_after_gap(self) -> None:
        import collections
        import numpy as np
        from owrxremote.resample import StreamResampler
        from owrxremote.sinks import SoundCardSink, _Ring

        s = SoundCardSink.__new__(SoundCardSink)
        now = [100.0]
        s._clock = lambda: now[0]
        s.gain = 1.0
        s._stream = object()
        s._out_rate = 48000
        s._channels = 1
        s._resampler = StreamResampler(12000, 48000)
        s._ring = _Ring(48000 * 6)
        s._primed = False
        s._fill_ema = 0.0
        s._integ = 0.0
        s._t_in = 0.0
        s._late_min = collections.deque()
        s._fade = np.linspace(0.0, 1.0, 240, dtype=np.float32)
        s._fade_in = True
        s.underruns = 0

        chunk = np.zeros(1200, dtype=np.int16)  # 0.1 s at 12 kHz
        for _ in range(20):
            now[0] += 0.1
            s.write(chunk)
            if s._primed:
                s._ring.pull(np.zeros(4800, dtype=np.float32))
        self.assertTrue(s._primed)

        # Simulate a 1.2 s audio gap (mode/profile switch or squelch) that drains the ring
        s._ring.clear()
        s._primed = False
        now[0] += 1.2

        primed_at = None
        for i in range(15):
            now[0] += 0.1
            s.write(chunk)
            if s._primed and primed_at is None:
                primed_at = round((i + 1) * 0.1, 2)
        self.assertIsNotNone(primed_at)
        self.assertLessEqual(primed_at, SoundCardSink.TARGET_LATENCY + 0.15)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit and loopback WebSocket tests for OpenWebRX+ protocol & state models."""

from __future__ import annotations

import json
import unittest

import numpy as np

from owrxremote.protocol import (
    BIN_AUDIO,
    BIN_HD_AUDIO,
    BIN_WATERFALL,
    COMPRESS_FFT_PAD_N,
    ImaAdpcmCodec,
    connection_properties_message,
    decode_audio_frame,
    decode_fft_frame,
    dsp_control_message,
    dsp_start_message,
    handshake_message,
    parse_dv_metadata,
    parse_handshake_reply,
    select_profile_message,
    smeter_to_db,
)
from owrxremote.state import (
    ModeSpec,
    ProfileInfo,
    ServerSpec,
    TuneState,
    is_digital_voice,
    mode_to_owrx,
    normalize_mode,
)
from owrxremote.wsclient import WebSocketClient
from tests.fake_owrx import FakeOwrxServer, encode_ima_adpcm, encode_ima_adpcm_with_sync


class StateModelTests(unittest.TestCase):
    def test_server_spec_parse(self) -> None:
        s1 = ServerSpec.parse("192.168.1.50")
        self.assertEqual((s1.host, s1.port, s1.tls, s1.path), ("192.168.1.50", 8073, False, "/ws/"))
        s2 = ServerSpec.parse("https://sdr.example.com/owrx")
        self.assertEqual((s2.host, s2.port, s2.tls, s2.path), ("sdr.example.com", 443, True, "/owrx/ws/"))
        s3 = ServerSpec.parse("wss://[::1]:8443/ws/", magic_key="secret")
        self.assertEqual((s3.host, s3.port, s3.tls, s3.magic_key), ("::1", 8443, True, "secret"))

    def test_modes_and_aliases(self) -> None:
        self.assertEqual(normalize_mode("fm"), "NFM")
        self.assertEqual(normalize_mode("fmn"), "NFM")
        self.assertEqual(normalize_mode("cwr"), "CW")
        self.assertEqual(normalize_mode("d-star"), "DSTAR")
        self.assertEqual(normalize_mode("c4fm"), "YSF")
        self.assertEqual(mode_to_owrx("D-Star"), "dstar")
        self.assertTrue(is_digital_voice("DMR"))
        self.assertTrue(is_digital_voice("M17"))
        self.assertFalse(is_digital_voice("CW"))
        self.assertFalse(is_digital_voice("NFM"))

    def test_profile_bounds(self) -> None:
        p = ProfileInfo(id="sdrplay|2m", name="2m", center_freq=146_000_000, samp_rate=4_000_000)
        self.assertEqual(p.sdr_id, "sdrplay")
        self.assertEqual(p.profile_id, "2m")
        self.assertTrue(p.contains(146_520_000))
        self.assertFalse(p.contains(446_000_000))

    def test_tune_state_transitions(self) -> None:
        t = TuneState().with_freq(146_520_000).with_mode("NFM").with_squelch(-65.0)
        self.assertEqual(t.freq_hz, 146_520_000)
        self.assertEqual((t.low_cut, t.high_cut), (-4000, 4000))
        self.assertEqual(t.squelch_level, -65.0)
        cw = t.with_mode("CW")
        self.assertEqual((cw.low_cut, cw.high_cut), (700, 900))


class ProtocolCodecTests(unittest.TestCase):
    def test_adpcm_mono_sync_roundtrip(self) -> None:
        t = np.arange(2002, dtype=np.float64) / 12000.0
        src = (np.sin(2.0 * np.pi * 600.0 * t) * 10000.0).astype(np.int16)
        encoded = encode_ima_adpcm_with_sync(src)
        codec = ImaAdpcmCodec()
        decoded = decode_audio_frame(encoded, "adpcm", codec)
        self.assertEqual(len(decoded), len(src))
        # ADPCM is lossy, but signal correlation should be very high
        corr = np.corrcoef(src.astype(np.float64), decoded.astype(np.float64))[0, 1]
        self.assertGreater(corr, 0.99)

    def test_fft_adpcm_decode(self) -> None:
        bins = np.linspace(-90.0, -30.0, 128, dtype=np.float32)
        padded = np.concatenate([
            np.full(COMPRESS_FFT_PAD_N, -9000, dtype=np.int16),
            (bins * 100.0).astype(np.int16),
        ])
        raw, _, _ = encode_ima_adpcm(padded)
        out = decode_fft_frame(raw, "adpcm")
        self.assertEqual(len(out), 128)
        self.assertLess(float(np.max(np.abs(out - bins))), 5.0)

    def test_smeter_and_handshake(self) -> None:
        self.assertAlmostEqual(smeter_to_db(1e-6), -60.0, places=3)
        self.assertEqual(smeter_to_db(0.0), -150.0)
        hs = parse_handshake_reply("CLIENT DE SERVER server=openwebrx version=v1.2.134")
        self.assertEqual(hs, {"server": "openwebrx", "version": "v1.2.134"})

    def test_ws_mid_frame_timeout_preserves_sync(self) -> None:
        import socket
        import struct

        class _SplitSocket:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def recv(self, _n):
                if not self._chunks:
                    return b""
                item = self._chunks.pop(0)
                if item is socket.timeout:
                    raise socket.timeout("timed out mid-frame")
                return item

        payload = b"\x01" + bytes(range(256)) * 4
        frame = bytes([0x82, 126]) + struct.pack("!H", len(payload)) + payload
        # Split right after header + partial payload with timeouts in between
        chunks = [frame[:3], socket.timeout, frame[3:200], socket.timeout, frame[200:]]

        ws = WebSocketClient()
        ws._sock = _SplitSocket(chunks)  # type: ignore[assignment]
        got = None
        for _ in range(5):
            try:
                got = ws.recv()
                break
            except socket.timeout:
                continue
        self.assertEqual(got, ("binary", payload))

    def test_dv_metadata_normalization(self) -> None:
        dmr = parse_dv_metadata({
            "protocol": "DMR", "slot": 1, "sync": "voice",
            "source": 3148001, "talkeralias": "W5TEST", "type": "group", "target": "3100",
        })
        assert dmr is not None
        self.assertTrue(dmr.active)
        self.assertEqual((dmr.protocol, dmr.slot, dmr.source, dmr.target), ("DMR", 1, "W5TEST", "3100"))

        m17 = parse_dv_metadata({"protocol": "M17", "sync": "voice", "source": "W5TEST", "destination": "ALL"})
        assert m17 is not None
        self.assertTrue(m17.active)
        self.assertEqual((m17.source, m17.target), ("W5TEST", "ALL"))


class FakeServerIntegrationTests(unittest.TestCase):
    def test_end_to_end_session_profiles_modes_and_dv(self) -> None:
        with FakeOwrxServer(audio_compression="adpcm", fft_compression="adpcm", enable_dv_modes=True) as srv:
            ws = WebSocketClient()
            ws.connect(srv.host, srv.port, path="/ws/", tls=False, timeout=5.0)
            try:
                ws.send_text(handshake_message("owrxremote-test"))
                kind, msg = ws.recv()
                self.assertEqual(kind, "text")
                assert isinstance(msg, str)
                reply = parse_handshake_reply(msg)
                self.assertIsNotNone(reply)

                ws.send_text(connection_properties_message(12000, 48000))
                ws.send_text(dsp_start_message())
                ws.send_text(dsp_control_message(offset_freq=0, mod="cw", low_cut=700, high_cut=900))

                got_modes = False
                got_profiles = False
                got_fft = False
                got_audio = False
                got_smeter = False
                audio_codec = ImaAdpcmCodec()

                for _ in range(40):
                    kind, payload = ws.recv()
                    if kind == "text":
                        obj = json.loads(payload)  # type: ignore[arg-type]
                        t = obj.get("type")
                        if t == "modes":
                            specs = [ModeSpec.from_owrx_dict(m) for m in obj["value"]]
                            mods = {m.modulation for m in specs}
                            self.assertTrue({"am", "lsb", "usb", "cw", "nfm", "wfm", "dmr", "ysf", "dstar", "m17"}.issubset(mods))
                            got_modes = True
                        elif t == "profiles":
                            self.assertGreaterEqual(len(obj["value"]), 5)
                            got_profiles = True
                        elif t == "smeter":
                            self.assertAlmostEqual(smeter_to_db(obj["value"]), -60.0, places=2)
                            got_smeter = True
                    else:
                        assert isinstance(payload, bytes)
                        tag, body = payload[0], payload[1:]
                        if tag == BIN_WATERFALL:
                            bins = decode_fft_frame(body, "adpcm")
                            self.assertEqual(len(bins), srv.fft_size)
                            got_fft = True
                        elif tag == BIN_AUDIO:
                            pcm = decode_audio_frame(body, "adpcm", audio_codec)
                            self.assertGreater(len(pcm), 0)
                            got_audio = True
                    if got_modes and got_profiles and got_fft and got_audio and got_smeter:
                        break

                self.assertTrue(all([got_modes, got_profiles, got_fft, got_audio, got_smeter]))

                # Switch profile to 2m and test DMR metadata
                ws.send_text(select_profile_message("sdrplay|2m"))
                ws.send_text(dsp_control_message(mod="dmr", offset_freq=520_000, dmr_filter=3))
                got_2m = False
                got_dmr_meta = False
                for _ in range(40):
                    kind, payload = ws.recv()
                    if kind == "text":
                        obj = json.loads(payload)  # type: ignore[arg-type]
                        if obj.get("type") == "config" and obj["value"].get("profile_id") == "2m":
                            got_2m = True
                        elif obj.get("type") == "metadata":
                            dv = parse_dv_metadata(obj["value"])
                            if dv and dv.protocol == "DMR" and dv.active:
                                got_dmr_meta = True
                    if got_2m and got_dmr_meta:
                        break
                self.assertTrue(got_2m)
                self.assertTrue(got_dmr_meta)

                # Switch to FM Broadcast and verify HD audio (0x04)
                ws.send_text(select_profile_message("sdrplay|fm_broadcast"))
                got_hd = False
                for _ in range(40):
                    kind, payload = ws.recv()
                    if kind == "binary" and isinstance(payload, bytes) and payload[0] == BIN_HD_AUDIO:
                        got_hd = True
                        break
                self.assertTrue(got_hd)
            finally:
                ws.close()


if __name__ == "__main__":
    unittest.main()

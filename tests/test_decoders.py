# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the ACARS, VDL2, Meshtastic and MeshCore decoders, and HD Radio artwork."""

from __future__ import annotations

import base64
import dataclasses
import time
import unittest

from owrxremote import meshcore
from owrxremote.dv import HdArtTracker
from owrxremote.protocol import parse_dv_metadata, parse_hd_image, parse_packet_message
from owrxremote.service import OwrxService
from owrxremote.state import HdImage, TuneState, estimate_span
from tests.fake_owrx import DECODER_MESSAGES, FakeOwrxServer

CHAT = DECODER_MESSAGES["meshcore"]["payload"]
AIRBAND = {
    "sdr|high": {"name": "Airband 132-137", "center_freq": 134_312_500, "samp_rate": 6_000_000,
                 "start_freq": 134_000_000, "start_mod": "am"},
    "sdr|low": {"name": "Airband 128-133 ACARS", "center_freq": 130_912_500, "samp_rate": 6_000_000,
                "start_freq": 131_000_000, "start_mod": "am"},
    "sdr|mesh": {"name": "Mesh 906-911", "center_freq": 908_700_000, "samp_rate": 6_000_000,
                 "start_freq": 910_525_000, "start_mod": "meshcore"},
}


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _lora(payload: str, crc: int = 1, channels=()):
    return parse_packet_message({"mode": "LORA", "freq": 910_525_000, "crc": crc, "payload": payload}, mesh_channels=channels)


class ParserTests(unittest.TestCase):
    def test_aircraft(self) -> None:
        p = parse_packet_message({
            "mode": "VDL2", "timestamp": 1798138159292, "icao": "A5CC12", "aircraft": "N47281", "type": "General Message",
            "flight": "UA1798", "message": "POSN30525\r\nW097554", "lat": 30.875, "lon": -97.92, "freq": 136_650_000,
        }, freq_hz=1)
        self.assertEqual((p.source, p.flight, p.kind), ("N47281", "UA1798", "General Message"))
        self.assertEqual((p.comment, p.freq_hz, p.lat), ("POSN30525\nW097554", 136_650_000, 30.875))
        # Acknowledgements carry nothing to read.
        self.assertIsNone(parse_packet_message({"mode": "ACARS", "type": "Acknowledgement", "aircraft": "N436UA"}))

    def test_meshtastic(self) -> None:
        def packet(**fields):
            return parse_packet_message({
                "mode": "Meshtastic", "freq": 906_875_000, "comment": "40 bytes, hop 1/3", "src": 305419896, **fields})

        text = packet(dst=4294967295, type="TEXT_MESSAGE_APP", message="hello", longName="Base", nickName="BS", lat=29.5, lon=-98.1)
        self.assertEqual((text.source, text.destination, text.kind), ("Base", "", "Text message"))
        self.assertEqual((text.comment, text.path, text.lat), ("hello", "40 bytes, hop 1/3", 29.5))
        secret = packet(dst=1)
        self.assertEqual((secret.source, secret.destination, secret.kind), ("!12345678", "!00000001", "Encrypted"))
        telemetry = packet(dst=1, type="TELEMETRY_APP", battery=4.1, weather={"temperature": 21})
        self.assertEqual(telemetry.comment, "Battery 4.10 V | WX: 21.0°C")

    def test_aes_matches_fips_197(self) -> None:
        plain = meshcore.aes128_ecb_decrypt(bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a"), bytes(range(16)))
        self.assertEqual(plain.hex(), "00112233445566778899aabbccddeeff")

    def test_meshcore(self) -> None:
        p = _lora(CHAT)
        self.assertEqual((p.source, p.comment, p.destination, p.path), ("Alice", "hello mesh", "Public", "2 hops"))
        self.assertIsNone(_lora(CHAT, crc=0))
        node = _lora(
            "EQEJAAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAJJgIsIB4Bwn+khpbGx0b3A=")
        self.assertEqual((node.source, node.kind, node.path), ("Hilltop", "Repeater", "1 hop"))
        self.assertEqual((node.lat, node.lon), (29.5, -98.1))
        self.assertTrue(_lora(CHAT).is_repeat(p))
        self.assertFalse(node.is_repeat(p))
        self.assertFalse(dataclasses.replace(p, timestamp_utc="2026-01-01T00:00:00Z").is_repeat(p))

        # Cut short anywhere, or changed: no crash, and no message with a wrong MAC.
        data = base64.b64decode(CHAT)
        for n in range(len(data)):
            self.assertIsNone(_lora(base64.b64encode(data[:n]).decode()))
        self.assertIsNone(_lora(base64.b64encode(data[:-1] + bytes([data[-1] ^ 1])).decode()))
        self.assertIsNone(_lora("not base64!"))

    def test_meshcore_hashtags(self) -> None:
        payload = "FQDZY4XwhMY17HYx83umLoDu1/sV"
        self.assertIsNone(_lora(payload))
        self.assertIsNone(_lora(payload, channels=meshcore.hashtag_channels(["#Test", "#bot"])))
        p = _lora(payload, channels=meshcore.hashtag_channels(["#bot", "test", "#", ""]))
        self.assertEqual((p.source, p.comment, p.destination), ("Bob", "hi", "#test"))

    def test_estimated_spans(self) -> None:
        self.assertEqual(estimate_span("SDR Airband 128-133 ACARS"), (128_000_000, 133_000_000))
        self.assertEqual(estimate_span("AM Broadcast 530-1700"), (530_000, 1_700_000))
        self.assertEqual(estimate_span("NOAA Weather"), (162_400_000, 162_550_000))
        self.assertEqual(estimate_span("Ham 146 MHz"), (145_000_000, 147_000_000))
        self.assertIsNone(estimate_span("Default"))

    def test_decoder_sets_its_mode(self) -> None:
        t = TuneState(freq_hz=131_550_000).with_decoder("acars")
        self.assertEqual((t.mode, t.passband), ("AM", 12_000))
        t = t.with_decoder("vdl2")
        self.assertEqual((t.mode, t.passband), ("NFM", 25_000))
        t = t.with_decoder("")
        self.assertEqual((t.mode, t.passband, t.secondary_mod), ("NFM", 8000, ""))


class HdArtTests(unittest.TestCase):
    LOGO = {"mode": "HDR", "frequency": 100_300_000, "program": 0, "image": 30925, "file": "SLKCYY$$010001.jpg", "data": "/9j/"}

    def test_images_are_not_metadata(self) -> None:
        self.assertEqual(parse_hd_image(self.LOGO), HdImage(b"\xff\xd8\xff", True, 100_300_000, 0))
        self.assertIsNone(parse_dv_metadata(self.LOGO))
        self.assertIsNone(parse_hd_image({"mode": "HDR", "title": "Song"}))

    def test_art_follows_songs(self) -> None:
        now = 0.0
        tracker = HdArtTracker(clock=lambda: now)
        logo, art, following = HdImage(b"logo", True), HdImage(b"1"), HdImage(b"2")
        tracker.add(logo)
        tracker.song("A", "")
        self.assertIs(tracker.image, logo)
        now = 100
        tracker.add(art)
        now = 105
        tracker.song("B", "")                   # art came just ahead of its title
        self.assertIs(tracker.image, art)
        now = 200
        tracker.add(following)
        self.assertIs(tracker.image, art)
        now = 300
        tracker.song("C", "")
        self.assertIs(tracker.image, following)
        now = 500
        tracker.song("D", "")
        self.assertIs(tracker.image, logo)

    def test_service_drops_other_stations_art(self) -> None:
        shown = []
        svc = OwrxService(on_event=lambda k, p: shown.append(p) if k == "hd_art" else None, start_ticker=False)
        try:
            svc.tune(freq_hz=100_300_000, mode="HDR", audio_service_id=1)
            image = parse_hd_image(self.LOGO)
            svc._on_radio_event("hd_image", image)                                              # HD1's
            svc._on_radio_event("hd_image", dataclasses.replace(image, program=1, freq_hz=99_500_000))
            self.assertEqual(shown, [])
            svc._on_radio_event("hd_image", dataclasses.replace(image, program=1))
            self.assertEqual(len(shown), 1)
            res = svc.tune(freq_hz=99_500_000)
            self.assertEqual(shown[1:], [None])
            self.assertEqual(svc.radio.tune.audio_service_id, 0)
            self.assertEqual(res["tune"]["mode"], "HDR")
        finally:
            svc.close()


class DecoderSessionTests(unittest.TestCase):
    def _params(self, srv) -> dict:
        """The DSP settings the server ends up with."""
        out: dict = {}
        for m in list(srv.received_messages):
            if m.get("type") == "dspcontrol":
                out.update(m.get("params") or {})
        return out

    def test_decoders_end_to_end(self) -> None:
        with FakeOwrxServer(profiles=AIRBAND) as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            try:
                svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertTrue(_wait_until(lambda: len(svc.radio.profiles) == 3 and svc.radio.center_freq == 134_312_500))
                switches = lambda: [m["params"]["profile"] for m in srv.received_messages if m.get("type") == "selectprofile"]

                # Listening near the edge is fine; decoding there moves to the profile that has it well inside.
                svc.tune(freq_hz=131_550_000, squelch_level=-60)
                time.sleep(0.2)
                self.assertEqual(switches(), [])
                svc.tune(secondary_mod="acars")
                self.assertTrue(_wait_until(lambda: svc.packet_log()))
                self.assertEqual(switches(), ["sdr|low"])
                self.assertEqual(svc.radio.tune.freq_hz, 131_550_000)
                first = svc.packet_log()[0]
                self.assertEqual((first["flight"], first["source"], first["comment"]), ("UA2135", "N436UA", "GATE B12"))
                sent = self._params(srv)
                self.assertEqual((sent["mod"], sent["low_cut"], sent["squelch_level"]), ("am", -6000, -150))

                # A raw decoder on a profile not visited yet. Its repeats are dropped.
                svc.clear_packet_log()
                svc.tune(freq_hz=910_525_000, secondary_mod="meshcore")
                self.assertTrue(_wait_until(lambda: any(p["mode"] == "MeshCore" for p in svc.packet_log())))
                self.assertEqual(switches()[-1], "sdr|mesh")
                time.sleep(0.3)
                self.assertEqual(sum(p["mode"] == "MeshCore" for p in svc.packet_log()), 1)
                sent = self._params(srv)
                self.assertEqual((sent["mod"], sent["low_cut"], sent["high_cut"]), ("empty", None, None))

                # Choosing a mode ends it, and brings the passband and squelch back.
                svc.tune(mode="NFM")
                self.assertTrue(_wait_until(lambda: self._params(srv)["secondary_mod"] is False))
                sent = self._params(srv)
                self.assertEqual((sent["mod"], sent["low_cut"], sent["squelch_level"]), ("nfm", -4000, -60))

                # A profile that starts in a decoder runs it.
                svc.select_profile("sdr|high")
                self.assertTrue(_wait_until(lambda: svc.radio.center_freq == 134_312_500))
                svc.select_profile("sdr|mesh")
                self.assertTrue(_wait_until(lambda: svc.radio.tune.secondary_mod == "meshcore"))
                self.assertEqual(svc.radio.tune.freq_hz, 910_525_000)
            finally:
                svc.close()

    def test_misleading_profile_name_does_not_loop(self) -> None:
        profiles = {
            "sdr|a": {"name": "FM 88-90", "center_freq": 89_000_000, "samp_rate": 2_000_000, "start_freq": 89_000_000, "start_mod": "wfm"},
            "sdr|b": {"name": "Ham 144-148", "center_freq": 145_000_000, "samp_rate": 2_000_000, "start_freq": 145_000_000, "start_mod": "nfm"},
        }
        logs = []
        with FakeOwrxServer(profiles=profiles) as srv:
            svc = OwrxService(on_event=lambda k, p: logs.append(p) if k == "log" else None, start_ticker=False, min_profile_switch_s=0.0)
            try:
                svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertTrue(_wait_until(lambda: len(svc.radio.profiles) == 2 and svc.radio.center_freq == 89_000_000))
                svc.tune(freq_hz=147_500_000)
                self.assertTrue(_wait_until(lambda: any("147.5000" in t for t in logs)))
                time.sleep(0.2)
                self.assertEqual(sum(m.get("type") == "selectprofile" for m in srv.received_messages), 1)
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

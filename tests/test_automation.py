# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Hamlib rigctld, HTTP /api/v1, ApiClient, and headless isolation."""

from __future__ import annotations

import http.client
import io
import json
import socket
import sys
import tempfile
import time
import unittest
import wave

from owrxremote.api import ApiServer
from owrxremote.ctl import ApiClient
from owrxremote.rigctld import RigctldServer
from owrxremote.service import OwrxService
from owrxremote.state import DvMetadata, PacketMessage
from tests.fake_owrx import FakeOwrxServer


def _rigctl_cmd(host: str, port: int, cmd: str) -> str:
    with socket.create_connection((host, port), timeout=3.0) as s:
        s.sendall((cmd + "\n").encode("ascii"))
        s.sendall(b"q\n")
        chunks = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("ascii")


class RigctldTests(unittest.TestCase):
    def test_rigctld_freq_mode_cw_fm_and_strength(self) -> None:
        with FakeOwrxServer() as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            rig = RigctldServer(svc, host="127.0.0.1", port=0)
            try:
                svc.connect(f"{srv.host}:{srv.port}", wait=5.0)
                host, port = rig.start()

                self.assertEqual(_rigctl_cmd(host, port, "F 146520000"), "RPRT 0\n")
                self.assertEqual(_rigctl_cmd(host, port, "f VFOA"), "146520000\n")

                self.assertEqual(_rigctl_cmd(host, port, "M CW 250"), "RPRT 0\n")
                self.assertIn("CW\n", _rigctl_cmd(host, port, "m"))

                self.assertEqual(_rigctl_cmd(host, port, "M FM 12000"), "RPRT 0\n")
                self.assertIn("FM\n", _rigctl_cmd(host, port, "m"))

                # Receive-only PTT accepted and stays 0
                self.assertEqual(_rigctl_cmd(host, port, "T 1"), "RPRT 0\n")
                self.assertEqual(_rigctl_cmd(host, port, "t"), "0\n")

                # Extended response & dump_state
                ext = _rigctl_cmd(host, port, "+f")
                self.assertIn("Frequency: 146520000", ext)
                self.assertIn("RPRT 0", ext)
                ds = _rigctl_cmd(host, port, "\\dump_state")
                self.assertIn("done\n", ds)
            finally:
                rig.stop()
                svc.close()


class ApiServerTests(unittest.TestCase):
    def test_non_loopback_requires_token(self) -> None:
        svc = OwrxService(start_ticker=False)
        try:
            with self.assertRaises(ValueError):
                ApiServer(svc, host="0.0.0.0", port=0, token="")
        finally:
            svc.close()

    def test_api_lifecycle_and_security(self) -> None:
        with FakeOwrxServer() as srv:
            with tempfile.TemporaryDirectory() as tmp:
                svc = OwrxService(record_dir=tmp, start_ticker=False, min_profile_switch_s=0.0)
                api = ApiServer(svc, host="127.0.0.1", port=0, token="tok123")
                try:
                    host, port = api.start()
                    base = f"http://{host}:{port}"

                    # Missing token -> 401
                    unauth = ApiClient(base, token="")
                    r401 = unauth.status()
                    self.assertFalse(r401["ok"])
                    self.assertEqual(r401["error"]["code"], "unauthorized")

                    # Forbidden Host header -> 403
                    conn = http.client.HTTPConnection(host, port, timeout=3.0)
                    conn.request("GET", "/api/v1/status", headers={"Host": "evil.example", "Authorization": "Bearer tok123"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 403)
                    conn.close()

                    # Wrong Content-Type on POST -> 415
                    conn = http.client.HTTPConnection(host, port, timeout=3.0)
                    conn.request("POST", "/api/v1/disconnect", body="{}", headers={"Host": "127.0.0.1", "Authorization": "Bearer tok123", "Content-Type": "text/plain"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 415)
                    conn.close()

                    # Authenticated happy path
                    client = ApiClient(base, token="tok123")
                    res = client.connect(f"{srv.host}:{srv.port}", wait=5.0)
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["connected"])

                    tuned = client.tune(freq_khz=146520, mode="NFM", squelch_level=-60)
                    self.assertTrue(tuned["ok"])
                    self.assertEqual(tuned["tune"]["mode"], "NFM")
                    self.assertEqual(tuned["tune"]["squelch_level"], -60.0)

                    # API only allows WAV recording
                    bad_rec = client.record_start(path=f"{tmp}/bad.m4a")
                    self.assertFalse(bad_rec["ok"])
                    self.assertEqual(bad_rec["error"]["code"], "bad_request")

                    good_rec = client.record_start(name="api_test")
                    self.assertTrue(good_rec["ok"])
                    self.assertTrue(good_rec["recording"]["active"])

                    disc = client.disconnect()
                    self.assertTrue(disc["ok"])
                    self.assertIsNotNone(disc["recording_stopped"])
                finally:
                    api.stop()
                    svc.close()

    def test_headless_does_not_import_pyside6(self) -> None:
        import owrxremote.headless  # noqa: F401
        self.assertNotIn("PySide6", sys.modules)

    def test_api_info_capabilities_and_not_implemented_stubs(self) -> None:
        svc = OwrxService(start_ticker=False)
        api = ApiServer(svc, host="127.0.0.1", port=0, token="tok")
        try:
            host, port = api.start()
            base = f"http://{host}:{port}"
            client = ApiClient(base, token="tok")

            info = client.info()
            self.assertTrue(info["ok"])
            self.assertEqual(info["api"], "openwebrx-remote")
            self.assertEqual(info["api_version"], 1)
            self.assertTrue(info["capabilities"]["profiles"])
            self.assertTrue(info["capabilities"]["decoders"])
            self.assertTrue(info["capabilities"]["dv"])
            self.assertTrue(info["capabilities"]["audio_clip"])
            self.assertTrue(info["capabilities"]["audio_stream"])
            self.assertFalse(info["capabilities"]["data"])
            self.assertFalse(info["capabilities"]["flamp"])
            self.assertEqual(info["decoders"], ["aprs", "acars", "vdl2", "meshtastic", "meshcore"])

            # X-Api-Token header accepted and OPTIONS rejected with 405
            conn = http.client.HTTPConnection(host, port, timeout=3.0)
            conn.request("GET", "/api/v1/status", headers={"Host": "127.0.0.1", "X-Api-Token": "tok"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()
            conn.request("OPTIONS", "/api/v1/status", headers={"Host": "127.0.0.1", "X-Api-Token": "tok"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 405)
            resp.read()

            # Unimplemented Kiwi/Icom/SDR endpoints return 501 not_implemented
            for method, path in (
                ("POST", "/api/v1/data/start"),
                ("POST", "/api/v1/data/stop"),
                ("POST", "/api/v1/data/squelch"),
                ("GET", "/api/v1/data/text"),
                ("POST", "/api/v1/flamp/configure"),
                ("POST", "/api/v1/flamp/clear"),
                ("GET", "/api/v1/devices"),
                ("POST", "/api/v1/gain"),
            ):
                headers = {"Host": "127.0.0.1", "X-Api-Token": "tok"}
                body = None
                if method == "POST":
                    headers["Content-Type"] = "application/json"
                    body = "{}"
                conn.request(method, path, body=body, headers=headers)
                r = conn.getresponse()
                data = json.loads(r.read().decode("utf-8"))
                self.assertEqual(r.status, 501, f"expected 501 for {method} {path}")
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"]["code"], "not_implemented")
            conn.close()
        finally:
            api.stop()
            svc.close()

    def test_api_profiles_dsp_audio_clip_and_stream(self) -> None:
        with FakeOwrxServer() as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            api = ApiServer(svc, host="127.0.0.1", port=0)
            try:
                host, port = api.start()
                client = ApiClient(f"http://{host}:{port}")

                res = client.connect(f"{srv.host}:{srv.port}", password="key", wait=5.0)
                self.assertTrue(res["ok"])
                self.assertTrue(res["connected"])
                self.assertIsNotNone(res["center_freq"])
                self.assertGreaterEqual(len(res["profiles"]), 2)

                # Compact status omits bulky profiles/modes arrays
                compact = client.status(compact=True)
                self.assertTrue(compact["ok"])
                self.assertNotIn("profiles", compact)
                self.assertNotIn("modes", compact)
                self.assertGreaterEqual(compact["profile_count"], 2)

                # GET /profiles and POST /profiles (by ID/name with wait)
                profs = client.profiles()
                self.assertTrue(profs["ok"])
                self.assertGreaterEqual(len(profs["profiles"]), 2)
                second_prof = profs["profiles"][1]
                sel = client.select_profile(second_prof["name"], wait=3.0)
                self.assertTrue(sel["ok"])
                self.assertEqual(sel["tune"]["profile_id"], second_prof["id"])

                bad_prof = client.select_profile("Nonexistent Profile Name")
                self.assertFalse(bad_prof["ok"])
                self.assertEqual(bad_prof["error"]["code"], "bad_request")

                # DSP get/set + 501 for unsupported Kiwi/Icom fields
                dsp_res = client.dsp(nr=True, nr_threshold=-5, bandpass_enabled=True, bandpass_center=1500, bandpass_width=2200)
                self.assertTrue(dsp_res["ok"])
                self.assertTrue(dsp_res["dsp"]["nr"])
                self.assertEqual(dsp_res["dsp"]["nr_threshold"], -5)
                self.assertTrue(dsp_res["dsp"]["bandpass_enabled"])

                bad_dsp = client.dsp(nb=True)
                self.assertFalse(bad_dsp["ok"])
                self.assertEqual(bad_dsp["error"]["code"], "not_implemented")

                # Audio mute/unmute
                m1 = client.audio(mute=True)
                self.assertTrue(m1["ok"])
                self.assertTrue(m1["audio"]["muted"])
                self.assertTrue(client.status()["audio"]["muted"])
                m2 = client.audio(mute=False)
                self.assertFalse(m2["audio"]["muted"])

                # Wait briefly for FakeOwrxServer audio frames to populate the ring buffer
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    rate, pcm = svc.radio.recent_audio(1.0, raw=False)
                    if rate > 0 and len(pcm) > 0:
                        break
                    time.sleep(0.05)

                # GET /audio/clip returns valid mono 16-bit PCM WAV
                wav_bytes = client.audio_clip(seconds=0.5, source="recent", rate=16000)
                with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertEqual(wf.getframerate(), 16000)

                # GET /audio/stream returns streaming WAV header + PCM chunks
                conn = http.client.HTTPConnection(host, port, timeout=3.0)
                conn.request("GET", "/api/v1/audio/stream?rate=16000", headers={"Host": "127.0.0.1"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "audio/wav")
                hdr = resp.read(44)
                self.assertEqual(hdr[:4], b"RIFF")
                self.assertEqual(hdr[8:12], b"WAVE")
                conn.close()
            finally:
                api.stop()
                svc.close()

    def test_api_decoders_packets_and_dv_metadata(self) -> None:
        svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
        api = ApiServer(svc, host="127.0.0.1", port=0)
        try:
            host, port = api.start()
            client = ApiClient(f"http://{host}:{port}")

            # Inject one packet per decoder mode through service's radio callback
            for mode, src, comment, flight in (
                ("APRS", "W1AW-9", "Mobile beacon", ""),
                ("ACARS", "N12345", "POS N30W097", "UAL123"),
                ("VDL2", "N67890", "CPDLC msg", "DAL456"),
                ("Meshtastic", "!a1b2c3d4", "Hello mesh", ""),
                ("MeshCore", "NodeA", "MeshCore ping", ""),
            ):
                svc._on_radio_event(
                    "packet",
                    PacketMessage(
                        timestamp_utc="2026-12-29T00:00:00Z",
                        freq_hz=144_390_000,
                        mode=mode,
                        source=src,
                        comment=comment,
                        flight=flight,
                    ),
                )

            # Per-decoder endpoints
            self.assertEqual(client.aprs()["count"], 1)
            self.assertEqual(client.acars()["entries"][0]["flight"], "UAL123")
            self.assertEqual(client.vdl2()["entries"][0]["flight"], "DAL456")
            self.assertEqual(client.meshtastic()["entries"][0]["source"], "!a1b2c3d4")
            mc = client.meshcore()
            self.assertEqual(mc["count"], 1)
            self.assertEqual(mc["entries"][0]["source"], "NodeA")
            self.assertIn("Public", mc["mesh_channels"])

            # Incremental polling with `since`
            latest_seq = mc["seq"]
            self.assertEqual(client.packets(since=latest_seq)["count"], 0)

            # Decoders info + start/stop + meshcore channels + clear
            decs = client.decoders()
            self.assertTrue(decs["ok"])
            self.assertIn("Public", decs["decoders"]["mesh_channels"])
            self.assertEqual(decs["decoders"]["counts"]["ACARS"], 1)
            self.assertEqual(decs["decoders"]["counts"]["VDL2"], 1)

            started = client.decoder_start("vdl2")
            self.assertTrue(started["ok"])
            self.assertEqual(started["tune"]["secondary_mod"], "vdl2")

            ch = client.meshcore_channels(["#test", "#mesh"])
            self.assertTrue(ch["ok"])
            self.assertEqual(client.meshcore()["mesh_channels"], ["Public", "#test", "#mesh"])

            stopped = client.decoder_stop()
            self.assertTrue(stopped["was_active"])
            self.assertEqual(stopped["tune"]["secondary_mod"], "")

            clr = client.packets_clear(mode="acars")
            self.assertEqual(clr["cleared"], 1)
            self.assertEqual(client.acars()["count"], 0)
            self.assertEqual(client.vdl2()["count"], 1)

            # Digital voice live metadata + filtered log + clear
            svc._on_radio_event(
                "dv_metadata",
                DvMetadata(protocol="DMR", active=True, slot=0, source="3100001", target="3100", alias="K1ABC", mode="group"),
            )
            svc._on_radio_event(
                "dv_metadata",
                DvMetadata(protocol="YSF", active=True, source="W1AW", target="ALL", alias="", mode="VW"),
            )
            dv = client.dv()
            self.assertTrue(dv["ok"])
            self.assertEqual(dv["dv"]["metadata"]["protocol"], "YSF")
            self.assertIn("1", dv["dv"]["dmr_slots"])

            dmr_only = client.dv_log(protocol="DMR")
            self.assertEqual(dmr_only["count"], 1)
            self.assertEqual(dmr_only["entries"][0]["source"], "3100001")

            client.dv_clear()
            self.assertEqual(client.dv_log()["count"], 0)
        finally:
            api.stop()
            svc.close()


if __name__ == "__main__":
    unittest.main()

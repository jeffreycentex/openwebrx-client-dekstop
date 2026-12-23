# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Hamlib rigctld, HTTP /api/v1, ApiClient, and headless isolation."""

from __future__ import annotations

import http.client
import json
import socket
import sys
import tempfile
import unittest

from owrxremote.api import ApiServer
from owrxremote.ctl import ApiClient
from owrxremote.rigctld import RigctldServer
from owrxremote.service import OwrxService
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


if __name__ == "__main__":
    unittest.main()

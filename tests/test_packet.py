# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit and integration tests for OpenWebRX+ Packet/APRS (`secondary_mod='packet'`)."""

from __future__ import annotations

import time
import unittest

from owrxremote.api import ApiServer
from owrxremote.ctl import ApiClient
from owrxremote.protocol import parse_packet_message
from owrxremote.service import OwrxService
from tests.fake_owrx import FakeOwrxServer


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


class PacketAprsTests(unittest.TestCase):
    def test_parse_packet_message_aprs_and_weather(self) -> None:
        pkt = parse_packet_message(
            {
                "mode": "APRS",
                "timestamp": 1734674000000,
                "source": "W5WX-13",
                "destination": "APRS",
                "path": ["WIDE1-1", "WIDE2-1"],
                "lat": 30.2672,
                "lon": -97.7431,
                "comment": "Backyard WX",
                "weather": {"temperature": 22.5, "humidity": 55},
            },
            freq_hz=144_390_000,
        )
        assert pkt is not None
        self.assertEqual(pkt.source, "W5WX-13")
        self.assertEqual(pkt.path, "WIDE1-1,WIDE2-1")
        self.assertAlmostEqual(pkt.lat, 30.2672, places=4)
        self.assertIn("22.5°C", pkt.comment)
        self.assertIn("Backyard WX", pkt.comment)

    def test_packet_aprs_end_to_end_via_api(self) -> None:
        with FakeOwrxServer() as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            api = ApiServer(svc, host="127.0.0.1", port=0)
            try:
                host, port = api.start()
                client = ApiClient(f"http://{host}:{port}")

                res = client.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertTrue(res["connected"])
                client.select_profile("sdrplay|2m")
                self.assertTrue(_wait_until(lambda: svc.radio.center_freq == 146_000_000))

                # Turning on secondary_mod='packet' auto-selects NFM ±6250 Hz and squelch off
                tuned = client.tune(freq_hz=144_390_000, secondary_mod="packet")
                self.assertTrue(tuned["ok"])
                self.assertEqual(tuned["tune"]["mode"], "NFM")
                self.assertEqual(tuned["tune"]["secondary_mod"], "packet")
                self.assertEqual((tuned["tune"]["low_cut"], tuned["tune"]["high_cut"]), (-6250, 6250))

                self.assertTrue(_wait_until(lambda: len(svc.packet_log()) >= 1))
                log_res = client.packet_log()
                self.assertTrue(log_res["ok"])
                first = log_res["entries"][0]
                self.assertEqual(first["source"], "W5APRS-9")
                self.assertEqual(first["comment"], "Mobile in Austin")
            finally:
                api.stop()
                svc.close()


if __name__ == "__main__":
    unittest.main()

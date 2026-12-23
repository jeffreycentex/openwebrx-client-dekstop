# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Phase 5 Digital Voice modes (DMR, YSF, D-Star, M17), DvTracker, and /api/v1/dv/log."""

from __future__ import annotations

import time
import unittest

from owrxremote.api import ApiServer
from owrxremote.ctl import ApiClient
from owrxremote.dv import DvTracker
from owrxremote.service import OwrxService
from owrxremote.state import DvMetadata
from tests.fake_owrx import FakeOwrxServer


def _wait_until(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


class DvTrackerUnitTests(unittest.TestCase):
    def test_dmr_dual_timeslot_and_deduplication(self) -> None:
        tr = DvTracker()
        ts1 = DvMetadata(protocol="DMR", active=True, slot=0, source="W5AAA", target="3100", alias="Alice", mode="group")
        ts2 = DvMetadata(protocol="DMR", active=True, slot=1, source="K5BBB", target="91", alias="Bob", mode="group")

        # First TS1 frame logs an entry; repeated identical TS1 frame is deduplicated
        self.assertIsNotNone(tr.update(ts1, 444_100_000))
        self.assertIsNone(tr.update(ts1, 444_100_000))
        # TS2 logs independently
        self.assertIsNotNone(tr.update(ts2, 444_100_000))
        self.assertEqual(len(tr.log_entries()), 2)

        snap = tr.snapshot()
        self.assertEqual(snap["dmr_slots"]["1"]["source"], "W5AAA")
        self.assertEqual(snap["dmr_slots"]["2"]["source"], "K5BBB")

        # Idle frame resets deduplication so next transmission logs again
        tr.update(DvMetadata(protocol="DMR", active=False, slot=0), 444_100_000)
        self.assertIsNotNone(tr.update(ts1, 444_100_000))
        self.assertEqual(len(tr.log_entries()), 3)


class DvIntegrationTests(unittest.TestCase):
    def test_all_four_dv_modes_and_api_dv_log(self) -> None:
        with FakeOwrxServer(enable_dv_modes=True) as srv:
            svc = OwrxService(start_ticker=False, min_profile_switch_s=0.0)
            api = ApiServer(svc, host="127.0.0.1", port=0)
            try:
                host, port = api.start()
                client = ApiClient(f"http://{host}:{port}")

                res = client.connect(f"{srv.host}:{srv.port}", wait=5.0)
                self.assertTrue(res["connected"])
                client.select_profile("sdrplay|2m")
                self.assertTrue(_wait_until(lambda: svc.radio.center_freq == 146_000_000))

                for mode, expected_proto in [("DMR", "DMR"), ("YSF", "YSF"), ("DSTAR", "DSTAR"), ("M17", "M17")]:
                    tuned = client.tune(freq_hz=146_520_000, mode=mode, dmr_filter=1 if mode == "DMR" else None)
                    self.assertTrue(tuned["ok"])
                    self.assertTrue(
                        _wait_until(
                            lambda p=expected_proto: any(e["protocol"] == p for e in svc.dv_log())
                        ),
                        f"did not receive {expected_proto} metadata",
                    )

                log_res = client.dv_log()
                self.assertTrue(log_res["ok"])
                protos = {e["protocol"] for e in log_res["entries"]}
                self.assertEqual(protos, {"DMR", "YSF", "DSTAR", "M17"})
            finally:
                api.stop()
                svc.close()


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Smoke tests for the PySide6 desktop GUI (skipped if PySide6 is unavailable)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HAVE_PYSIDE6 = importlib.util.find_spec("PySide6") is not None


@unittest.skipUnless(HAVE_PYSIDE6, "PySide6 is not installed")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _make_window(self, directory: str):
        from PySide6.QtCore import QSettings
        from owrxremote import gui

        settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.IniFormat)
        window = gui.MainWindow(settings=settings)
        window._preset_path = Path(directory) / "quicktune.txt"
        window._preset_file = None
        window._reload_quick_tune()
        return gui, window, settings

    def test_frequency_controls_modes_badge_themes_and_presets(self) -> None:
        from PySide6.QtGui import QPalette
        from PySide6.QtWidgets import QAbstractSpinBox
        with tempfile.TemporaryDirectory() as directory:
            gui, window, settings = self._make_window(directory)
            try:
                window.show()
                self.app.processEvents()

                # Colorblind-safe status pill defaults to IDLE.
                self.assertEqual(window._state_badge.text(), "IDLE")
                self.assertIn("#475569", window._state_badge.styleSheet())

                # Frequency readout has no tiny spinbox buttons and is flanked by − / + step buttons.
                self.assertEqual(window._freq_spin.buttonSymbols(), QAbstractSpinBox.NoButtons)
                self.assertGreaterEqual(window._tune_down_btn.minimumWidth(), 46)
                self.assertGreaterEqual(window._tune_up_btn.minimumWidth(), 46)

                # Step buttons tune up and down by the selected step (default 1 kHz).
                window.service.tune(freq_hz=7_100_000, mode="LSB")
                self.app.processEvents()
                self.assertAlmostEqual(window._freq_spin.value(), 7.100, places=6)
                self.assertTrue(window._mode_buttons["LSB"].isChecked())

                window._tune_up_btn.click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.freq_hz, 7_101_000)

                window._tune_down_btn.click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.freq_hz, 7_100_000)

                # FM broadcast steps (0.1 MHz, 0.2 MHz, 1 MHz) are available and step cleanly.
                step_values = [window._step_combo.itemData(i) for i in range(window._step_combo.count())]
                self.assertIn(100_000, step_values)
                self.assertIn(200_000, step_values)
                self.assertIn(1_000_000, step_values)
                window._step_combo.setCurrentIndex(window._step_combo.findData(200_000))
                window.service.tune(freq_hz=98_100_000, mode="BCFM")
                self.app.processEvents()
                window._tune_up_btn.click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.freq_hz, 98_300_000)

                # Auto squelch sets squelch above the current S-meter reading.
                window._handle_event("smeter", -58.0)
                window._sq_auto_btn.click()
                self.app.processEvents()
                self.assertEqual(window._sq_slider.value(), -48)
                self.assertEqual(window.service.radio.tune.squelch_level, -48.0)

                # Mode push buttons switch mode and apply the mode's default passband.
                window._mode_buttons["CW"].click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.mode, "CW")
                self.assertTrue(window._mode_buttons["CW"].isChecked())
                self.assertEqual(window._bw_spin.value(), 200)

                # HD Radio (HDR) mode button and subchannel program selector work.
                window._mode_buttons["HDR"].click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.mode, "HDR")
                self.assertTrue(window._mode_buttons["HDR"].isChecked())
                self.assertFalse(window._dv_box.isHidden())
                self.assertEqual(window._dv_box.title(), "HD Radio")
                window._hdr_prog_combo.setCurrentIndex(1)
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.audio_service_id, 1)

                from owrxremote.protocol import parse_dv_metadata
                hdr_meta = parse_dv_metadata({
                    "mode": "HDR",
                    "program": 0,
                    "station": "KONO",
                    "title": "Business 860",
                    "artist": "Business News",
                    "audio_services": [{"id": 0, "name": "None"}, {"id": 1, "name": "News"}],
                })
                window._handle_event("dv_metadata", hdr_meta)
                self.assertEqual(window._hdr_prog_combo.itemText(0), "HD1")
                self.assertEqual(window._hdr_prog_combo.itemText(1), "HD2 - News")
                self.assertIn("HD1", window._dv_info_lbl.text())
                self.assertIn("KONO", window._dv_info_lbl.text())

                # Connected state pill updates to blue CONNECTED.
                window._handle_event("state", ("connected", ""))
                self.assertEqual(window._state_badge.text(), "CONNECTED")
                self.assertIn("#1d4ed8", window._state_badge.styleSheet())

                # Theme menu switches themes and remembers selection.
                self.assertTrue(window.theme_actions["system"].isChecked())
                window.theme_actions["nord"].trigger()
                self.assertEqual(settings.value("theme"), "nord")
                self.assertLess(self.app.palette().color(QPalette.Window).lightness(), 128)
                self.assertIn("#88c0d0", window.styleSheet())
                window.theme_actions["light"].trigger()
                self.assertGreater(self.app.palette().color(QPalette.Window).lightness(), 230)

                # Quick-tune presets support up to 30 buttons (5x6), preloaded NOAA/FRS/GMRS, and import/export.
                self.assertTrue(window._quick_tune_box.isHidden())
                window.reset_presets_action.trigger()
                self.assertEqual(sum(not b.isHidden() for b in window._quick_tune_buttons), 29)
                self.assertEqual(window._quick_tune_buttons[0].text(), "WX1")
                self.assertEqual(window._quick_tune_buttons[6].text(), "WX7")
                self.assertEqual(window._quick_tune_buttons[7].text(), "FRS/GMRS 1")
                self.assertEqual(window._quick_tune_buttons[28].text(), "GMRS 22")

                presets = Path(directory) / "quicktune.txt"
                presets.write_text(
                    "# Presets\nInvalid, inf\nA long preset name, 7.101125\n" + "Other, 7.074\n" * 31,
                    encoding="utf-8",
                )
                window._tick()
                self.assertEqual(sum(not b.isHidden() for b in window._quick_tune_buttons), 30)
                self.assertEqual(window._quick_tune_buttons[0].text(), "A long pre")

                window._quick_tune_buttons[0].click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.freq_hz, 7_101_125)

                exported = Path(directory) / "exported_presets.txt"
                with patch.object(gui.QFileDialog, "getSaveFileName", return_value=(str(exported), "")):
                    window.export_presets_action.trigger()
                self.assertIn("7.101125", exported.read_text(encoding="utf-8"))

                presets.write_text("2m Call, 146.520, NFM\n", encoding="utf-8")
                window._tick()
                self.assertEqual(window._quick_tune_buttons[0].text(), "2m Call")
                self.assertTrue(window._quick_tune_buttons[1].isHidden())
                window._quick_tune_buttons[0].click()
                self.app.processEvents()
                self.assertEqual(window.service.radio.tune.freq_hz, 146_520_000)
                self.assertEqual(window.service.radio.tune.mode, "NFM")

                with patch.object(gui.QFileDialog, "getOpenFileName", return_value=(str(exported), "")):
                    window.import_presets_action.trigger()
                self.assertEqual(window._quick_tune_buttons[0].text(), "A long pre")

                presets.unlink()
                window._tick()
                self.assertTrue(window._quick_tune_box.isHidden())

                # File -> Exit closes the window cleanly.
                window.exit_action.trigger()
                self.app.processEvents()
                self.assertFalse(window.isVisible())
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()

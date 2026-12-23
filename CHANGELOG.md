# Changelog

All notable changes to OpenWebRX+ Remote will be documented in this file.

## 0.1.0-dev — 2026-12-22 (Initial Build)

- **Core Protocol & Transport:** Single-socket WebSocket client (`owrxremote/wsclient.py`, `owrxremote/protocol.py`, `owrxremote/radio.py`) implementing the OpenWebRX+ wire protocol (handshake, JSON control/config/profiles/modes/bookmarks/smeter/metadata, IMA-ADPCM waterfall FFT `0x01`, standard mono audio `0x02`, HD mono audio `0x04`, and HD stereo audio `0x06`).
- **Desktop GUI (`PySide6`):**
  - Aligned with KiwiSDR Remote v2.0.2 / Icom Remote Next: menu-bar `File`, `Presets`, and `Theme` menus, 10 colorblind-safe light/dark themes + `System`, uppercase colorblind-safe connection status pill, and full-width Signal meter.
  - Large bold MHz frequency readout flanked by auto-repeat `−` / `+` step buttons, FM broadcast steps (`0.1 MHz`, `0.2 MHz`, `1 MHz`), checkable mode push buttons (`AM`, `SAM`, `LSB`, `USB`, `CW`, `NFM`, `WFM`, `BCFM`), and **Auto** squelch + throttled squelch slider.
  - Up to 20 Quick-Tune preset buttons with an in-app **Edit presets…** table dialog plus **Import** / **Export**.
  - Interactive peak-preserving waterfall with click-to-tune, zoom, pan, auto levels, profile span display, and server bookmark markers.
- **Digital Voice & Packet/APRS:** Server-decoded `DMR` (dual TS1/TS2 live display + `dmr_filter`), `YSF`, `D-Star`, and `M17` with a **DV Log** tab and CSV export; one-click `APRS` toggle with a **Packet** tab and CSV export.
- **Audio, DSP & Recording:** Dual simultaneous audio outputs with 500 ms jitter buffer and gap-safe re-priming, WAV (1 GiB rotation, automatic split on 12 kHz ↔ 48 kHz transitions) and M4A/MP4 recording, server NR, and local SciPy bandpass/notch filters.
- **Automation & Headless Mode:** Hamlib NET `rigctld` (`127.0.0.1:4532`), HTTP/JSON `/api/v1` (`127.0.0.1:7373`), `ctl` CLI, and `--headless` mode.
- **Packaging & CI:** Added `owrxremote.spec`, application icons, GitHub Actions CI (`.github/workflows/ci.yml`), and multi-platform PyInstaller build/release workflow (`.github/workflows/build.yml`) for Windows, macOS, and Linux.

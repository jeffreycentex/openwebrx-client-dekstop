# Changelog

All notable changes to OpenWebRX+ Remote will be documented in this file.

## 0.1.0-dev — 2026-12-22 (Initial Build)

- **Core Protocol & Transport:**
  - Single-socket WebSocket client (`owrxremote/wsclient.py`, `owrxremote/protocol.py`, `owrxremote/radio.py`) implementing the OpenWebRX+ wire protocol (handshake, JSON control/config/profiles/modes/bookmarks/smeter/metadata, IMA-ADPCM waterfall FFT `0x01`, standard mono audio `0x02`, HD mono audio `0x04`, and HD stereo audio `0x06`).
  - Dedicated per-stream IMA-ADPCM decoders (`0x02`, `0x04`, `0x06`) with automatic codec reset on mode/profile changes, plus delta-only `dspcontrol` updates.
  - Connection resilience: preserves tuned frequency/mode/squelch/NR across reconnects, holds cross-band tuning until both `config` messages (including new `center_freq`) arrive, tracks OpenWebRX+'s `robotAlert` penalty score to prevent 12-hour bot bans, detects dead connections after 15 s of silence, and reconnects with exponential backoff (`1s → 30s`).
- **Desktop GUI (`PySide6`):**
  - Aligned with KiwiSDR Remote v2.0.2 / Icom Remote Next: menu-bar `File`, `Presets`, and `Theme` menus, 10 colorblind-safe light/dark themes + `System`, uppercase colorblind-safe connection status pill, and full-width Signal meter.
  - Large bold MHz frequency readout flanked by auto-repeat `−` / `+` step buttons, tuning steps from `10 Hz` through `50 kHz` plus FM broadcast steps (`0.1 MHz`, `0.2 MHz`, `1 MHz`), checkable mode push buttons (`AM`, `SAM`, `LSB`, `USB`, `CW`, `NFM`, `WFM`, `BCFM`, **`HDR`**) with a separate **Digital** row for server-advertised DV modes, and **Auto** squelch + throttled squelch slider.
  - **HD Radio (`HDR`):** Support for OpenWebRX+ `hdr` (`nrsc5`) mode with live station/title/artist metadata and `HD1`–`HD4` subchannel selector (`audio_service_id`).
  - **Presets Tab:** Dedicated **Presets** tab right after **Listen** with up to 30 quick-tune buttons (5×6 grid), preloaded with all 7 NOAA NWS Weather Radio channels (`WX1`–`WX7`) and 22 FRS/GMRS channels, plus in-app **Edit presets…** table dialog, **Import**, **Export**, and **Reset to defaults**.
  - Interactive peak-preserving waterfall with click-to-tune, zoom, pan, auto levels, non-overlapping frequency ticks, profile span display, and server bookmark markers.
- **Digital Voice & Packet/APRS:** Server-decoded `DMR` (dual TS1/TS2 live display + `dmr_filter`), `YSF`, `D-Star`, and `M17` with a **DV Log** tab and CSV export; one-click `APRS` toggle with a **Packet** tab and CSV export.
- **Audio, DSP & Recording:** Dual simultaneous audio outputs with 500 ms jitter buffer, gap-safe re-priming, and idle-flush for short transmissions; WAV (1 GiB rotation, automatic split on 12 kHz ↔ 48 kHz transitions) and M4A/MP4 recording; server NR and local SciPy bandpass/notch filters.
- **Automation & Headless Mode:** Hamlib NET `rigctld` (`127.0.0.1:4532`), HTTP/JSON `/api/v1` (`127.0.0.1:7373`), `ctl` CLI, and `--headless` mode.
- **Packaging, Icons & CI:** Added `owrxremote.spec`, custom `.png`/`.icns`/`.ico` app icons, Catppuccin Mocha documentation screenshots, GitHub Actions CI (`.github/workflows/ci.yml`), and multi-platform PyInstaller build/release workflow (`.github/workflows/build.yml`) for Windows, macOS, and Linux.

# Changelog

All notable changes to OpenWebRX+ Remote will be documented in this file.

## 0.2.1-dev — 2026-12-27

- **Audio output:** Each **Play to** slot keeps its device, on/off state and gain between runs. On first run, playback is on to the system's default output. A saved device that is missing at startup leaves its slot off and keeps the choice for next time.
- **Frequency entry:** Clicking the frequency selects the whole value, so a new one can be typed straight away. Another click places the cursor as before.

## 0.2.0-dev — 2026-12-24

- **Message decoders:** Added `ACARS`, `VDL2`, `Meshtastic`, and `MeshCore` next to `APRS`, in a new **Decode** row on the Listen tab. The **Packet** tab is now **Messages**, with channel buttons, a full-text view, map links, and up to 500 messages. MeshCore reads Public and an editable list of hashtag channels.
- **HD Radio artwork:** Shows the song's art or the station's logo. Picture messages no longer blank the station and title text.
- **Waterfall labels:** Server bookmarks and presets show their names; click one to tune to it and start its mode or decoder.
- **Profiles:** Automatic switching now also reaches profiles not visited yet, using the frequency range in their names. Decoders avoid profile edges, and profiles that start in a decoder run it. The profile list leaves out an SDR name that all profiles share.
- **Changed:** Choosing a mode turns the decoder off. Squelch is off while decoding and returns afterwards. Tuning to another station goes back to `HD1`.
- **CSV exports:** Text from the air that a spreadsheet would run as a formula is disarmed. The message export has new `flight` and `type` columns.
- **Fixed:** Late RDS messages no longer leave an empty Digital Voice box open in other modes.
- **Window:** Opens 100 px taller by default, so the waterfall still fits under the new rows.
- **Docs:** New screenshots, including the Messages tab and HD Radio artwork.
- **API / `ctl`:** `secondary_mod` (`--secondary`) accepts the new decoders; packet log entries have `flight` and `kind`.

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

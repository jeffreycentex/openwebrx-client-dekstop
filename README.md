# OpenWebRX+ Remote

<p align="center">
  <img src="assets/owrxremote.png" alt="OpenWebRX+ Remote icon" width="128" height="128">
</p>

Cross-platform desktop client (Windows, macOS, Linux; Python 3.10+, PySide6) for
[OpenWebRX+](https://github.com/luarvique/openwebrx) (`luarvique/openwebrx`),
built for wide-band SDRPlay and RTL-SDR receivers spanning VLF, HF, VHF, and UHF
via SDR profiles.

Designed with the same architecture, colorblind-safe themes, and UX conventions
as [KiwiSDR Remote](https://github.com/jeffreycentex/kiwisdr-remote-client) and
Icom Remote Next, backed by a wire protocol specification
([docs/protocol/OWRX_PROTOCOL.md](docs/protocol/OWRX_PROTOCOL.md)) shared
with the Swift/SwiftUI iOS client (`OwrxKit`).

<p align="center">
  <img src="docs/images/main-window.png" alt="OpenWebRX+ Remote — Listen tab decoding ACARS (Catppuccin Mocha theme)" width="680">
</p>

---

## Features

- **Analog, CW & HD Radio Demodulation:** `AM`, `SAM`, `LSB`, `USB`, `CW`, `NFM`, `WFM`, `BCFM`, and **`HDR` (HD Radio / NRSC-5)** with automatic 12 kHz standard ↔ 48 kHz HD mono/stereo audio handling and separate IMA-ADPCM decoders per stream.
  - In **`HDR`** mode, displays live station/title/artist metadata and a subchannel selector (`HD1`, `HD2`, `HD3`, …) when the server has `nrsc5` installed, plus the song's artwork or the station's logo when the station sends them.
- **Tuning & Frequency Controls:**
  - Large bold MHz readout flanked by auto-repeat `−` / `+` step buttons.
  - Tuning steps from `10 Hz` through `50 kHz`, plus FM broadcast and band-scanning steps (`0.1 MHz`, `0.2 MHz`, `1 MHz`).
  - Checkable mode push buttons with high-contrast 2 px accent borders and automatic default passband selection per mode.
  - Squelch slider with **Auto** squelch (`smeter + margin`) matching OpenWebRX+'s web UI.
- **Dedicated Presets Tab:** Up to **30** quick-tune buttons (**5 rows of 6**) preloaded out of the box with all **7 NOAA NWS Weather Radio** channels (`WX1`–`WX7`) and **22 FRS/GMRS** channels, managed via the **Presets** tab or **Presets** menu (**Edit presets…** table dialog, **Import…**, **Export…**, **Reset to NOAA / FRS / GMRS**).
- **Server-Decoded Digital Voice:** Automatically shows a **Digital** mode row (`DMR`, `YSF`, `DSTAR`, `M17`) when advertised by the server, displaying live callsign, talkgroup, alias, and DMR timeslot (`TS1`/`TS2`) activity plus a **DV Log** tab with CSV export—no local AMBE hardware required.
- **Message Decoders (`APRS`, `ACARS`, `VDL2`, `Meshtastic`, `MeshCore`):** Decoded by the receiver. A **Decode** row on the Listen tab shows the ones it offers and starts them on the current frequency; the **Messages** tab has buttons for common US channels, the full text of each message, positions in OpenStreetMap, and CSV export.
  - Moves to another profile when the current one doesn't cover the channel, or has it too close to its edge to decode well.
  - MeshCore reads announcements, the Public channel, and hashtag channels. Edit the list with **Channels…** on the Messages tab (names are case-sensitive).
  - Meshtastic and MeshCore use the raw signal, so there is no audio while they run.
- **Resilient Multi-Profile Connection:**
  - Live profile switcher and automatic cross-band profile switching that waits for both `config` frames (`center_freq` included) before sending `offset_freq`.
  - Tracks OpenWebRX+'s `robotAlert` penalty score so rapid profile switches cannot trigger the 12-hour IP ban.
  - Preserves your tuned frequency, mode, squelch, and server NR across reconnects, detects dead connections after 15 s of silence, and reconnects with exponential backoff (`1s → 2s → 4s … → 30s`).
- **Interactive Waterfall:** Single-socket peak-preserving waterfall (`0x01`) with click-to-tune, scroll-wheel zoom, drag pan, auto levels, profile span readout, and labels for server bookmarks and your presets. Click a label to tune to it and start its mode or decoder.
- **Dual Audio Outputs & Recording:**
  - Simultaneous playback to two output devices (e.g., virtual audio cable + speakers) with clock-drift compensation, 500 ms jitter buffer tuned for OpenWebRX+ ADPCM frames, and idle-flush so short transmissions play in full.
  - WAV (1 GiB rotation, automatic part split on 12 kHz ↔ 48 kHz transitions) and M4A/MP4 recording (via PyAV).
- **Local & Server DSP:** Server-side Noise Reduction plus local SciPy audio bandpass and manual notch filters.
- **Themes & Accessibility:** 10 built-in light/dark colorblind-safe themes (screenshots shown in **Catppuccin Mocha**) plus `System` (follows OS light/dark mode) in the **Theme** menu, and an uppercase colorblind-safe connection status pill.
- **Automation & Headless Mode:**
  - Hamlib NET `rigctld` server (`127.0.0.1:4532`, model 2).
  - Local HTTP/JSON API (`/api/v1` on `127.0.0.1:7373`, bearer token required on non-loopback binds).
  - `ctl` CLI subcommand and `--headless` mode (never imports PySide6).

---

## Screenshots (Catppuccin Mocha)

| Messages Tab (Decoders) | HD Radio with Artwork |
|---|---|
| ![Messages tab](docs/images/messages-tab.png) | ![HD Radio](docs/images/hd-radio.png) |

| Presets Tab (NOAA NWS + FRS/GMRS) | Audio & Dual Output Tab |
|---|---|
| ![Presets tab](docs/images/presets-tab.png) | ![Audio tab](docs/images/audio-tab.png) |

| DSP Tab | Automation Tab |
|---|---|
| ![DSP tab](docs/images/dsp-tab.png) | ![Automation tab](docs/images/automation-tab.png) |

---

## Virtual Audio Cables

OpenWebRX+ Remote can feed two audio devices at once (**Play to** and **Also play to** on the **Audio** tab)—for example, sending receiver audio into a virtual audio cable for external decoders (WSJT-X, fldigi, JS8Call, Direwolf, etc.) while monitoring simultaneously on your speakers or headphones.

For step-by-step setup instructions on **macOS (BlackHole)**, **Windows (VB-Cable)**, and **Linux (PipeWire / PulseAudio)**, see the **[Virtual Audio Cable Guide](https://jeffreyrandow.org/docs/virtual-audio/)**.

---

## Quick Start (From Source)

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt

python run_owrxremote.py                 # Desktop GUI
python run_owrxremote.py --headless      # Headless API + rigctld
python run_owrxremote.py ctl status      # Query running instance via CLI
```

### Linux Audio Note
On Debian/Ubuntu, install PortAudio before running:
```bash
sudo apt-get install libportaudio2
```

### Standalone Executables
Pre-built standalone binaries for **Windows (`windows-x64`)**, **macOS Apple Silicon (`macos-arm64`)**, and **Linux (`linux-x64`)** are built automatically via GitHub Actions (`.github/workflows/build.yml`) on every `v*` tag release and manual workflow dispatch.

To build locally with PyInstaller:
```bash
python -m pip install pyinstaller
pyinstaller --noconfirm owrxremote.spec
```

---

## Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+L` | Focus receiver address |
| `Ctrl+F` | Focus frequency readout |
| `Ctrl+R` | Start / stop recording |
| `Ctrl+Return` | Connect / disconnect |
| `Ctrl+Q` / `Cmd+Q` | Exit |

---

## Running Tests

The core test suite runs without audio hardware or a live SDR (only `numpy` is required for headless tests; GUI smoke tests run automatically when `PySide6` is installed):

```bash
python -m unittest discover -s tests -v
```

---

## License

Licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`).

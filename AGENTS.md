# AGENTS.md

Guidance for contributors and coding agents working on OpenWebRX+ Desktop Client.

## What this is
OpenWebRX+ Desktop Client is a cross-platform desktop application (Windows, macOS, Linux; Python 3.10+, PySide6) for listening to an OpenWebRX+ (`luarvique/openwebrx`) receiver—especially wide-band SDRPlay setups spanning VLF/HF/VHF/UHF via SDR profiles.

It follows the same architecture and UX conventions as `kiwisdr-remote-client`:
- Qt-free core service (`owrxremote/service.py`) with a single-owner bounded command queue (`owrxremote/commands.py`)
- Single-socket WebSocket transport (`owrxremote/protocol.py`, `owrxremote/radio.py`) handling multiplexed control JSON, waterfall FFT, standard audio, and HD audio
- Dual audio output + WAV/M4A recording (`owrxremote/sinks.py`)
- Hamlib NET `rigctld` (port 4532), HTTP/JSON `/api/v1` (port 7373), `ctl` CLI, and `--headless` mode (never imports PySide6)
- Shared protocol contract (`docs/protocol/OWRX_PROTOCOL.md`) designed so a future Swift/SwiftUI iOS client (`OwrxKit`) can implement the exact same wire protocol and reuse test fixtures.

## Supported Modes
- **Phase 1 (Analog & CW):** `AM`, `SAM`, `LSB`, `USB`, `CW`, `NFM`, `WFM`, `BCFM`
- **Extensible Digital Voice (Server-Decoded):** Architecture supports server-advertised `DMR`, `YSF`, `D-Star`, and `M17` (`DvMetadata`, `dmr_filter`, dynamic mode registry) without needing local AMBE hardware.
- **Message decoders (Server-Side):** `DECODERS` in `owrxremote/state.py` (`APRS`, `ACARS`, `VDL2`, `Meshtastic`, `MeshCore`). MeshCore packets arrive raw and are read in `owrxremote/meshcore.py`; keep it in step with `MeshCore.swift` in the iOS client.

## Conventions
- License: GPL-3.0-or-later. All Python source files start with `# SPDX-License-Identifier: GPL-3.0-or-later`.
- Keep the minimal test suite (`python -m unittest discover -s tests -v`) runnable with only `numpy` and no audio hardware or live SDR.
- Never trigger OpenWebRX+'s profile-switch bot ban (`robotAlert` in `owrx/connection.py`): rate-limit/debounce automatic profile switches.
- Never log `magic_key` / profile keys.
- Reject non-finite numbers before mutating state.

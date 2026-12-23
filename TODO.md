# TODO & Roadmap

## Planned Enhancements

### UI & Tuning
- [ ] Remember last selected tuning step, squelch level, and waterfall zoom per session.
- [ ] Add clickable server bookmark list / quick-jump dialog populated from the server's `bookmarks` message.
- [ ] Show RDS station metadata (`PS`, `RT`, `PI`) in the Listen tab when tuned to `WFM` / `BCFM`.
- [ ] Display server receiver details (name, location, antenna, active client count) in a tooltip or status bar pill.
- [ ] Add keyboard shortcuts for stepping frequency up/down and toggling mute/squelch.
- [ ] Add configurable audio playback buffer size (e.g., Low / Normal / High) in the Audio tab.

### Profiles & Scanning
- [ ] Probe or cache profile frequency ranges so cross-band Quick-Tune presets can auto-switch to unvisited profiles without needing a manual visit first (respecting `robotAlert` rate limits).
- [ ] Optional squelch-driven memory/bookmark scanner across presets in the active profile.

### Audio & DSP
- [ ] Stereo playback option for `BCFM` / `HDR` (`0x06` HD stereo stream) instead of mono downmix.
- [ ] Add server-side AGC / waterfall colormap selector (Viridis, Plasma, Inferno, Classic OpenWebRX).

### Packaging & Platform
- [x] Add Catppuccin Mocha screenshots to `docs/images/` and embed them in `README.md`.
- [ ] macOS universal2 or separate `macos-x64` build if Intel Macs are needed.
- [ ] Signed/notarized macOS and Windows release builds.

### Companion Client
- [ ] Implement Swift/SwiftUI iOS client (`OwrxKit`) against [docs/protocol/OWRX_PROTOCOL.md](docs/protocol/OWRX_PROTOCOL.md).

# Unified Radio Desktop Client Control API (v1)

A single HTTP/JSON control specification shared across all four desktop radio clients:

| Client | `api` identifier | Primary radio backend |
|---|---|---|
| **KiwiSDR Remote** | `kiwisdr-remote` | Remote KiwiSDR (HF 0–30 MHz) |
| **Icom Remote** | `icom-remote` | Local/LAN Icom transceiver (RS-BA1 / CI-V) |
| **SDR Desktop Client** | `sdr-desktop-client` | Local SoapySDR hardware, Audio input, or Simulated IQ |
| **OpenWebRX+ Desktop Client** | `openwebrx-remote` | Remote OpenWebRX+ receiver (VLF/HF/VHF/UHF via SDR profiles) |

This specification is designed so schedulers (such as FLDigi Net Scheduler), automation scripts, and **AI / MCP (Model Context Protocol) tools** can drive any of the four clients through one consistent interface—inspecting `GET /api/v1` capabilities rather than hardcoding client names.

---

## 1. Transport, Conventions & Security

- **Base URL:** `http://127.0.0.1:7373/api/v1` (port configurable when running multiple clients simultaneously).
- **Content-Type:** JSON for all control endpoints. **All `POST` requests must send `Content-Type: application/json`**, even with an empty body (`{}`). Audio endpoints (`/audio/clip`, `/audio/stream`) return `audio/wav`.
- **Envelope:** Every JSON response includes `"ok": true` or `"ok": false`. Errors return:
  ```json
  {
    "ok": false,
    "error": {
      "code": "not_implemented",
      "message": "Human-readable explanation"
    }
  }
  ```
- **Units:** Frequencies in Hz (`freq_hz`); `/tune` (and `/decoders/start`) also accept `freq_khz`. Times in seconds. Non-finite numbers (`NaN`, `Infinity`) are always rejected with `400 bad_request` before mutating state.
- **Forward Compatibility:** New fields may be added to `v1` responses; clients must ignore unknown keys. Breaking changes would live under `/api/v2`.
- **Security Model:**
  - Loopback-only (`127.0.0.1`) by default; non-loopback binds require an API token.
  - Token authentication accepts `Authorization: Bearer <token>` or `X-Api-Token: <token>`.
  - `Host` header must match loopback (or the configured bind host) to defeat DNS rebinding.
  - CORS (`OPTIONS`) is always rejected (`405 method_not_allowed`).
  - Passwords and keys (`password`, `magic_key`) are never logged and never returned in `/status`.
  - No client exposes a PTT / transmit endpoint over HTTP (`capabilities.tx` is `false`).

### Standard Error Codes

| HTTP | `error.code` | Meaning |
|---|---|---|
| 400 | `bad_request`, `bad_json` | Missing/invalid parameter, out-of-range value, or malformed JSON |
| 401 | `unauthorized` | API token configured and missing or invalid |
| 403 | `forbidden_host` | Disallowed `Host` header |
| 404 / 405 | `not_found`, `method_not_allowed` | Unknown path, wrong HTTP method, or CORS `OPTIONS` |
| 408 | `timeout` | HTTP request read timed out |
| 409 | `conflict` | Recording already running, max streams reached, or busy state |
| 409 | `not_connected` | Operation requires an active radio connection (e.g. Icom `/tune`) |
| 409 | `not_configured` | Saved radio credentials missing (Icom `/connect`) |
| 409 | `transmitting` | `/tune` refused while radio is transmitting or tuning (Icom) |
| 413 / 415 | `too_large`, `unsupported_media_type` | Body > 64 KiB, or `POST` without `application/json` |
| 500 | `io_error`, `internal_error` | File write error or unexpected failure |
| **501** | **`not_implemented`** | **Endpoint or parameter defined in the unified v1 spec but not supported by this client** |
| 502 / 503 / 504 | `connect_failed`, `busy`, `timeout` | `/connect` outcome when called with `wait` |

> **Rule for Missing Features:** When a client does not support an endpoint (or a hardware-specific DSP parameter) from another client in this family, it should advertise `false` in `GET /api/v1` `capabilities` and respond to calls with HTTP **`501 Not Implemented`** and `{"ok": false, "error": {"code": "not_implemented", "message": "..."}}`.

---

## 2. Capability Discovery (`GET /api/v1`)

Every client implements `GET /api/v1` returning:

```json
{
  "ok": true,
  "api": "<client-id>",
  "api_version": 1,
  "app_version": "<semver>",
  "endpoints": ["GET /api/v1", "..."],
  "capabilities": {
    "connect": true,
    "devices": false,
    "profiles": false,
    "bookmarks": false,
    "tune": true,
    "gain": false,
    "record": true,
    "data": true,
    "flamp": true,
    "decoders": false,
    "dv": false,
    "dsp": true,
    "audio": true,
    "audio_clip": true,
    "audio_stream": true,
    "tx": false
  },
  "data_modes": ["AUTO", "MFSK16", "MFSK32", "MFSK64", "CONTESTIA-4-250"],
  "decoders": [],
  "dv_modes": []
}
```

### Capability Matrix Across the Four Clients

| Capability | KiwiSDR Remote | Icom Remote | SDR Desktop Client | OpenWebRX+ Desktop |
|---|:---:|:---:|:---:|:---:|
| `connect` | `true` (server URL) | `true` (saved creds `{}`) | `true` (source/device) | `true` (server URL) |
| `devices` | `false` | `false` | **`true`** | `false` (`501`) |
| `profiles` | `false` | `false` | `false` | **`true`** |
| `bookmarks` | `false` | `false` | `false` | **`true`** |
| `tune` | `true` | `true` | `true` | `true` |
| `gain` | `false` | `false` | **`true`** | `false` (`501`) |
| `record` | `true` | `true` | `true` | `true` |
| `data` (FLDIGI/MFSK/Contestia) | **`true`** | **`true`** | **`true`** | `false` (`501`) |
| `flamp` | **`true`** | **`true`** | **`true`** | `false` (`501`) |
| `decoders` (APRS/ACARS/VDL2/Mesh) | `false` | `false` | `false` | **`true`** |
| `dv` (DMR/YSF/D-Star/M17/HDR) | `false` | `false` | `false` | **`true`** |
| `dsp` | **`true`** (SciPy + WDSP) | **`true`** (SciPy + Radio) | `false` (no-op) | **`true`** (SciPy + OWRX NR) |
| `audio` (speaker mute) | `true` | `true` | `true` | `true` |
| `audio_clip` (WAV snapshot) | `true` | `true` | `true` | `true` |
| `audio_stream` (live WAV) | `true` | `true` | `true` | `true` |
| `tx` | `false` | `false` | `false` | `false` |

---

## 3. Complete Endpoint Matrix

Legend: **Yes** = implemented, **501** = returns `501 not_implemented` (recommended for all clients as they are updated), **—** = not yet stubbed.

| Method & Path | KiwiSDR | Icom | SDR Desktop | OpenWebRX+ | Purpose |
|---|:---:|:---:|:---:|:---:|---|
| `GET /api/v1` | Yes | Yes | Yes | Yes | Info, version, endpoints, capabilities |
| `GET /api/v1/status` | Yes | Yes | Yes | Yes | Unified receiver/decoder/recording/audio snapshot |
| `POST /api/v1/connect` | Yes | Yes | Yes | Yes | Connect to receiver/radio/source |
| `POST /api/v1/disconnect` | Yes | Yes | Yes | Yes | Disconnect (and close recording where applicable) |
| `POST /api/v1/tune` | Yes | Yes | Yes | Yes | Set frequency, mode, passband, mode-specific options |
| `POST /api/v1/record/start` | Yes | Yes | Yes | Yes | Start 16-bit WAV recording |
| `POST /api/v1/record/stop` | Yes | Yes | Yes | Yes | Stop WAV recording (idempotent) |
| `GET /api/v1/dsp` | — | — | — | Yes | Read current DSP filter settings |
| `POST /api/v1/dsp` | Yes | Yes | No-op (`null`) | Yes | Configure receive DSP filters |
| `POST /api/v1/audio` | Yes | Yes | Yes | Yes | Mute/unmute local speaker playback |
| `GET /api/v1/audio/clip` | Yes | Yes | Yes | Yes | Bounded mono 16-bit PCM WAV clip (`recent` / `live`) |
| `GET /api/v1/audio/stream` | Yes | Yes | Yes | Yes | Live continuous mono 16-bit PCM WAV stream |
| `GET /api/v1/devices` | 501* | 501* | **Yes** | 501 | List local audio inputs & SoapySDR hardware |
| `POST /api/v1/gain` | 501* | 501* | **Yes** | 501 | Live SDR gain / AGC control |
| `GET /api/v1/profiles` | 501* | 501* | 501* | **Yes** | List remote SDR profiles & active profile |
| `POST /api/v1/profiles` | 501* | 501* | 501* | **Yes** | Switch SDR profile by ID or name, optional `wait` (alias `/profile/select`) |
| `GET /api/v1/bookmarks` | 501* | 501* | 501* | **Yes** | List server-advertised bookmarks |
| `POST /api/v1/data/start` | **Yes** | **Yes** | **Yes** | 501 | Start local FLDIGI/MFSK/Contestia modem |
| `POST /api/v1/data/stop` | **Yes** | **Yes** | **Yes** | 501 | Stop local data modem |
| `POST /api/v1/data/squelch` | **Yes** | **Yes** | **Yes** | 501 | Adjust local data modem squelch |
| `GET /api/v1/data/text` | **Yes** | **Yes** | **Yes** | 501 | Incremental decoded text (`?since=<seq>`) |
| `POST /api/v1/flamp/configure` | **Yes** | **Yes** | **Yes** | 501 | Configure FLAMP output dir & auto-save |
| `POST /api/v1/flamp/clear` | **Yes** | **Yes** | **Yes** | 501 | Clear FLAMP transfer(s) |
| `GET /api/v1/decoders` | 501* | 501* | 501* | **Yes** | List server-side message decoders & counts |
| `POST /api/v1/decoders/start` | 501* | 501* | 501* | **Yes** | Tune & enable a server-side message decoder |
| `POST /api/v1/decoders/stop` | 501* | 501* | 501* | **Yes** | Stop active message decoder |
| `POST /api/v1/decoders/meshcore/channels` | 501* | 501* | 501* | **Yes** | Set MeshCore hashtag channels |
| `GET /api/v1/decoders/aprs` | 501* | 501* | 501* | **Yes** | Poll decoded APRS packets (`?since=&limit=`) |
| `GET /api/v1/decoders/acars` | 501* | 501* | 501* | **Yes** | Poll decoded ACARS aircraft messages |
| `GET /api/v1/decoders/vdl2` | 501* | 501* | 501* | **Yes** | Poll decoded VDL2 aircraft messages |
| `GET /api/v1/decoders/meshtastic` | 501* | 501* | 501* | **Yes** | Poll decoded Meshtastic packets |
| `GET /api/v1/decoders/meshcore` | 501* | 501* | 501* | **Yes** | Poll decoded MeshCore packets |
| `GET /api/v1/packets` | 501* | 501* | 501* | **Yes** | Unified packet log (`?mode=&since=&limit=`; alias `/packet/log`) |
| `POST /api/v1/packets/clear` | 501* | 501* | 501* | **Yes** | Clear all or one mode's packet buffer |
| `GET /api/v1/dv` | 501* | 501* | 501* | **Yes** | Live Digital Voice metadata & DMR slots (alias `/dv/metadata`) |
| `GET /api/v1/dv/log` | 501* | 501* | 501* | **Yes** | Deduplicated DV QSO log (`?protocol=&since=&limit=`) |
| `POST /api/v1/dv/clear` | 501* | 501* | 501* | **Yes** | Clear DV QSO log |

*\*Target behavior when updating the other three clients to conform to the unified v1 spec.*

---

## 4. Shared Core Endpoints

### `GET /api/v1/status`
Common fields present across all clients:
- `ok`: `true`
- `app_version`: string
- `state`: `"idle" | "connecting" | "connected" | "reconnecting" | "busy" | "failed"`
- `connected`: boolean
- `server` (or `source` on SDR Desktop): string or `null`
- `last_error`: string or `null`
- `tune`: `{"freq_hz": int, "mode": str, "passband": int, ...}` (or `null` on Icom when disconnected/standby)
- `s_meter_dbm`: float or `null`
- `s_meter`: string (e.g. `"S7"`, `"S9+10"`) or `null`
- `recording`: `{"active", "path", "seconds", "gap_seconds", "waiting_for_audio", "max_seconds", "remaining_s"}`
- `audio`: `{"output": bool, "muted": bool}` (plus `audio_output` boolean)
- Optional domain sections (`null` when not supported by a client): `session`, `radio`, `power`, `transmitting`, `profiles`, `modes`, `dsp`, `data`, `flamp`, `dv`, `decoders`.
- OpenWebRX+ supports `GET /api/v1/status?compact=true` to omit the bulky `profiles` and `modes` arrays during frequent polling (returning `profile_count` and `mode_count` instead).

### `POST /api/v1/connect`
- **KiwiSDR Remote:** `{"server": "host[:port]|url", "password": "", "user": "kiwiremote", "wait": 0, "tls": false, "compression": true, "session_limit_min": ..., "reset_interval_min": ...}`
- **OpenWebRX+ Desktop:** `{"server": "host[:port]|url", "magic_key": "" (or "password"), "tls": false, "wait": 0}` (when `wait > 0`, waits briefly within the budget for initial `config` and `profiles` to settle)
- **Icom Remote:** `{}` or `{"wait": 0..60}` (uses credentials saved in the GUI; passing `host`/`server`/`user`/`password` returns `400 bad_request`)
- **SDR Desktop Client:** `{"source": "audio"|"soapysdr"|"sim", "device": "...", "sample_rate": ..., "agc": ..., "gain": ..., "direct_sampling": ..., "ppm": ..., "wait": 0..60}`

Return status: `202 Accepted` when `wait == 0` (or `200` if already connected); with `wait > 0`: `200` connected, `503 busy`, `502 connect_failed`, `504 timeout`.

### `POST /api/v1/disconnect`
Disconnects the active receiver/source. Safe to call when already disconnected. Closes any active recording on KiwiSDR, SDR Desktop, and OpenWebRX+ (returns `recording_stopped`).

### `POST /api/v1/tune`
Common fields: `freq_hz` or `freq_khz` (mutually exclusive), `mode`, `passband`.
- Standard analog modes: `USB`, `LSB`, `AM`, `SAM`, `CW`, `NFM`/`FMN`, `WFM`, `BCFM`, plus Hamlib/data aliases (`PKTUSB`, `PKTLSB`, `USB-D`, `LSB-D`, `AM-D`, `FM-D`, `FM`, `AMN`, `AMW`).
- OpenWebRX+ extensions: `low_cut`, `high_cut`, `squelch_level`, `profile_id`, `dmr_filter` (`0`–`3`), `audio_service_id` (`0`–`15` for HD Radio), `secondary_mod` (`aprs`, `acars`, `vdl2`, `meshtastic`, `meshcore`, `""`), plus DV modes (`DMR`, `YSF`, `DSTAR`, `M17`, `HDR`).

### `POST /api/v1/record/start` & `POST /api/v1/record/stop`
- Start fields: `path`, `dir`, `name` (template placeholders `{date}`, `{time}`, `{freq_khz}`, `{mode}`, `{server}` / `{source}` / `{radio}`), `max_seconds`. Exclusive filename creation (appends `_1`, `_2`, ...; never overwrites). Always 16-bit mono WAV.
- Stop returns `was_recording` and `recording` (`active: false`, `path`, `seconds`, `gap_seconds`). Idempotent.

### `POST /api/v1/dsp`
- Local SciPy audio filters (KiwiSDR, Icom, OpenWebRX+): `bandpass_enabled`, `bandpass_center`, `bandpass_width`, `notch_enabled`, `notch_center`, `notch_width`.
- Receiver-side DSP:
  - KiwiSDR: `nr`, `auto_notch`, `nb`, `nb_gate_us`, `nb_threshold`.
  - Icom: `nr`, `nb`, `manual_notch`.
  - OpenWebRX+: `nr`, `nr_threshold`. (Unsupported Kiwi/Icom fields return `501 not_implemented`.)
  - SDR Desktop: `capabilities.dsp = false` (returns `{"ok": true, "dsp": null}`).

### `POST /api/v1/audio`, `GET /api/v1/audio/clip`, `GET /api/v1/audio/stream`
- `POST /api/v1/audio`: `{"mute": true|false}` mutes local speaker output without interrupting recording, decoders, clips, or streams.
- `GET /api/v1/audio/clip?seconds=10&source=recent&raw=false&rate=48000`: returns mono 16-bit PCM `audio/wav` (`seconds`: `0.5`–`60`, `source`: `recent` from 60 s ring buffer or `live`, `rate`: `8000 | 16000 | 24000 | 48000`).
- `GET /api/v1/audio/stream?raw=false&rate=48000`: continuous mono 16-bit PCM `audio/wav` stream (up to 4 concurrent listeners; slow consumers drop frames rather than stalling radio audio).

---

## 5. Incremental Polling Contract (`seq` / `?since=`)

All streaming text, packet, and QSO logs share one cursor pattern so scripts and MCP agents can poll without duplicates or missed messages:

- Every response includes a monotonic integer `"seq"` (the latest sequence number emitted by the server) and `"truncated": bool` (true if `since` predates the oldest retained entry in the in-memory ring buffer).
- Pass `?since=<last_seq>` on the next poll to receive only new items (`seq > since`).
- Endpoints using this pattern:
  - `GET /api/v1/data/text?since=<seq>` (KiwiSDR, Icom, SDR Desktop)
  - `GET /api/v1/packets?mode=...&since=<seq>&limit=<n>` (OpenWebRX+)
  - `GET /api/v1/decoders/{aprs|acars|vdl2|meshtastic|meshcore}?since=<seq>&limit=<n>` (OpenWebRX+)
  - `GET /api/v1/dv/log?protocol=...&since=<seq>&limit=<n>` (OpenWebRX+)

---

## 6. Using the Unified API as a Radio MCP / AI Agent Backend

An MCP server wrapping this API can expose a single toolset that works across any of the four desktop clients:

1. **Discover on startup:** Call `GET /api/v1` to read `api`, `capabilities`, `data_modes`, `decoders`, and `dv_modes`. Only advertise/invoke tools whose capability is `true` (and handle `501 not_implemented` gracefully).
2. **Connect & orient:**
   - If `capabilities.profiles` is true (OpenWebRX+): call `GET /api/v1/profiles` and `GET /api/v1/bookmarks` to discover covered bands and local stations, then `POST /api/v1/profiles` to switch bands.
   - If `capabilities.devices` is true (SDR Desktop): call `GET /api/v1/devices` before `POST /api/v1/connect`.
3. **Monitor digital traffic:**
   - On KiwiSDR / Icom / SDR Desktop (`capabilities.data`): `POST /api/v1/data/start` → poll `GET /api/v1/data/text?since=<seq>`.
   - On OpenWebRX+ (`capabilities.decoders`): `POST /api/v1/decoders/start` (e.g. `acars`, `vdl2`, `aprs`, `meshtastic`, `meshcore`) → poll `GET /api/v1/decoders/<name>?since=<seq>`.
   - On OpenWebRX+ (`capabilities.dv`): `POST /api/v1/tune` with `mode: "DMR"|"YSF"|"DSTAR"|"M17"|"HDR"` → poll `GET /api/v1/dv` and `GET /api/v1/dv/log?since=<seq>`.
4. **Listen / transcribe voice or diagnose signals:**
   - Call `GET /api/v1/audio/clip?seconds=15&source=recent&rate=16000` to grab the last 15 seconds as a 16 kHz mono WAV ready for Whisper / speech-to-text or spectral analysis, or `raw=true` for pre-DSP tone analysis.
5. **Unattended operation:**
   - Call `POST /api/v1/audio` with `{"mute": true}` so the agent can tune, decode, record, and grab clips silently without playing audio through desktop speakers.
